import type { TranslationCatalog } from "@/i18n/types";

// The whole German catalog the main window needs for its first frame: the
// sidebar, the title bar, the connection screens and the startup error. The
// workspace opens only once the full catalog has replaced it.
export const startTranslations: TranslationCatalog = {
  "1 new or unread podcast episode": "1 neue oder ungelesene Podcast-Folge",
  "{{count}} new or unread podcast episodes": "{{count}} neue oder ungelesene Podcast-Folgen",
  "{{newCount}} new · {{unreadCount}} not read or listened":
    "{{newCount}} neu · {{unreadCount}} noch nicht gelesen oder angehört",
  "Expand sidebar": "Seitenleiste ausklappen",
  "Collapse sidebar": "Seitenleiste einklappen",
  "Main navigation": "Hauptnavigation",
  Recordings: "Aufnahmen",
  "Live Mic": "Live-Mikrofon",
  Meetings: "Meetings",
  Media: "Medien",
  File: "Datei",
  YouTube: "YouTube",
  Podcasts: "Podcasts",
  Settings: "Einstellungen",
  Console: "Konsole",
  "Skip to main content": "Zum Hauptinhalt springen",
  "Open navigation": "Navigation öffnen",
  "Open command palette": "Befehlspalette öffnen",
  Search: "Suchen",
  "Switch to light mode": "Zum hellen Modus wechseln",
  "Switch to dark mode": "Zum dunklen Modus wechseln",
  "Dark mode": "Dunkler Modus",
  "Switch interface to German": "Oberfläche auf Deutsch umstellen",
  "Switch interface to English": "Oberfläche auf Englisch umstellen",
  "Interface language": "Oberflächensprache",
  "Starting Scriber": "Scriber wird gestartet",
  "Connecting to the local transcription service…": "Verbindung zum lokalen Transkriptionsdienst wird hergestellt …",
  Retry: "Wiederholen",
  "Retry Connection": "Erneut verbinden",
  "Local service unavailable": "Lokaler Dienst nicht erreichbar",
  "Scriber will keep trying to connect. If this continues, restart the local service from the tray menu.":
    "Scriber versucht es automatisch erneut. Bleibt die Verbindung unterbrochen, starte den lokalen Dienst über das Scriber-Symbol in der Taskleiste neu.",
  "Open Scriber on your desktop": "Scriber auf dem Desktop öffnen",
  "This backend requires a Scriber desktop session token. Open Scriber from the installed desktop app.":
    "Für den Zugriff ist eine Desktop-Sitzung erforderlich. Öffne die installierte Scriber-App über das Windows-Startmenü.",
  "Incompatible service version": "Die Versionen passen nicht zusammen",
  "Close and reopen the desktop app so Scriber and its local service use the same version.":
    "Schließe die Desktop-App und öffne sie erneut, damit Scriber und der lokale Dienst dieselbe Version verwenden.",
  "Scriber is taking longer than usual": "Der Start dauert länger als üblich",
  "The local service is still starting. Scriber will reconnect automatically when it is ready.":
    "Der lokale Dienst startet noch. Scriber verbindet sich automatisch, sobald er bereit ist.",
  "Reconnecting to Scriber": "Verbindung zu Scriber wird wiederhergestellt",
  "Window controls": "Fenstersteuerung",
  "Minimize window": "Fenster minimieren",
  "Maximize window": "Fenster maximieren",
  "Close window": "Fenster schließen",
  "Scriber could not start": "Scriber konnte nicht gestartet werden",
  "This section could not be opened": "Dieser Bereich konnte nicht geöffnet werden",
  "Reload Scriber to try again.": "Lade Scriber neu, um es erneut zu versuchen.",
  "The rest of Scriber is still available. Try opening this section again.":
    "Der Rest von Scriber ist weiterhin verfügbar. Versuche, diesen Bereich erneut zu öffnen.",
  "Try again": "Erneut versuchen",
  "Reload Scriber": "Scriber neu laden",
  "Back to Live Mic": "Zurück zum Live-Mikrofon",
};
