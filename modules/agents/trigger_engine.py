"""Trigger Rule Engine (ADR 0045, step 2; pre-filter cache ADR 0046 decision 1).

Evaluated synchronously but cheaply right after a message is persisted
(modules/messaging/send.py, ``process_outgoing``), in parallel with the
existing fan-out enqueue - never blocking or failing the send path. For each
other participant in the chat, checks the Redis pre-filter cache
(``agent:enabled_owners`` SET + ``agent:trigger_cfg:{owner_user_id}``
STRING) instead of querying Postgres directly - the overwhelming majority of
chats involve zero agents, so this keeps the common case at O(1) Redis
lookups. Postgres is only touched: (a) as a per-owner fallback on a cache
miss (cold Redis, self-healing - see ``_load_trigger_cfg``), and (b) once,
to load the full ``Agent`` row right before arming a matched trigger's
debounce timer.

A match no longer enqueues onto ``agent_invoke_stream`` directly - it calls
``invoke_debounce.arm_debounce`` (ADR 0063), which coalesces a fast burst of
messages for the same (agent_id, chat_id) into a single turn fired
AGENT_INVOKE_DEBOUNCE_SECONDS after the *last* one, instead of racing one
Gemini turn per message. All quota/permission checks below still happen at
match time, per message, exactly as before.

ADR 0077: before arming the debounce, ``_arm_debounce_eager`` checks whether
a turn for this (agent_id, chat_id) pair is already running
(``invoke_debounce.is_turn_running``, a read-only check against the ADR 0063
turn lock). If so, it marks the in-flight turn superseded and re-fires
immediately (``arm_debounce_now``) right here, instead of waiting for the
next debounce cycle's ``acquire_turn_lock`` failure in
``invoke_worker.process_entry`` to discover the conflict - cuts detection
latency from ~AGENT_INVOKE_DEBOUNCE_POLL_INTERVAL_SECONDS +
AGENT_INVOKE_DEBOUNCE_SECONDS (~3s) down to a single Redis round-trip.
"""
import asyncio
from contextlib import suppress
import logging
from datetime import datetime, timezone
from typing import Optional

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from infra.db.connection import session_scope
from infra.ratelimit.service import check_and_increment, refund_increment
from infra.redis.client import redis_client
from modules.agents.cache import (
    get_cached_trigger_cfg,
    is_owner_cached_enabled,
    sync_agent_cache,
)
from modules.agents.crud import (
    auto_register_unknown_sender_chat,
    consume_matched_trigger_fire,
    get_agent_by_id,
    get_agent_by_owner_chat,
    get_enabled_agents_for_owners,
)
from modules.agents.goal_tasks import find_goal_task_for_chat
from modules.agents.ephemeral_tasks import (
    find_task_for_chat,
    fire_summary_and_complete,
    is_task_complete,
    record_reply,
)
from modules.agents.invoke_debounce import (
    arm_debounce,
    arm_debounce_now,
    is_turn_running,
    mark_superseded,
)
from modules.agents.invoke_notify import _publish_agent_thinking
from modules.chats.crud.crud_chat import get_chat_by_id
from modules.chats.crud.crud_participant import get_chat_participants
from modules.messaging.common import AGENT_REPLY_MESSAGE_TYPE, SYSTEM_MESSAGE_TYPE
from modules.messaging.crud import has_prior_messages
from modules.messaging.models import Message

logger = logging.getLogger(__name__)

_ACTIVATION_QUOTA_NOTICE = (
    "Your agent hit its hourly activation limit and won't respond to new "
    "messages until it resets. It'll pick back up automatically."
)


class AgentConfigError(Exception):
    """ADR 0106: raised only while parsing an agent's own stored config (triggers /
    restrictions / paused_chat_ids) - never for infra failures - so the owner can be
    told their agent is misconfigured. Not retried."""

    def __init__(self, owner_user_id: int):
        super().__init__(f"invalid agent config for owner {owner_user_id}")
        self.owner_user_id = owner_user_id


_CONFIG_SHAPE_ERRORS = (KeyError, ValueError, TypeError, AttributeError)
_INFRA_ERRORS = (SQLAlchemyError, RedisError, OSError, asyncio.TimeoutError)

_INVALID_CONFIG_NOTICE = (
    "I couldn't check whether to reply to a new message because your agent's "
    "settings look invalid. Please review them in the agent settings (or reset "
    "the agent to default)."
)


async def _consume(consumed: list, identifier, action: str, max_per_window: int, window_seconds: int) -> bool:
    """check_and_increment that remembers what it counted, so a later failure in
    the same evaluation can refund it (ADR 0106)."""
    allowed = await check_and_increment(identifier, action, max_per_window, window_seconds)
    if allowed:
        consumed.append((identifier, action))
    return allowed


async def _refund(consumed: list) -> None:
    for identifier, action in consumed:
        try:
            await refund_increment(identifier, action)
        except Exception:
            logger.exception("failed to refund %s counter for %s", action, identifier)


async def _notify_invalid_agent_config(session: AsyncSession, owner_user_id: int) -> None:
    """Tells the owner (in their agent chat, cooldown-gated like the quota
    notice) that their agent's stored config can't be parsed."""
    try:
        agents = await get_enabled_agents_for_owners(session, [owner_user_id])
        if not agents:
            return
        chat_id = agents[0].owner_agent_chat_id
        acquired = await redis_client.set(
            f"agent_config_notice_sent:{chat_id}", "1", nx=True,
            ex=settings.AGENT_ACTIVATION_QUOTA_WINDOW_SECONDS,
        )
        if not acquired:
            return
        from modules.messaging.send import send_system_message

        await send_system_message(session, chat_id, _INVALID_CONFIG_NOTICE)
    except Exception:
        logger.exception("failed to notify owner %s of invalid agent config", owner_user_id)


async def _notify_activation_quota_exceeded(session: AsyncSession, owner_agent_chat_id: int) -> None:
    """Posts one system-message notice per activation-quota window into the
    owner's own agent chat, so a silently-dropped trigger doesn't look like
    the agent went dark for no reason. Gated by a SET NX cooldown key (own
    TTL, independent of the ratelimit counter) so a burst of dropped triggers
    within the same window produces exactly one notice, not one per message."""
    cooldown_key = f"agent_quota_notice_sent:{owner_agent_chat_id}"
    try:
        acquired = await redis_client.set(
            cooldown_key, "1", nx=True, ex=settings.AGENT_ACTIVATION_QUOTA_WINDOW_SECONDS
        )
        if not acquired:
            return
        # Imported here, not at module level, to avoid a circular import:
        # modules.messaging.send imports evaluate_triggers from this module.
        from modules.messaging.send import send_system_message

        await send_system_message(session, owner_agent_chat_id, _ACTIVATION_QUOTA_NOTICE)
    except Exception:
        logger.exception("failed to notify owner of agent activation quota for chat %s", owner_agent_chat_id)
        if acquired:
            with suppress(Exception):
                await redis_client.delete(cooldown_key)


def _within_time_window(window: dict, now: datetime) -> bool:
    if not window.get("enabled"):
        return True
    try:
        start = datetime.strptime(window["start"], "%H:%M").time()
        end = datetime.strptime(window["end"], "%H:%M").time()
    except (KeyError, ValueError):
        # Malformed config fails open rather than silently gagging the agent.
        return True
    current = now.time()
    if start <= end:
        return start <= current <= end
    # Window wraps past midnight (e.g. 22:00-06:00).
    return current >= start or current <= end


def _trigger_entry_expired(entry: dict) -> bool:
    """ADR 0095: true if `entry` (an on_specific_chats value, or the
    on_unknown_sender/on_any_message object) carries an expires_at that has
    already lapsed, or a max_fires that has already reached zero. Fails open
    on a malformed expires_at (unparseable string) - same discipline as
    _within_time_window's existing malformed-config handling; a config error
    must never silently and permanently gag the agent."""
    expires_at = entry.get("expires_at")
    if expires_at:
        try:
            parsed = datetime.fromisoformat(expires_at)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed <= datetime.now(timezone.utc):
                return True
        except ValueError:
            pass
    max_fires = entry.get("max_fires")
    if max_fires is not None and max_fires <= 0:
        return True
    return False


def _matches_trigger_config(triggers: dict, message: Message) -> bool:
    """Matches on_specific_chats/on_time_window only - blocked_read_chat_ids
    lives in Agent.restrictions, which the pre-filter cache does not carry
    (ADR 0046 decision 1 caches only id + triggers), so that check happens
    separately once the full Agent row is loaded, right before enqueue."""
    chat_rule = triggers.get("on_specific_chats", {}).get(str(message.chat_id))
    if chat_rule is None:
        return False

    # ADR 0095: an expired/exhausted entry is treated as absent - the actual
    # deletion happens post-match in _evaluate_triggers, not here (this stays
    # a pure read-only predicate).
    if _trigger_entry_expired(chat_rule):
        return False

    keywords = chat_rule.get("keywords") or []
    if keywords and message.content:
        content_lower = message.content.lower()
        if not any(kw.lower() in content_lower for kw in keywords):
            return False
    elif keywords and not message.content:
        # No text to match a keyword against (e.g. media-only message).
        return False

    return _within_time_window(triggers.get("on_time_window", {}), datetime.now(timezone.utc))


async def _matches_unknown_sender(
    session: AsyncSession, triggers: dict, message: Message
) -> bool:
    """ADR 0046 decision 2: fires when `message` is the first-ever message in
    a private (non-group) chat - independent of on_specific_chats/
    on_time_window. Checked separately from _matches_trigger_config because
    it needs a DB round trip (chat.is_group + prior-message existence),
    unlike the pure cache-only checks above."""
    cfg = triggers.get("on_unknown_sender", {})
    if not cfg.get("enabled") or _trigger_entry_expired(cfg):
        return False
    chat = await get_chat_by_id(session, message.chat_id)
    if chat is None or chat.is_group:
        return False
    return not await has_prior_messages(session, message.chat_id, message.id)


async def _matches_any_message(
    session: AsyncSession, triggers: dict, message: Message
) -> bool:
    """ADR 0052: fires on every message in every private (non-group) chat -
    a broader, stateless catch-all, unlike on_unknown_sender (first-message-
    only, mutates on_specific_chats on match). Still gated by on_time_window
    (checked by the caller via _matches_trigger_config's fallback path) -
    here we only decide chat scope. Needs the same DB round trip as
    _matches_unknown_sender for chat.is_group."""
    cfg = triggers.get("on_any_message", {})
    if not cfg.get("enabled") or _trigger_entry_expired(cfg):
        return False
    chat = await get_chat_by_id(session, message.chat_id)
    if chat is None or chat.is_group:
        return False
    return _within_time_window(triggers.get("on_time_window", {}), datetime.now(timezone.utc))


async def _load_trigger_cfg(session: AsyncSession, owner_user_id: int) -> Optional[dict]:
    """Cache-aside read for one owner: SISMEMBER -> GET; on a miss, falls
    back to the DB query for that single owner and repopulates the cache
    (self-healing, no separate warm-up script per ADR 0046)."""
    if await is_owner_cached_enabled(owner_user_id):
        cfg = await get_cached_trigger_cfg(owner_user_id)
        if cfg is not None:
            return cfg
        # SET said enabled but the STRING was missing/malformed - fall
        # through to the DB fallback below to repopulate both keys.

    agents = await get_enabled_agents_for_owners(session, [owner_user_id])
    if not agents:
        return None
    agent = agents[0]
    await sync_agent_cache(agent)
    return {
        "id": str(agent.id),
        "triggers": agent.triggers,
        "active_skill": agent.active_skill,
        "paused_chat_ids": agent.paused_chat_ids,
    }


def _active_paused_chat_ids(paused_chat_ids: list) -> set[int]:
    """ADR 0054: paused_chat_ids entries are {"chat_id", "paused_at",
    "expires_at"} objects - this pulls out just the chat_ids that haven't
    lapsed yet (lazy expiry, checked here on read). Tolerates the pre-0054
    flat-string shape by treating it as already expired."""
    now = datetime.now(timezone.utc)
    active = set()
    for entry in paused_chat_ids:
        if not isinstance(entry, dict):
            continue
        expires_at = entry.get("expires_at")
        if not expires_at:
            continue
        try:
            if datetime.fromisoformat(expires_at) > now:
                active.add(int(entry["chat_id"]))
        except ValueError:
            continue
    return active


async def _arm_debounce_eager(agent_id: int, chat_id: int, message_id: int) -> None:
    """ADR 0077: checks the turn lock before arming the debounce - if a turn
    for this (agent_id, chat_id) pair is already running, mark it superseded
    and re-fire immediately (arm_debounce_now) instead of waiting out a full
    debounce window before the consumer side would otherwise rediscover the
    conflict via a failed acquire_turn_lock. Still stashes message_id exactly
    as arm_debounce does (via the plain arm_debounce call below), so the
    replacement turn - or the in-flight one, if it's still pre-first-call and
    merges in place per ADR 0075 case A - sees the newest message."""
    if await is_turn_running(agent_id, chat_id):
        await mark_superseded(agent_id, chat_id)
        await arm_debounce(agent_id, chat_id, message_id)
        await arm_debounce_now(agent_id, chat_id)
    else:
        await arm_debounce(agent_id, chat_id, message_id)


async def evaluate_triggers(message: Message) -> None:
    """Fire-and-forget: exceptions are logged, never raised, so a bug here
    can never take down message delivery. Skips system messages outright.
    Runs on its own DB session - the send path's session may already be
    committed/closed by the time this task is scheduled."""
    try:
        async with session_scope() as session:
            await _evaluate_triggers(session, message)
    except Exception:
        logger.exception("agent trigger evaluation failed for message %s", message.id)


async def _evaluate_triggers(
    session: AsyncSession, message: Message, only_owner_ids: Optional[set] = None
) -> list[int]:
    """Returns the owner_user_ids whose evaluation failed transiently (ADR 0106:
    the trigger consumer re-queues exactly those). `only_owner_ids` restricts a
    retry to them so already-handled owners are not evaluated twice."""
    # AGENT_REPLY_MESSAGE_TYPE messages carry sender_id=owner_user_id (the
    # agent has no user_id of its own, ADR 0045) - indistinguishable from a
    # real owner-authored message by sender_id alone. Without this check, the
    # owner-chat branch below (message.sender_id == owner_agent.owner_user_id)
    # treated the agent's own reply as a fresh wake, re-invoking itself on
    # every turn - a genuine self-triggering loop (found via a real case: one
    # user message produced two full Gemini turns, the second answering
    # nothing since it had no new input, which is what broke the chain rather
    # than a fix).
    # Agent replies are only skipped for the owner-chat branch below (loop
    # guard). In any other chat they wake the *other* participants' agents
    # like any message - agents are first-class senders; the hourly
    # activation quota + token budgets bound any agent-to-agent ping-pong.
    if message.type == SYSTEM_MESSAGE_TYPE or message.sender_id is None:
        return []

    # Owner -> their own agent's dedicated 1:1 chat (AGENT_DRAWER_UI_PLAN.md
    # Wave 2, Step 5a): that chat has only the owner as a participant, so the
    # loop below (which only ever considers *other* participants' agents)
    # would never wake it - a message here is always an explicit, deliberate
    # wake, so it bypasses on_specific_chats/on_time_window/keyword gating
    # entirely, but still goes through the same is_enabled + hourly-quota
    # checks as any other trigger match.
    owner_agent = await get_agent_by_owner_chat(session, message.chat_id)
    if owner_agent is not None and owner_agent.owner_user_id == message.sender_id:
        if message.type == AGENT_REPLY_MESSAGE_TYPE:
            return []
        # ADR 0054 (revised): no implicit auto-resume here anymore - any
        # message in the owner's own agent chat used to resume the most-
        # recently-escalated pause regardless of content, which silently
        # un-paused a chat even when the owner was just asking the agent
        # something unrelated. Resuming a paused chat is now only ever done
        # explicitly, via the resume_paused_chat config tool (ADR 0055,
        # named phone/username) - a normal Gemini turn below can still
        # reach that tool if the owner actually asks to resume something.
        if owner_agent.is_enabled:
            allowed = await check_and_increment(
                owner_agent.id,
                "agent_activation",
                settings.AGENT_ACTIVATION_QUOTA_PER_HOUR,
                settings.AGENT_ACTIVATION_QUOTA_WINDOW_SECONDS,
            )
            if allowed:
                await _arm_debounce_eager(owner_agent.id, message.chat_id, message.id)
                # ADR 0094: fire the drawer's "thinking" indicator the moment
                # this message is confirmed to queue a turn, not only once a
                # worker slot actually picks it up (_run_turn's own "started"
                # publish) - closes a gap where a busy worker pool or the
                # debounce window itself left the drawer blank for up to
                # AGENT_TURN_TIMEOUT_SECONDS with no feedback. Owner-chat
                # branch only (this is the owner's own 1:1 with their agent,
                # never a third-party chat) - _publish_agent_thinking is
                # idempotent against the later duplicate "started" event.
                await _publish_agent_thinking(owner_agent.owner_user_id, "started")
            else:
                await _notify_activation_quota_exceeded(session, owner_agent.owner_agent_chat_id)
                await session.commit()
        return []

    participants = await get_chat_participants(session, message.chat_id)
    candidate_owner_ids = [p.user_id for p in participants if p.user_id != message.sender_id]
    if not candidate_owner_ids:
        return []

    failed_owner_ids: list[int] = []
    for owner_user_id in candidate_owner_ids:
        if only_owner_ids is not None and owner_user_id not in only_owner_ids:
            continue
        consumed: list = []
        try:
            await _evaluate_owner(session, message, owner_user_id, consumed)
        except AgentConfigError:
            await session.rollback()
            logger.exception("agent config invalid for owner %s (message %s)", owner_user_id, message.id)
            await _refund(consumed)
            await _notify_invalid_agent_config(session, owner_user_id)
        except _INFRA_ERRORS:
            await session.rollback()
            logger.warning("transient failure evaluating owner %s for message %s", owner_user_id, message.id, exc_info=True)
            await _refund(consumed)
            failed_owner_ids.append(owner_user_id)
        except Exception:
            await session.rollback()
            logger.exception("agent trigger evaluation failed for owner %s (message %s)", owner_user_id, message.id)
            await _refund(consumed)
    return failed_owner_ids


async def _evaluate_owner(session: AsyncSession, message: Message, owner_user_id: int, consumed: list) -> None:
    """One candidate owner's share of _evaluate_triggers (ADR 0106: split out so
    a failure for one owner can be refunded/retried without touching the others).
    `consumed` collects every rate-limit counter bumped so a failure can refund it."""
    cfg = await _load_trigger_cfg(session, owner_user_id)
    if cfg is None:
        return

    # ADR 0047 decision 5: a chat the agent paused itself (pause_and_
    # escalate) via the cache is skipped before even matching triggers -
    # cheap pre-filter, same idea as the blocked_read_chat_ids check
    # further down against the full row.
    if message.chat_id in _active_paused_chat_ids(cfg.get("paused_chat_ids", [])):
        return

    try:
        matched_unknown_sender = await _matches_unknown_sender(session, cfg["triggers"], message)
        matched_specific_chat = _matches_trigger_config(cfg["triggers"], message)
        matched_any_message = await _matches_any_message(session, cfg["triggers"], message)
        # ADR 0099: a reply in a chat with an active goal task always wakes
        # the agent (bypasses on_time_window/keywords), and is exclusive: the
        # generic trigger flags are zeroed so no unknown-sender quota,
        # auto-registration or max_fires consumption happens for it.
        matched_goal_task = find_goal_task_for_chat(cfg["triggers"], message.chat_id) is not None
        if matched_goal_task:
            matched_unknown_sender = matched_specific_chat = matched_any_message = False
        matched = matched_unknown_sender or matched_specific_chat or matched_any_message or matched_goal_task
    except _CONFIG_SHAPE_ERRORS as exc:
        raise AgentConfigError(owner_user_id) from exc
    if not matched:
        return

    try:
        agent_id = int(cfg["id"])
    except _CONFIG_SHAPE_ERRORS as exc:
        raise AgentConfigError(owner_user_id) from exc

    # Postgres touched here, once, right before enqueue: re-checks
    # is_enabled + restrictions.blocked_read_chat_ids + paused_chat_ids
    # (defense in depth for the enqueue-to-dequeue-style window between
    # the cache read above and this point - same pattern as the existing
    # is_enabled recheck).
    agent = await get_agent_by_id(session, agent_id)
    if agent is None or not agent.is_enabled:
        return
    try:
        blocked_chat_ids = {int(cid) for cid in agent.restrictions.get("blocked_read_chat_ids", [])}
        paused_chat_ids = _active_paused_chat_ids(agent.paused_chat_ids)
    except _CONFIG_SHAPE_ERRORS as exc:
        raise AgentConfigError(owner_user_id) from exc
    if message.chat_id in blocked_chat_ids:
        return
    if message.chat_id in paused_chat_ids:
        return

    # ADR 0061: a reply in a chat some spawn_ephemeral_task is still
    # waiting on is recorded deterministically here (no Gemini call needed
    # to "record" a reply - same reasoning as auto_register_unknown_sender_
    # chat's plain dict mutation below) rather than falling through to a
    # normal on_specific_chats-matched turn against that chat. Once every
    # expected_chat_id has replied, the summarize-to-owner turn is enqueued
    # immediately and the task deletes itself (complete_task) - no separate
    # cleanup step, no sweep needed for the "everyone replied" case (only
    # the nobody-ever-replied case needs the schedule poll loop's sweep,
    # see invoke_worker._schedule_poll_loop).
    task_match = find_task_for_chat(agent, message.chat_id)
    if task_match is not None:
        task_id, task_entry = task_match
        agent = await record_reply(session, agent, task_id, message.chat_id, message.content or "")
        await session.commit()
        refreshed_entry = agent.triggers.get("on_ephemeral_task", {}).get(task_id)
        if refreshed_entry is not None and is_task_complete(refreshed_entry):
            await fire_summary_and_complete(session, agent, task_id, refreshed_entry)
            await session.commit()
        return

    allowed = await _consume(
        consumed,
        agent.id,
        "agent_activation",
        settings.AGENT_ACTIVATION_QUOTA_PER_HOUR,
        settings.AGENT_ACTIVATION_QUOTA_WINDOW_SECONDS,
    )
    if not allowed:
        # Hourly quota exceeded - drop the trigger (message still
        # delivered normally; no backlog/queueing of missed triggers per
        # ADR 0045), but let the owner know via their own agent chat.
        await _notify_activation_quota_exceeded(session, agent.owner_agent_chat_id)
        await session.commit()
        return

    if matched_unknown_sender:
        # ADR 0046 decision 2: dedicated per-sender daily cap, on top of
        # the hourly activation quota above - stops one unknown sender
        # from burning the whole hourly budget by itself while staying
        # bounded by it in aggregate.
        sender_allowed = await _consume(
            consumed,
            f"{agent.id}:{message.sender_id}",
            "agent_unknown_sender",
            settings.AGENT_UNKNOWN_SENDER_QUOTA_PER_DAY,
            settings.AGENT_UNKNOWN_SENDER_QUOTA_WINDOW_SECONDS,
        )
        if not sender_allowed:
            return

        # ADR 0051: first-contact reply just cleared every gate - keep
        # the agent responding to this same person going forward by
        # folding the chat into on_specific_chats (FIFO-capped at
        # AGENT_MAX_AUTO_CHATS). auto_register_unknown_sender_chat only
        # flushes, so this session must commit or the registration is
        # silently rolled back when session_scope() closes.
        await auto_register_unknown_sender_chat(session, agent, message.chat_id)
        await session.commit()

    # ADR 0095: decrement max_fires / delete-on-lapsed-expires_at for
    # whichever trigger(s) just matched - on_specific_chats (including
    # the entry auto-registered above, which never itself carries
    # expires_at/max_fires so this is a no-op for it),
    # on_unknown_sender, and on_any_message. Must run after the
    # auto-register commit above (it re-reads agent.triggers) and before
    # arming the debounce, so a worker picking this turn up immediately
    # never reads a stale fire count.
    agent = await consume_matched_trigger_fire(
        session,
        agent,
        chat_id=message.chat_id,
        matched_specific_chat=matched_specific_chat,
        matched_unknown_sender=matched_unknown_sender,
        matched_any_message=matched_any_message,
    )
    await sync_agent_cache(agent)
    await session.commit()

    await _arm_debounce_eager(agent.id, message.chat_id, message.id)
