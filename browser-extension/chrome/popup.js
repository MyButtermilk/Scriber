(async function initializePopup() {
  "use strict";

  const bridge = globalThis.ScriberYoutubeBridge;
  const titleElement = document.getElementById("video-title");
  const statusElement = document.getElementById("status");
  const startButton = document.getElementById("start");
  let tab;
  try {
    [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  } catch {
    // Chrome errors may include details of the active page.
  }
  if (!tab?.url) {
    titleElement.textContent = "Die aktive Seite konnte nicht gelesen werden.";
    statusElement.textContent =
      "Laden Sie das YouTube-Video neu und öffnen Sie die Erweiterung erneut.";
    return;
  }

  const videoId = bridge.extractVideoId(tab.url);
  if (!videoId) {
    titleElement.textContent = "Kein unterstütztes YouTube-Video erkannt.";
    statusElement.textContent =
      "Unterstützt werden normale Videos, Shorts und Livestream-Seiten.";
    return;
  }

  const rawTitle = String(tab.title || "").replace(/\s+-\s+YouTube\s*$/i, "");
  const title = bridge.normalizedMetadata(
    rawTitle === tab.url ? "" : rawTitle,
    500,
  );
  titleElement.textContent = title || "YouTube-Video";
  const consentHint =
    "Die Freigabe Ihrer YouTube-Anmeldung ist freiwillig. Scriber nutzt sie danach automatisch und speichert sie nur vorübergehend auf diesem Gerät.";
  statusElement.textContent = consentHint;

  async function requestLaunch() {
    const deepLink = bridge.buildDeepLink({ videoId, title });
    if (!deepLink) return false;

    try {
      const granted = await chrome.permissions.request({
        permissions: ["cookies"],
        origins: ["https://*.youtube.com/*", "http://127.0.0.1:8765/*"],
      });
      if (granted) {
        void chrome.runtime
          .sendMessage({ type: "youtube-session", videoId })
          .catch(() => {});
      }
    } catch {
      // Missing permissions or an unavailable worker must not block the link.
    }

    const launcher = document.createElement("a");
    launcher.href = deepLink;
    launcher.hidden = true;
    launcher.setAttribute("aria-hidden", "true");
    try {
      document.documentElement.appendChild(launcher);
      launcher.click();
      return true;
    } finally {
      launcher.remove();
    }
  }

  startButton.disabled = false;
  startButton.addEventListener("click", async () => {
    if (startButton.disabled) return;
    startButton.disabled = true;
    startButton.textContent = "Freigabe prüfen …";
    statusElement.textContent = consentHint;

    // A protocol click has no acknowledgement from the desktop app.
    const requested = await requestLaunch().catch(() => false);
    startButton.textContent = requested
      ? "Öffnen angefragt"
      : "Öffnen fehlgeschlagen";
    statusElement.textContent = requested
      ? "Der Browser wurde gebeten, Scriber zu öffnen. Prüfen Sie vor einem erneuten Versuch, ob die Transkription schon läuft."
      : "Scriber konnte nicht geöffnet werden. Prüfen Sie, ob die App installiert ist, und versuchen Sie es erneut.";
    setTimeout(() => {
      startButton.textContent = "Erneut versuchen";
      startButton.disabled = false;
    }, 2000);
  });
})();
