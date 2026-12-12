const closing = "scriber:window-closing";

/** Give local state a synchronous checkpoint before the desktop WebView
 * disappears. These notifications never delay, intercept or cancel a close. */
export function notifyWindowClosing() {
  window.dispatchEvent(new Event(closing));
}

export function onWindowClosing(checkpoint: () => void, signal: AbortSignal) {
  const options = { signal, passive: true };
  window.addEventListener(closing, checkpoint, options);
  window.addEventListener("pagehide", checkpoint, options);
  window.addEventListener("beforeunload", checkpoint, options);
  window.addEventListener(
    "keydown",
    (event) => {
      if (event.altKey && event.key === "F4") checkpoint();
    },
    { ...options, capture: true },
  );
}
