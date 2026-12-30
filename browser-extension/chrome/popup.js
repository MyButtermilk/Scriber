(async function initializePopup() {
  "use strict";

  const bridge = globalThis.ScriberYoutubeBridge;
  const titleElement = document.getElementById("video-title");
  const statusElement = document.getElementById("status");
  const startButton = document.getElementById("start");
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  const videoId = bridge.extractVideoId(tab?.url || "");
  if (!videoId) {
    titleElement.textContent = "Kein unterstütztes YouTube-Video erkannt.";
    statusElement.textContent =
      "Unterstützt werden normale Videos, Shorts und Livestream-Seiten.";
    return;
  }

  const title = bridge.normalizedMetadata(
    String(tab?.title || "").replace(/\s+-\s+YouTube\s*$/i, ""),
    500,
  );
  titleElement.textContent = title || "YouTube-Video";
  statusElement.textContent =
    "Sie können Ihre YouTube-Anmeldung einmal für Scriber freigeben. Danach wird sie automatisch verwendet und nur vorübergehend lokal gehalten.";
  startButton.disabled = false;
  startButton.addEventListener("click", async () => {
    startButton.disabled = true;
    const connected = await chrome.permissions
      .request({
        permissions: ["cookies"],
        origins: ["https://*.youtube.com/*", "http://127.0.0.1:8765/*"],
      })
      .catch(() => false);
    if (connected) {
      void chrome.runtime
        .sendMessage({ type: "youtube-session", videoId })
        .catch(() => {});
    }
    const deepLink = bridge.buildDeepLink({ videoId, title });
    if (!deepLink) {
      return;
    }
    startButton.disabled = true;
    startButton.textContent = "Öffne Scriber …";
    statusElement.textContent =
      "Die Transkription wird an die lokale Scriber-App übergeben.";
    const launcher = document.createElement("a");
    launcher.href = deepLink;
    launcher.hidden = true;
    launcher.setAttribute("aria-hidden", "true");
    document.documentElement.appendChild(launcher);
    launcher.click();
    launcher.remove();
    // The app sends no confirmation, so leave room for another attempt.
    setTimeout(() => {
      startButton.textContent = "Erneut versuchen";
      startButton.disabled = false;
    }, 2000);
  });
})().catch(() => {
  document.getElementById("video-title").textContent =
    "Die aktive Seite konnte nicht gelesen werden.";
  document.getElementById("status").textContent =
    "Laden Sie das YouTube-Video neu und öffnen Sie die Erweiterung erneut.";
});
