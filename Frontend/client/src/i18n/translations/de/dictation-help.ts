import type { TranslationCatalog } from "@/i18n/types";
import type { DictationHelpText } from "@/lib/dictation-help";
import type { MediaRecoveryText } from "@/lib/media-recovery";

export const dictationHelpDe = {
  "Open microphone settings": "Mikrofoneinstellungen öffnen",
  "Speechmatics STT Streaming requires a language": "Speechmatics STT Streaming benötigt eine feste Sprache",
  "Select the spoken language in Settings. For automatic language detection, choose Speechmatics Batch.":
    "Wähle in den Einstellungen die gesprochene Sprache aus. Für die automatische Spracherkennung nutze Speechmatics Batch.",
  "Copy the visible text before starting another recording.": "Kopiere den sichtbaren Text vor einer neuen Aufnahme.",
  "Wait for the local service to reconnect. If it stays disconnected, reopen Scriber.":
    "Warte, bis der lokale Dienst wieder verbunden ist. Bleibt die Verbindung unterbrochen, öffne Scriber erneut.",
  "Live updates paused": "Live-Anzeige unterbrochen",
  "The microphone may still be active. Use Stop recording, then check history when Scriber reconnects.":
    "Das Mikrofon kann noch aktiv sein. Wähle „Aufnahme stoppen“ und prüfe den Verlauf, sobald Scriber wieder verbunden ist.",
  "Recording start not confirmed": "Aufnahmestart noch nicht bestätigt",
  "Check whether the microphone is active before you try again. Wait for Scriber to reconnect.":
    "Warte, bis Scriber wieder verbunden ist. Prüfe vor einem neuen Versuch, ob das Mikrofon schon aktiv ist.",
  "Microphone stop not confirmed": "Mikrofonstopp noch nicht bestätigt",
  "Use Stop recording again and wait for the microphone to be released.":
    "Wähle erneut „Aufnahme stoppen“ und warte, bis Scriber das Mikrofon freigibt.",
  "Live microphone unavailable": "Live-Mikrofon nicht verfügbar",
  "Reopen Scriber. If the microphone still cannot start, check your Scriber installation.":
    "Öffne Scriber erneut. Falls das Mikrofon weiterhin nicht startet, prüfe die Scriber-Installation.",
  "Microphone in use": "Mikrofon belegt",
  "Finish the current recording or meeting before starting another dictation.":
    "Beende die aktuelle Aufnahme oder Besprechung, bevor du ein neues Diktat startest.",
  "Microphone access blocked": "Mikrofonzugriff blockiert",
  "In Windows privacy settings, allow desktop apps to access the microphone.":
    "Erlaube Desktop-Apps in den Datenschutzeinstellungen von Windows den Zugriff auf das Mikrofon.",
  "Microphone unavailable": "Mikrofon nicht verfügbar",
  "Reconnect the microphone or select another input in Settings.":
    "Schließe das Mikrofon erneut an oder wähle in den Einstellungen einen anderen Eingang.",
  "Audio could not be transcribed": "Ton konnte nicht transkribiert werden",
  "Check the selected microphone and make sure the level moves when you speak.":
    "Prüfe das ausgewählte Mikrofon und achte darauf, ob der Pegel beim Sprechen ausschlägt.",
  "Recording too long for this provider": "Aufnahme für diesen Anbieter zu lang",
  "Check the provider’s recording limit and dictate in shorter sections.":
    "Prüfe die Aufnahmegrenze des Anbieters und diktiere in kürzeren Abschnitten.",
  "Check the local speech model": "Lokales Sprachmodell prüfen",
  "Open local models": "Lokale Modelle öffnen",
  "Download Cohere Transcribe 2 in Settings before using it offline.":
    "Lade Cohere Transcribe 2 in den Einstellungen herunter, bevor du es offline verwendest.",
  "Model verification failed. Download the model again.":
    "Die Prüfung des Modells ist fehlgeschlagen. Lade es erneut herunter.",
  "In Settings, open Providers and check that the selected local model is installed.":
    "Öffne in den Einstellungen „Anbieter“ und prüfe, ob das ausgewählte lokale Modell installiert ist.",
  "Check the Azure key and region": "Azure-Schlüssel und Region prüfen",
  "In Settings, verify that the Azure key and region belong to the same resource.":
    "Prüfe in den Einstellungen, ob Azure-Schlüssel und Region zur selben Ressource gehören.",
  "Wait a few minutes before starting another dictation.": "Warte einige Minuten, bevor du ein neues Diktat startest.",
  "This speech model needs internet access. Reconnect before starting an online dictation.":
    "Dieses Sprachmodell braucht Internetzugang. Stelle vor einem Online-Diktat die Verbindung wieder her.",
  "Speech service unreachable": "Sprachdienst nicht erreichbar",
  "Check your internet connection. If websites load, check the provider’s service status.":
    "Prüfe deine Internetverbindung. Wenn sich Webseiten öffnen lassen, prüfe den Dienststatus des Anbieters.",
  "Speech service took too long": "Sprachdienst hat nicht rechtzeitig geantwortet",
  "Check the visible text and recording history before dictating the missing words again.":
    "Prüfe den sichtbaren Text und den Aufnahmeverlauf, bevor du fehlende Wörter erneut diktierst.",
  "Dictation interrupted": "Diktat unterbrochen",
} satisfies TranslationCatalog & Record<Exclude<DictationHelpText, MediaRecoveryText>, string>;
