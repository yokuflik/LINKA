// Long-press = right-click on touch devices. iOS Safari never fires
// `contextmenu` on a long-press, so rows that only listen for it have no
// menu on iPhone. Hold ~450ms without moving, then call onLongPress(payload,
// {clientX, clientY}). A move/scroll or an early lift cancels it.
function createLongPress(onLongPress) {
  const LONG_PRESS_MS = 450;
  const MOVE_TOLERANCE_PX = 10;
  let timer = null;
  let start = null;
  let fired = false;
  return {
    start(event, payload) {
      if (!event.touches || event.touches.length !== 1) return;
      const t = event.touches[0];
      start = { x: t.clientX, y: t.clientY };
      fired = false;
      clearTimeout(timer);
      timer = setTimeout(() => {
        fired = true;
        if (navigator.vibrate) navigator.vibrate(10);
        onLongPress(payload, { clientX: start.x, clientY: start.y });
      }, LONG_PRESS_MS);
    },
    move(event) {
      if (!start || !event.touches || !event.touches.length) return;
      const t = event.touches[0];
      if (Math.abs(t.clientX - start.x) > MOVE_TOLERANCE_PX ||
          Math.abs(t.clientY - start.y) > MOVE_TOLERANCE_PX) {
        clearTimeout(timer);
      }
    },
    end(event) {
      clearTimeout(timer);
      // Swallow the tap that follows a long-press.
      if (fired && event.cancelable) event.preventDefault();
      start = null;
    },
    // True right after a long-press fired - lets the caller ignore Android's
    // own native `contextmenu` that follows it, so the menu isn't opened twice.
    justFired() { return fired; },
    reset() { fired = false; },
  };
}
