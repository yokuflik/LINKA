import json

from pgvector.sqlalchemy import Vector
from sqlalchemy import Column, BigInteger, Boolean, Float, String, Text, DateTime, ForeignKey, text
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.sql import func

from config import settings
from infra.db.base import Base

# Default shape of Agent.restrictions - a denylist over the messaging domain
# (no account-management tool exists at all, so there is nothing to deny
# there). Enforcement happens server-side in execute_tool_call, never via
# the system prompt alone - see docs/adr/0045.
DEFAULT_AGENT_RESTRICTIONS = {
    "can_send_messages": True,
    # New agents default to private-only sending; reading is unrestricted
    # (blocked_read_chat_ids empty). Changed 2026-09-23 per explicit user
    # go-ahead (CLAUDE.md Rule 10 - security-relevant default). New agents
    # only: no migration/backfill, existing rows keep whatever value they
    # already have (no-migrations convention, ADR-style additive default).
    "can_message_groups": False,
    "can_message_private": True,
    "can_message_new_private_contacts": True,
    "can_leave_groups": True,
    "blocked_read_chat_ids": [],
}

# Default shape of Agent.triggers - the Gatekeeper config (ADR 0045).
# on_specific_chats maps chat_id (as a JSON string key) -> {"keywords": [...]}.
# Empty keywords = wake on any message in that chat; non-empty = substring
# (case-insensitive) match required.
# on_unknown_sender (ADR 0046 decision 2): fires on the first-ever message in
# a private (non-group) chat, independent of on_specific_chats/on_time_window.
# on_any_message (ADR 0052): fires on every message in every private chat -
# a broader, stateless catch-all (unlike on_unknown_sender, never mutates
# on_specific_chats). Groups excluded, same scope as on_unknown_sender.
# on_schedule (ADR 0046 decision 3): a list of recurring/one-off entries that
# run a full agent turn at a given time (not a canned message - see
# modules/agents/schedule.py). Capped at AGENT_MAX_SCHEDULE_ENTRIES.
# on_ephemeral_task (ADR 0061): map of task_id -> {instruction, owner_chat_id,
# expected_chat_ids, collected, created_at, expires_at} - a short-lived,
# self-cleaning task spawned by spawn_ephemeral_task that messages one or more
# people, accumulates their replies in `collected` (keyed by chat_id), then
# fires a summarize-to-owner turn and deletes its own entry once every
# expected_chat_id has replied or expires_at lapses (lazy expiry, checked in
# the Trigger Rule Engine and the schedule poll loop - see trigger_engine.py /
# modules/agents/ephemeral_tasks.py). Capped at AGENT_MAX_EPHEMERAL_TASKS.
# ADR 0095: on_specific_chats entries and the on_unknown_sender/on_any_message
# objects each additionally accept optional "expires_at" (ISO datetime) and/or
# "max_fires" (int) keys - a self-expiring trigger. expires_at lapsing, or
# max_fires reaching zero after a match, auto-deletes that one trigger entry
# (lazy expiry / post-match decrement, both in trigger_engine.py::
# evaluate_triggers). Neither field is set by default - a trigger with
# neither is permanent, the pre-0095 behavior. on_schedule/on_ephemeral_task
# already self-clean via their own mechanisms and are not part of this.
DEFAULT_AGENT_TRIGGERS = {
    "on_time_window": {"enabled": False, "start": "09:00", "end": "22:00"},
    "on_specific_chats": {},
    "on_unknown_sender": {"enabled": False},
    "on_any_message": {"enabled": False},
    "on_schedule": [],
    "on_ephemeral_task": {},
}

# Skills/personas catalog (ADR 0047 decision 3) - fixed, code-defined, no
# user-authored personas in v1. Full prompts live in modules/agents/personas.py
# (PERSONA_BASE_PROMPTS / get_persona_system_prompt), not here, to keep this
# module schema-only.
# "agent_builder" is never stored as active_skill - it's implicitly in force
# whenever the triggering chat is owner_agent_chat_id (ADR 0047 decision 4),
# regardless of what active_skill is set to.
DEFAULT_AGENT_ACTIVE_SKILL = "one_off_executor"

# Sub-state inside the config chat (ADR 0049) - dynamic runtime state
# written exclusively by owner_chat_router.py::route_owner_turn (ADR 0093
# Phase 3), never by the model itself, meaningful only when
# chat_id == owner_agent_chat_id. See modules/agents/builder_flow.py for the
# full state machine (ADR 0064, restructured by ADR 0093: default is
# "one_off_action").
DEFAULT_AGENT_BUILDER_STATE = "one_off_action"


class Agent(Base):
    """
    One autonomous AI agent per Linka user (service account, Gemini tool
    calling - ADR 0045). Acts as the owner's user_id when performing tool
    calls; gated by owner-configured wake triggers and hard, server-enforced
    restrictions.
    """

    __tablename__ = "agents"

    id = Column(BigInteger, primary_key=True, index=True)

    # One agent per user.
    owner_user_id = Column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
        index=True,
    )

    # Permanent 1:1 chat between the owner and this agent, auto-created at
    # Agent creation time (not lazily) - used for system notifications
    # (e.g. daily time-budget exhaustion) and direct owner<->agent chat.
    owner_agent_chat_id = Column(
        BigInteger,
        ForeignKey("chats.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Soft constraint only - injected as the Gemini system_instruction.
    # Explicitly NOT a security boundary; restrictions below are.
    system_prompt = Column(Text, nullable=False, server_default=text("''"))

    # Hard, server-enforced denylist. See DEFAULT_AGENT_RESTRICTIONS.
    restrictions = Column(
        JSONB,
        nullable=False,
        server_default=text(f"'{json.dumps(DEFAULT_AGENT_RESTRICTIONS)}'::jsonb"),
    )

    # Wake-up ("Gatekeeper") configuration. See DEFAULT_AGENT_TRIGGERS.
    triggers = Column(
        JSONB,
        nullable=False,
        server_default=text(f"'{json.dumps(DEFAULT_AGENT_TRIGGERS)}'::jsonb"),
    )

    # Global kill switch, checked at trigger-evaluation time AND again at
    # worker-dequeue time (defense in depth for the enqueue-to-dequeue gap).
    # Default flipped True -> False in ADR 0047 decision 2: every agent
    # starts fully dormant until the owner explicitly turns it on - no
    # trigger, including the config-chat ones, fires while disabled. New
    # rows only, no migration/backfill (no-migrations convention).
    is_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    # Skill/persona in force for execution-mode turns (ADR 0047 decision 3) -
    # one of PERSONA_BASE_PROMPTS' keys (modules/agents/personas.py). Fixed
    # config on the row, set only via the set_agent_persona config tool or
    # the config UI - never selected per-turn by the model itself.
    active_skill = Column(
        String(32),
        nullable=False,
        default=DEFAULT_AGENT_ACTIVE_SKILL,
        server_default=text(f"'{DEFAULT_AGENT_ACTIVE_SKILL}'"),
    )

    # Owner-chosen display name (ADR 0081) - optional, prompt-only: never
    # surfaces in the UI (message bubbles/typing indicator unchanged, the
    # agent still sends as the owner's own user_id). Only lets the agent
    # refer to itself by this name in conversation text if asked who it is.
    # NULL means no name configured - the agent stays generic ("Linka Agent").
    agent_name = Column(String(64), nullable=True)

    # Owner toggle (ADR 0081): whether the agent may truthfully admit being
    # an AI/bot if directly asked, vs. today's default full impersonation
    # (False = unchanged behavior - no instruction to lie, just no
    # permission to volunteer AI status unprompted).
    disclose_as_agent = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    # Dynamic runtime state written by the agent itself via pause_and_escalate
    # (ADR 0047 decision 5) - NOT part of restrictions (owner-authored hard
    # constraints) or triggers (wake conditions). List of
    # {"chat_id": "<id>", "paused_at": "<iso>", "expires_at": "<iso>"}
    # objects (ADR 0054). A chat_id here is skipped at trigger-evaluation
    # time until: a human clears it via POST /agents/me/resume-chat/{chat_id}
    # or the owner's own resume_paused_chat config tool (ADR 0055 - the only
    # resume paths; there is no implicit resume on an owner reply), or
    # expires_at lapses (lazy expiry, checked on read - AGENT_ESCALATION_PAUSE_HOURS
    # after paused_at).
    paused_chat_ids = Column(
        JSONB,
        nullable=False,
        server_default=text("'[]'::jsonb"),
    )

    # Sub-state inside the config chat (ADR 0049, restructured by ADR 0093
    # Phase 1) - one of "one_off_action" | "clarify" | "builder_agent" |
    # "help_general" | "help_agent_building". Only meaningful when the
    # triggering chat_id is owner_agent_chat_id; execution-mode turns never
    # read/write this. Written only by the agent's own handoff/finish tools
    # (Phase 1 stopgap - a jev router takes over in Phase 3), never by PATCH
    # /agents/me (see AgentOut.builder_state - read-only).
    builder_state = Column(
        String(32),
        nullable=False,
        default=DEFAULT_AGENT_BUILDER_STATE,
        server_default=text(f"'{DEFAULT_AGENT_BUILDER_STATE}'"),
    )

    # ADR 0072: a single stashed bulk_fetch_messages request awaiting the
    # owner's yes/no in the Supervisor chat - {"tool", "chat_id", "start_at",
    # "end_at", "count", "created_at"} or NULL. Single dict, not a list, like
    # paused_chat_ids - only one owner conversation happens at a time. Lazy
    # expiry (AGENT_PENDING_CONFIRMATION_TTL_MINUTES after created_at), checked
    # on read. Written only by count_messages_in_range's handler, read/cleared
    # only by bulk_fetch_messages's hard gate (modules/agents/tools/execution.py)
    # - never a security boundary on its own without that server-side recheck.
    pending_confirmation = Column(JSONB, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class AgentKnowledgeDocument(Base):
    """
    One uploaded knowledge-base source file (ADR 0046 decision 4). Text/
    Markdown is chunked server-side after the client uploads the raw file to
    S3; PDFs are parsed+chunked entirely client-side (pdf.js) and only the
    resulting chunk array is POSTed - the app host never runs a PDF parser.
    """

    __tablename__ = "agent_knowledge_documents"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    filename = Column(String(255), nullable=False)
    # Nullable (ADR 0078): a document created via save_knowledge_from_text has
    # nothing uploaded to S3 - there is no object to delete on removal, so
    # delete_knowledge_document's best-effort S3 delete just short-circuits.
    s3_key = Column(Text, nullable=True)
    mime_type = Column(String(128), nullable=False)

    # "processing" | "ready" | "failed"
    status = Column(String(16), nullable=False, server_default=text("'processing'"))

    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AgentKnowledgeChunk(Base):
    """
    One chunk of a knowledge document's text, searchable via Postgres FTS
    (no pgvector on this table - ADR 0042's IVFFlat stays scoped to message
    search; a per-agent knowledge corpus is expected to be small enough that
    keyword FTS is sufficient and cheaper).
    """

    __tablename__ = "agent_knowledge_chunks"

    id = Column(BigInteger, primary_key=True, index=True)

    # Denormalized from document_id so the search index can filter on it
    # directly (mirrors ADR 0040's chat_id on messages).
    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    document_id = Column(
        BigInteger,
        ForeignKey("agent_knowledge_documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    chunk_index = Column(BigInteger, nullable=False)
    content = Column(Text, nullable=False)

    # Maintained by a DB trigger (modules/agents/knowledge_ddl.py), same
    # mechanism as messages.content_tsv (ADR 0040) - not a SQLAlchemy
    # Computed/TSVectorType so a plain column here matches the ALTER-based
    # deployed-DB safety net in scripts/init_db.py.
    content_tsv = Column(TSVECTOR, nullable=True)

    # Per-chunk embedding (ADR 0078) - mirrors messages.embedding (ADR 0042)
    # in miniature, but on a separate column/index: this table's growth curve
    # and tenant scoping (per-agent, not per-user-across-chats) are unrelated
    # to messages'. Nullable - populated synchronously at chunk-creation time
    # (modules/agents/knowledge_service.py); a chunk whose Gemini embed call
    # failed mid-ingest just falls back to the FTS/browse tools.
    embedding = Column(Vector(settings.VECTOR_EMBEDDING_DIM), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())


class AgentToolCallLog(Base):
    """
    Audit log of every tool call an agent attempted, allowed or not.
    Unpartitioned to start; promote to a time-partitioned table later if
    volume warrants it (same pattern as ADR 0005).
    """

    __tablename__ = "agent_tool_call_log"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    tool_name = Column(String(64), nullable=False)

    arguments = Column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))

    allowed = Column(Boolean, nullable=False)

    # Populated only when allowed=False - which restriction blocked it.
    denial_reason = Column(String(128), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentJudgeLog(Base):
    """
    Audit log of every LLM Judge verdict (ADR 0053) - one row per
    execution-mode, message-fired turn the judge gate evaluated, approved or
    rejected. Unpartitioned to start, same posture as AgentToolCallLog. This
    is what makes false-positive/false-negative tuning possible after launch.
    """

    __tablename__ = "agent_judge_log"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_id = Column(BigInteger, nullable=False, index=True)
    message_id = Column(BigInteger, nullable=False)

    is_approved = Column(Boolean, nullable=False)
    reason = Column(Text, nullable=False)
    is_follow_up_flag = Column(Boolean, nullable=False)
    is_malicious = Column(Boolean, nullable=False, server_default="false")
    # ADR 0108: which engine produced the verdict - jev | gemini_fallback |
    # fail_open | none (no classification ran).
    engine = Column(String(32), nullable=False, server_default="none")
    # ADR 0088: true when the triggering message was media-only and jev
    # judged the attachment as plausibly needing a human to actually view it
    # (the "unseeable media" escalation gate).
    needs_human_review = Column(Boolean, nullable=False, server_default="false")

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentAttachmentJudgeLog(Base):
    """
    Audit log of every attachment-relevance judge verdict (ADR 0086) - one
    row per send_attached_file call the judge evaluated. Deliberately a
    separate table from AgentJudgeLog (above): a different classification
    question, a different call site (mid tool-call, not pre-turn), and its
    own rate bucket - this is not a variant of the message judge, it's an
    independent gate, so its audit trail stays independent too.
    """

    __tablename__ = "agent_attachment_judge_log"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_id = Column(BigInteger, nullable=False, index=True)
    file_id = Column(BigInteger, nullable=False)

    is_approved = Column(Boolean, nullable=False)
    reason = Column(Text, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentOutcomeJudgeLog(Base):
    """
    Audit log of every tool-outcome-mismatch judge verdict (ADR 0096) - one
    row per turn-ending unresolved tool error the judge evaluated. Separate
    table from AgentJudgeLog/AgentAttachmentJudgeLog for the same reason ADR
    0086 gave for its own table: a different classification question
    ("does this failure plausibly mean the goal wasn't met"), a different
    call site (only at the two points a turn can end on an unresolved tool
    error, not pre-turn or mid tool-call), and its own rate bucket.
    """

    __tablename__ = "agent_outcome_judge_log"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_id = Column(BigInteger, nullable=False, index=True)
    tool_name = Column(String(64), nullable=False)

    is_match = Column(Boolean, nullable=False)
    reason = Column(Text, nullable=False)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class AgentRouterLog(Base):
    """
    Audit log of every owner-chat jev router decision (ADR 0093 Phase 2) -
    one row per config-mode turn the router classified. Mirrors AgentJudgeLog:
    the raw per-destination probabilities plus the resolved destination are
    what makes tuning AGENT_ROUTER_CLARIFY_MARGIN (Phase 5) possible once real
    usage exists. Unpartitioned to start, same posture as the other agent
    audit-log tables.
    """

    __tablename__ = "agent_router_log"

    id = Column(BigInteger, primary_key=True, index=True)

    agent_id = Column(
        BigInteger,
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    chat_id = Column(BigInteger, nullable=False, index=True)

    # BuilderState the turn was in when the router ran.
    previous_state = Column(String(32), nullable=False)
    # Destination the router resolved to - one of the 4 classification
    # labels, or "clarify" when the top-two margin was too close to call, or
    # previous_state again on a fail-frozen (classification error) outcome.
    resolved_state = Column(String(32), nullable=False)

    # Raw per-destination probabilities from the jev call, e.g.
    # {"one_off_action": 0.8, "builder": 0.1, "help_building": 0.05,
    # "help_general": 0.05}. Null on a fail-frozen outcome (no jev response).
    probabilities = Column(JSONB, nullable=True)
    margin = Column(Float, nullable=True)
    failed_open = Column(Boolean, nullable=False, server_default="false")
    # ADR 0093 Phase 6a: True when this row's resolved_state is the previous
    # state, kept via the stickiness override rather than the classifier's
    # own top pick - lets Phase 5 tuning see how often stickiness is actually
    # saving a state vs. potentially masking a real topic change.
    sticky = Column(Boolean, nullable=False, server_default="false")

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
