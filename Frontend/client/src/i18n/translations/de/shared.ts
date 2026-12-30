import type { TranslationCatalog } from "@/i18n/types";

// Settings and meeting labels that can also appear on other pages, including
// statuses sent by the local service. Keep them available before either tab loads.
export const sharedTranslations = {
  "A newer note arrived. Review it before sharing this meeting.":
    "Es gibt eine neuere Notiz. Prüfe sie, bevor du dieses Meeting teilst.",
  "Note was not saved": "Die Notiz wurde nicht gespeichert",
  "Unnamed voice profile": "Unbenanntes Stimmprofil",
  "Segment {{label}}": "Segment {{label}}",
  "AI suggestions are optional. If you request them, Scriber sends short transcript excerpts and participant names to {{model}}. Outlook email addresses are not sent. Every suggestion stays unconfirmed until you approve it. You can also enter a person, team, or room name that stays only in this meeting.":
    "KI-Vorschläge sind optional. Wenn du sie anforderst, sendet Scriber kurze Transkriptausschnitte und Namen von Teilnehmenden an {{model}}. Outlook-E-Mail-Adressen werden nicht gesendet. Jeder Vorschlag bleibt unbestätigt, bis du ihn freigibst. Du kannst auch den Namen einer Person, eines Teams oder eines Raums eingeben, der nur in diesem Meeting verwendet wird.",
  "Action items": "Aufgaben",
  "Active meeting": "Aktives Meeting",
  "Ask meeting": "Meeting fragen",
  "Audio devices": "Audiogeräte",
  Auto: "Automatisch",
  "Body only": "Ohne Anhang",
  "Building meeting brief": "Meeting-Zusammenfassung wird erstellt",
  "Capture needs attention": "Aufnahme erfordert Aufmerksamkeit",
  "Capture paused": "Aufnahme pausiert",
  "Confirmed mappings improve speaker names in the transcript. Email drafts use only suitable participants from the linked Outlook event—never a freely entered speaker name—and always show recipients for review.":
    "Bestätigte Zuordnungen verbessern die Sprechernamen im Transkript. E-Mail-Entwürfe verwenden ausschließlich geeignete Teilnehmende aus dem verknüpften Outlook-Termin – niemals einen frei eingegebenen Sprechernamen – und zeigen die Empfänger immer zur Prüfung an.",
  "Create meeting": "Meeting erstellen",
  "Gemini API key was rejected; continuing with OpenRouter fallback":
    "Gemini-API-Schlüssel wurde abgelehnt; die Verarbeitung wird mit dem OpenRouter-Fallback fortgesetzt",
  "Selected AI model failed; continuing with OpenRouter fallback":
    "Das ausgewählte KI-Modell ist fehlgeschlagen; die Verarbeitung wird mit dem OpenRouter-Fallback fortgesetzt",
  Decisions: "Entscheidungen",
  Dismiss: "Ausblenden",
  "Dismiss saved export message": "Hinweis zum gespeicherten Export schließen",
  "Download started": "Download gestartet",
  "Duration checked during import": "Dauer wird beim Import geprüft",
  End: "Ende",
  "Enter a person, team, room, or shared-microphone name. It stays only in this meeting and does not change the Voice Library or create an email recipient.":
    "Gib den Namen einer Person, eines Teams, eines Raums oder eines gemeinsam genutzten Mikrofons ein. Er gilt nur für dieses Meeting, ändert die Stimmbibliothek nicht und erstellt keinen E-Mail-Empfänger.",
  "Export failed": "Export fehlgeschlagen",
  "The PDF cannot display all characters. Choose DOCX to keep the full text.":
    "Im PDF lassen sich einige Zeichen nicht darstellen. Wähle „Als DOCX exportieren“, um den Text vollständig zu speichern.",
  "The PDF cannot display all characters. Choose Word (DOCX) to keep the full text.":
    "Im PDF lassen sich einige Zeichen nicht darstellen. Wähle Word (DOCX), um den Text vollständig zu speichern.",
  "The PDF cannot display all characters. Copy the summary to keep the full text.":
    "Im PDF lassen sich einige Zeichen nicht darstellen. Wähle „Zusammenfassung kopieren“, um den vollständigen Text zu übernehmen.",
  "The PDF cannot display all characters. Copy the summary or choose DOCX to include the transcript.":
    "Im PDF lassen sich einige Zeichen nicht darstellen. Kopiere die Zusammenfassung oder wähle DOCX für die Ausgabe mit Transkript.",
  "Scriber could not export the compressed meeting audio. Please try again.":
    "Scriber konnte das komprimierte Meeting-Audio nicht exportieren. Versuche es erneut.",
  "Scriber could not open the folder.": "Scriber konnte den Ordner nicht öffnen.",
  "Scriber could not open the saved file.": "Scriber konnte die gespeicherte Datei nicht öffnen.",
  "Scriber could not save the meeting export. Please try again.":
    "Scriber konnte den Meeting-Export nicht speichern. Versuche es erneut.",
  "Summarization timed out after {{seconds}}s. Please try again.":
    "Die Zusammenfassung hat nach {{seconds}} Sekunden das Zeitlimit erreicht. Bitte versuche es erneut.",
  "That meeting export address is not allowed.": "Diese Meeting-Exportadresse ist nicht zulässig.",
  "The meeting export could not be downloaded (HTTP {{status}}). Please try again.":
    "Der Meeting-Export konnte nicht heruntergeladen werden (HTTP {{status}}). Versuche es erneut.",
  "The meeting export could not be downloaded. Please try again.":
    "Der Meeting-Export konnte nicht heruntergeladen werden. Versuche es erneut.",
  "The meeting export exceeds the 64 MiB desktop save limit.":
    "Der Meeting-Export überschreitet die Desktop-Speichergrenze von 64 MiB.",
  "Text generation timed out after {{seconds}}s. Please try again.":
    "Die Texterstellung hat nach {{seconds}} Sekunden das Zeitlimit erreicht. Bitte versuche es erneut.",
  "Finalizing durable audio": "Gespeichertes Audio wird fertiggestellt",
  "Final processing failed. Open the Meeting workspace to retry.":
    "Die abschließende Verarbeitung ist fehlgeschlagen. Öffne den Meeting-Arbeitsbereich, um es erneut zu versuchen.",
  Healthy: "In Ordnung",
  "Keep {{speaker}} and merge": "{{speaker}} beibehalten und zusammenführen",
  "Meeting audio readers did not stop before the cleanup deadline. Durable audio recorded so far was preserved for recovery.":
    "Die Meeting-Audioleser wurden nicht vor Ablauf der Bereinigungsfrist beendet. Die bis dahin dauerhaft gespeicherten Audiodaten wurden für die Wiederherstellung bewahrt.",
  "Meeting audio cleanup failed after native capture ended. Durable audio recorded so far was preserved for recovery.":
    "Die Bereinigung der Meeting-Audiodaten ist nach dem Beenden der nativen Aufnahme fehlgeschlagen. Die bis dahin dauerhaft gespeicherten Audiodaten wurden für die Wiederherstellung bewahrt.",
  "Meeting control failed": "Die Meeting-Steuerung ist fehlgeschlagen",
  "Meeting could not be loaded.": "Das Meeting konnte nicht geladen werden.",
  Meeting: "Meeting",
  New: "Neu",
  "Mic and system audio are recording": "Mikrofon- und Systemaudio werden aufgenommen",
  "Native Meeting audio control is temporarily unavailable.":
    "Die native Meeting-Audiosteuerung ist vorübergehend nicht verfügbar.",
  "No pending or recently interrupted imports.": "Keine ausstehenden oder kürzlich unterbrochenen Importe.",
  "Not recorded for this meeting": "Für dieses Meeting nicht erfasst",
  "Not used": "Nicht verwendet",
  "Not verified": "Nicht geprüft",
  Notes: "Notizen",
  "Only this meeting changes. Voice profiles, Outlook contacts, and email recipients stay untouched.":
    "Nur dieses Meeting wird geändert. Stimmprofile, Outlook-Kontakte und E-Mail-Empfänger bleiben unverändert.",
  "Open active meeting {{title}}": "Aktives Meeting {{title}} öffnen",
  "Open file": "Datei öffnen",
  "Open folder": "Ordner öffnen",
  "Open meeting": "Meeting öffnen",
  "Pause active meeting": "Aktives Meeting pausieren",
  "Playback track controls": "Steuerung der Wiedergabespuren",
  "Profile unavailable": "Profil nicht verfügbar",
  "Ready to start": "Startbereit",
  "Resume active meeting": "Aktives Meeting fortsetzen",
  "Saved audio is unavailable": "Gespeichertes Audio ist nicht verfügbar",
  "Saving…": "Wird gespeichert …",
  "save time unavailable": "Speicherzeit unbekannt",
  "capture paused": "Aufnahme pausiert",
  "just now": "gerade eben",
  "All speakers": "Alle Sprecher",
  "Filter transcript by speaker": "Transkript nach Sprecher filtern",
  "Next match": "Nächster Treffer",
  "Previous match": "Vorheriger Treffer",
  Playback: "Wiedergabe",
  "Speaker name": "Sprechername",
  Start: "Start",
  "Starting audio capture…": "Audioaufnahme wird gestartet …",
  "Stop active meeting": "Aktives Meeting beenden",
  "Your voice": "Deine Stimme",
  "Other participants": "Andere Teilnehmende",
  "Reduces echo, noise, and reverberation": "Reduziert Echo, Rauschen und Hall",
  "No verified recording is available for retranscription.":
    "Für eine erneute Transkription fehlt eine geprüfte Aufnahme.",
  "Speaker matching needs a separate microphone or system recording. This meeting has a combined recording.":
    "Die Sprecherzuordnung benötigt eine separate Mikrofon- oder Systemtonspur. Für dieses Meeting liegt eine gemeinsame Aufnahme vor.",
  "The speaker identities could not be merged. Nothing was changed.":
    "Die Sprecheridentitäten konnten nicht zusammengeführt werden. Es wurde nichts geändert.",
  "The recording could not be imported.": "Die Aufnahme konnte nicht importiert werden.",
  "This Meeting does not own native audio capture.": "Die native Audioaufnahme gehört nicht zu diesem Meeting.",
  "The meeting brief could not be completed.": "Die Meeting-Zusammenfassung konnte nicht fertiggestellt werden.",
  "The AI service did not return a complete response for every part of this meeting.":
    "Der KI-Dienst hat nicht für alle Teile dieses Meetings eine vollständige Antwort geliefert.",
  "The AI service took too long to finish the meeting brief.":
    "Der KI-Dienst hat zu lange gebraucht, um die Meeting-Zusammenfassung fertigzustellen.",
  "The AI service could not finish the meeting brief.":
    "Der KI-Dienst konnte die Meeting-Zusammenfassung nicht fertigstellen.",
  "Your transcript, recording, speaker names, and notes are saved.":
    "Dein Transkript, die Aufnahme, die Sprechernamen und deine Notizen sind gespeichert.",
  "Select “Try meeting brief again” below. Scriber reuses completed parts and only creates the meeting brief again.":
    "Wähle unten „Meeting-Zusammenfassung erneut erstellen“. Scriber verwendet bereits fertige Teile wieder und erstellt nur die Zusammenfassung neu.",
  "If it fails again, choose another summary model in Meeting settings and try again.":
    "Falls es erneut nicht klappt, wähle in den Meeting-Einstellungen ein anderes Zusammenfassungsmodell und versuche es noch einmal.",
  "The AI service did not return a complete meeting brief. Your transcript, recording, speaker names, and notes are safe.":
    "Der KI-Dienst hat keine vollständige Meeting-Zusammenfassung geliefert. Dein Transkript, die Aufnahme, die Sprechernamen und deine Notizen sind sicher.",
  "The AI service took too long to complete the meeting brief. Your transcript, recording, speaker names, and notes are safe.":
    "Der KI-Dienst hat zu lange für die Meeting-Zusammenfassung gebraucht. Dein Transkript, die Aufnahme, die Sprechernamen und deine Notizen sind sicher.",
  "Scriber could not complete the meeting brief. Your transcript, recording, speaker names, and notes are safe.":
    "Scriber konnte die Meeting-Zusammenfassung nicht fertigstellen. Dein Transkript, die Aufnahme, die Sprechernamen und deine Notizen sind sicher.",
  "Untitled meeting": "Unbenanntes Meeting",
  Used: "Verwendet",
  "What matters now": "Was jetzt wichtig ist",
  "Windows default microphone (automatic)": "Windows-Standardmikrofon (automatisch)",
  "Windows default speakers (automatic)": "Windows-Standardlautsprecher (automatisch)",
  muted: "stumm",
  on: "ein",
  optional: "optional",
  ready: "bereit",
  unavailable: "nicht verfügbar",
  you: "du",
  Overview: "Übersicht",
  "Open questions": "Offene Fragen",
  "Creating transcript": "Transkript wird erstellt",
  "Creating meeting brief": "Meeting-Zusammenfassung wird erstellt",
  "Recording stopped": "Aufnahme beendet",
  "Transcript needs attention": "Transkript erfordert Aufmerksamkeit",
  "Meeting brief is not ready yet": "Meeting-Zusammenfassung ist noch nicht fertig",
  "Recording interrupted": "Aufnahme unterbrochen",
  Discarded: "Verworfen",
  "Local fallback after transcription": "Lokaler Fallback nach der Transkription",
  "Included by the transcription provider": "Vom Transkriptionsanbieter bereitgestellt",
  "Used to find speech in the recording": "Zum Erkennen von Sprache in der Aufnahme verwendet",
  "Used for live-preview turn boundaries": "Für Sprecherwechselgrenzen in der Live-Vorschau verwendet",
  "Not requested for this meeting": "Für dieses Meeting nicht angefordert",
  "Requested, but failed or was unavailable": "Angefordert, aber fehlgeschlagen oder nicht verfügbar",
  "Ready, but no complete turn required analysis":
    "Bereit, aber kein vollständiger Gesprächsabschnitt erforderte eine Analyse",
  "No completed live-session evidence was recorded": "Keine abgeschlossenen Nachweise aus der Live-Sitzung erfasst",
  "{{count}} analysis": "{{count}} Analyse",
  "{{count}} analyses": "{{count}} Analysen",
  "{{count}} failure": "{{count}} Fehler",
  "{{count}} failures": "{{count}} Fehler",
  "Waiting for upload": "Wartet auf Upload",
  "Inspecting media": "Medien werden geprüft",
  "Preparing durable audio": "Gesichertes Audio wird vorbereitet",
  "Finishing playback audio": "Wiedergabe-Audio wird fertiggestellt",
  "The transcript is saved, but the playback recording could not be created. Try again to finish it.":
    "Das Transkript ist gespeichert, aber die Aufnahme zum Anhören konnte nicht erstellt werden. Versuche es erneut, um sie fertigzustellen.",
  "Waiting for Meeting workspace": "Wartet auf den Meeting-Arbeitsbereich",
  "Creating Meeting workspace": "Meeting-Arbeitsbereich wird erstellt",
  "Final transcription running": "Endgültige Transkription läuft",
  "Import complete": "Import abgeschlossen",
  "Import canceled": "Import abgebrochen",
  "Import needs attention": "Import erfordert Aufmerksamkeit",
  "Preparing durable meeting audio": "Gesichertes Meeting-Audio wird vorbereitet",
  "Waiting for the active recording to finish": "Wartet auf das Ende der aktiven Aufnahme",
  "Final transcription started": "Endgültige Transkription wurde gestartet",
  "Meeting import complete": "Meeting-Import abgeschlossen",
  "Meeting import failed": "Meeting-Import fehlgeschlagen",
  "Regenerating cited meeting analysis": "Meeting-Analyse mit Quellenangaben wird neu erstellt",
  "Meeting analysis ready": "Meeting-Analyse ist bereit",
  Saving: "Wird gespeichert",
  pending: "Ausstehend",
  sending: "Wird übermittelt",
  delivered: "Übermittelt",
  failed: "Fehlgeschlagen",
  outcome_unknown: "Übermittlungsstatus unbekannt",
  Ready: "Bereit",
  "During the meeting": "Während des Meetings",
  "After stopping": "Nach dem Beenden",
  "Immediate captions for microphone and system audio.": "Sofortige Untertitel für Mikrofon- und Systemaudio.",
  "No audio is sent to a live transcription service.":
    "Es wird kein Audio an einen Live-Transkriptionsdienst gesendet.",
  "Optional live captions are unavailable; durable local capture continues without them.":
    "Optionale Live-Untertitel sind nicht verfügbar; die sichere lokale Aufnahme wird ohne sie fortgesetzt.",
  "Requests native timestamps and speaker diarization; Scriber verifies the returned evidence before using it.":
    "Fordert native Zeitstempel und Sprechertrennung an; Scriber prüft die zurückgegebenen Nachweise vor der Verwendung.",
  "Retranscribes first; optional Sherpa-ONNX separates speakers locally.":
    "Transkribiert zuerst erneut; optional trennt Sherpa-ONNX die Sprecher lokal.",
  "Creates the cited summary, decisions, questions, and action items.":
    "Erstellt die mit Quellen belegte Zusammenfassung, Entscheidungen, Fragen und Aufgaben.",
  "Native meeting audio is unavailable.": "Native Meeting-Audioaufnahme ist nicht verfügbar.",
  "Invalid meeting device test payload.": "Ungültige Daten für den Meeting-Gerätetest.",
  "Stop Live Mic before testing meeting devices.": "Beende Live-Mikrofon, bevor du Meeting-Geräte testest.",
  "Finish the active meeting before testing devices.": "Beende das aktive Meeting, bevor du Geräte testest.",
  "A meeting device test is already running.": "Ein Meeting-Gerätetest läuft bereits.",
  "Wait for the Voice Library sample to finish.": "Warte, bis das Beispiel für die Stimmbibliothek abgeschlossen ist.",
  "Meeting detection not found": "Meeting-Erkennung nicht gefunden",
  "Meeting not found": "Meeting nicht gefunden",
  "Transcript search query is too long.": "Die Suchanfrage für das Transkript ist zu lang.",
  "Search limit must be a whole number.": "Das Suchlimit muss eine ganze Zahl sein.",
  "Meeting import limit must be a whole number.": "Das Limit für Meeting-Importe muss eine ganze Zahl sein.",
  "Meeting segment not found": "Meeting-Segment nicht gefunden",
  "Meeting import not found": "Meeting-Import nicht gefunden",
  "The Meeting recording upload was interrupted.": "Der Upload der Meeting-Aufnahme wurde unterbrochen.",
  "Unsupported meeting transcription mode.": "Nicht unterstützter Meeting-Transkriptionsmodus.",
  "Stop Live Mic before starting a meeting.": "Beende Live-Mikrofon, bevor du ein Meeting startest.",
  "Wait for the Meeting device test to finish.": "Warte, bis der Meeting-Gerätetest abgeschlossen ist.",
  "Finish the active meeting before starting another one.":
    "Beende das aktive Meeting, bevor du ein weiteres startest.",
  "Stop Live Mic before resuming this meeting.": "Beende Live-Mikrofon, bevor du dieses Meeting fortsetzt.",
  "Finish the active meeting before resuming this one.": "Beende das aktive Meeting, bevor du dieses fortsetzt.",
  "Choose speaker_identity or full_transcript.": "Wähle speaker_identity oder full_transcript.",
  "Meeting processing is already running.": "Die Meeting-Verarbeitung läuft bereits.",
  "Speaker matching could not be started.": "Die Sprecherzuordnung konnte nicht gestartet werden.",
  "Meeting retranscription could not be started.": "Die erneute Meeting-Transkription konnte nicht gestartet werden.",
  "Meeting is not waiting for a finalization retry.":
    "Das Meeting wartet nicht auf einen erneuten Fertigstellungsversuch.",
  "Meeting is not ready for analysis.": "Das Meeting ist noch nicht für die Analyse bereit.",
  "Meeting analysis is already running.": "Die Meeting-Analyse läuft bereits.",
  "Meeting storage path is invalid.": "Der Meeting-Speicherpfad ist ungültig.",
  "Unknown meeting audio source": "Unbekannte Meeting-Audioquelle",
  "Open add-on in Chrome Web Store": "Add-on im Chrome Web Store öffnen",
  "The Chrome Web Store could not be opened. Please try again.":
    "Der Chrome Web Store konnte nicht geöffnet werden. Bitte versuche es erneut.",
  "Connect from browser": "Anmeldung aus Browser übernehmen",
  "Cancel browser connection": "Verbindung abbrechen",
  "Your browser could not be opened. Please try again.":
    "Dein Browser konnte nicht geöffnet werden. Bitte versuche es erneut.",
  "Browser connection could not be cancelled. Please try again.":
    "Die Browserverbindung konnte nicht abgebrochen werden. Bitte versuche es erneut.",
  "Reuse your existing YouTube sign-in from your normal browser via the Scriber add-on. Scriber uses only your YouTube sign-in, for up to two hours or until Scriber closes.":
    "Übernimm deine bestehende YouTube-Anmeldung aus deinem normalen Browser über das Scriber-Add-on. Scriber verwendet nur deine YouTube-Anmeldung, höchstens zwei Stunden oder bis Scriber geschlossen wird.",
  "YouTube opened in your browser. With add-on version 0.2.2 or later, your sign-in connects automatically and restarts this video. On older versions, click “Transcribe with Scriber” on the opened page.":
    "YouTube wurde im Browser geöffnet. Ab Add-on-Version 0.2.2 wird deine Anmeldung automatisch übernommen und dieses Video startet sofort neu. Bei älteren Versionen klicke auf der geöffneten Seite auf „Mit Scriber transkribieren“.",
  "YouTube opened in your browser. With add-on version 0.2.2 or later, your sign-in connects automatically. On older versions, click the Scriber add-on icon on the opened page.":
    "YouTube wurde im Browser geöffnet. Ab Add-on-Version 0.2.2 wird deine Anmeldung automatisch übernommen. Bei älteren Versionen klicke auf der geöffneten Seite auf das Scriber-Add-on-Symbol.",
  "Browser connection timed out. Make sure the Scriber add-on is installed and YouTube sign-in is allowed, then try again.":
    "Die Browserverbindung hat zu lange gedauert. Prüfe, ob das Scriber-Add-on installiert und die YouTube-Anmeldung freigegeben ist, und versuche es erneut.",
  "Confirm the installation in Chrome, then allow YouTube sign-in once in the add-on. Future videos from inside Scriber can then connect with one click.":
    "Bestätige die Installation in Chrome und gib deine YouTube-Anmeldung einmal im Add-on frei. Danach lassen sich Videos direkt aus Scriber mit einem Klick verbinden.",
  "Alternative: private sign-in window or sign-in file": "Alternativen: privates Anmeldefenster oder Anmeldedatei",
  "Without the browser add-on you can try a private browser window or import a YouTube sign-in file. Note: Google may reject direct sign-in in isolated browser windows.":
    "Ohne Browser-Add-on kannst du ein privates Browserfenster oder den Import einer Anmeldedatei versuchen. Hinweis: Google lehnt die direkte Anmeldung in isolierten Browserfenstern häufig ab.",
  "Sign in to YouTube": "Bei YouTube anmelden",
  "Cancel sign-in": "Anmeldung abbrechen",
  "Complete sign-in in the browser. This video will then restart automatically.":
    "Schließe die Anmeldung im Browser ab. Anschließend wird dieses Video automatisch erneut gestartet.",
  "Complete sign-in in the browser. Scriber will connect automatically.":
    "Schließe die Anmeldung im Browser ab. Scriber übernimmt die Verbindung automatisch.",
  "The sign-in window could not be opened. Please try again.":
    "Das Anmeldefenster konnte nicht geöffnet werden. Bitte versuche es erneut.",
  "Sign-in could not be cancelled. Please try again.":
    "Die Anmeldung konnte nicht abgebrochen werden. Bitte versuche es erneut.",
  "Chrome or Edge is needed for this sign-in. You can also import a sign-in file below.":
    "Für diese Anmeldung wird Chrome oder Edge benötigt. Alternativ kannst du unten eine Anmeldedatei importieren.",
  "Sign-in took too long. Please try again.": "Die Anmeldung hat zu lange gedauert. Bitte versuche es erneut.",
  "The sign-in window was closed or could not connect. Please try again.":
    "Das Anmeldefenster wurde geschlossen oder konnte keine Verbindung herstellen. Bitte versuche es erneut.",
  "YouTube requires sign-in. Connect your YouTube account below to continue.":
    "YouTube verlangt eine Anmeldung. Verbinde unten dein YouTube-Konto, um fortzufahren.",
  "YouTube rejected playback extraction. Connect a fresh YouTube sign-in below to try again.":
    "YouTube hat das Laden abgelehnt. Melde dich unten erneut bei YouTube an, um es noch einmal zu versuchen.",
  "YouTube requires sign-in. Start this video with the Scriber browser extension and allow YouTube sign-in once.":
    "YouTube verlangt eine Anmeldung. Starte dieses Video über die Scriber-Browsererweiterung und gib dort einmal deine YouTube-Anmeldung frei.",
  "YouTube rejected playback extraction. Open the video in your browser and start it again with the Scriber extension.":
    "YouTube hat das Laden abgelehnt. Öffne das Video im Browser und starte es erneut über die Scriber-Erweiterung.",
  "YouTube rejected playback extraction. Try a fresh YouTube sign-in. If it still fails, an upstream YouTube fix is needed.":
    "YouTube hat das Laden des Videos abgelehnt. Versuche eine frisch exportierte YouTube-Anmeldung. Scheitert es weiterhin, ist eine Korrektur bei yt-dlp oder YouTube erforderlich.",
  "YouTube requires sign-in. Import your YouTube sign-in in Settings, then retry this video.":
    "YouTube verlangt eine Anmeldung. Importiere deine YouTube-Anmeldung in den Einstellungen und wiederhole das Video.",
  "YouTube sign-in": "YouTube-Anmeldung",
  "YouTube sign-in loaded": "YouTube-Anmeldung geladen",
  "No YouTube sign-in loaded": "Keine YouTube-Anmeldung geladen",
  "YouTube sign-in status is unavailable.": "Der Status der YouTube-Anmeldung ist nicht verfügbar.",
  "YouTube sign-in file": "Datei für die YouTube-Anmeldung",
  "Import YouTube sign-in": "YouTube-Anmeldung importieren",
  "Clear YouTube sign-in": "YouTube-Anmeldung entfernen",
  "The YouTube sign-in file is invalid or could not be imported.":
    "Die Datei für die YouTube-Anmeldung ist ungültig oder konnte nicht importiert werden.",
  "YouTube sign-in could not be cleared. Please try again.":
    "Die YouTube-Anmeldung konnte nicht entfernt werden. Bitte erneut versuchen.",
  "Live partials and completed turns · up to 60 minutes · Meta Model API key":
    "Live-Zwischenstände und abgeschlossene Äußerungen · bis 60 Minuten · Meta-Model-API-Schlüssel",
  "Transcribes after stop · files up to 10 minutes · Meta Model API key":
    "Transkription nach dem Stoppen · Dateien bis 10 Minuten · Meta-Model-API-Schlüssel",
  "Native speaker labels and approximate turn timestamps. Maximum 10 minutes per recording.":
    "Native Sprechertrennung und ungefähre Zeitstempel je Äußerung. Maximal 10 Minuten pro Aufnahme.",
  "Auto-detect": "Automatisch",
  German: "Deutsch",
  Spanish: "Spanisch",
  French: "Französisch",
  Italian: "Italienisch",
  Arabic: "Arabisch",
  Greek: "Griechisch",
  Japanese: "Japanisch",
  Korean: "Koreanisch",
  Dutch: "Niederländisch",
  Polish: "Polnisch",
  Portuguese: "Portugiesisch",
  Vietnamese: "Vietnamesisch",
  Chinese: "Chinesisch",
  Unknown: "Unbekannt",
  Default: "Standard",
  auto: "auto",
  en: "en",
  "Local (ONNX) - No API Key": "Lokal (ONNX) – kein API-Schlüssel",
  "{{price}}€/M blended, ~{{tokensPerSecond}} Token/s": "{{price}} €/M gemischt, ~{{tokensPerSecond}} Token/s",
  "{{price}}€/M blended, ~{{tokens}} Token/s": "{{price}} €/M gemischt, ~{{tokens}} Token/s",
  "{{price}}€/M with AA Score {{score}}": "{{price}} €/M mit AA-Score {{score}}",
  "{{price}}€/h with {{errorRate}}% Error": "{{price}} €/h bei {{errorRate}} % Fehlerquote",
  "{{price}}€/h with {{error}}% Error": "{{price}} €/h bei {{error}} % Fehlerquote",
  "{{price}}€/h with model-dependent Error": "{{price}} €/h · variable Fehlerquote",
  "0,00€/h with model-dependent Error": "0,00 €/h · variable Fehlerquote",
  "Estimate for one hour with separate microphone and system-audio tracks. Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes. Azure MAI-Transcribe-2.5 launch pricing applies through December 31, 2026.":
    "Schätzung für eine Stunde mit getrennten Mikrofon- und Systemaudiospuren. Tatsächliche Kosten können je nach Sprachanteil, Textausgabe, Tarif, Steuern, Wiederholungen und Anbieteränderungen abweichen. Der Einführungspreis für Azure MAI-Transcribe-2.5 gilt bis zum 31.12.2026.",
  "Microsoft MAI · OpenRouter": "Microsoft MAI · OpenRouter",
  "Microsoft MAI · Azure direct": "Microsoft MAI · Azure direkt",
  "Gemini 3.5 Transcribe": "Gemini 3.5 Transcribe",
  "Gemini 3.5 Transcribe Live": "Gemini 3.5 Transcribe Live",
  "Interim and final text · smart transcription": "Zwischen- und Endergebnisse · intelligente Transkription",
  "Speaker diarization and word timestamps · final text": "Sprechertrennung und Wortzeitstempel · finaler Text",
  "Gemini API key": "Gemini-API-Schlüssel",
  "Meta Model API key": "Meta-Model-API-Schlüssel",
  "Saved speakers unavailable ({{status}})": "Gespeicherte Sprecher nicht verfügbar ({{status}})",
  "Microphones unavailable ({{status}})": "Mikrofone nicht verfügbar ({{status}})",
  "Meeting transcription options unavailable ({{status}})":
    "Optionen für die Meeting-Transkription nicht verfügbar ({{status}})",
  "Outlook status unavailable ({{status}})": "Outlook-Status nicht verfügbar ({{status}})",
  "Speakers could not be merged": "Sprecher konnten nicht zusammengeführt werden",
  "Starting download...": "Download wird gestartet ...",
  "Download failed": "Download fehlgeschlagen",
  "Free up disk space for the model files, then try the download again.":
    "Gib Speicherplatz für die Modelldateien frei und starte den Download erneut.",
  "The model files failed verification. Download them again. If this keeps happening, check for Scriber updates.":
    "Die Prüfung der Modelldateien ist fehlgeschlagen. Lade sie erneut herunter. Prüfe bei wiederholten Fehlern, ob es ein Update für Scriber gibt.",
  "This model requires download access. Check that your Scriber installation has access to it.":
    "Für den Download ist eine Berechtigung erforderlich. Prüfe, ob deine Scriber-Installation auf dieses Modell zugreifen darf.",
  "The model host denied access (HTTP {{status}}). Check that you have access to this model.":
    "Der Anbieter hat den Zugriff verweigert (HTTP {{status}}). Prüfe, ob du auf dieses Modell zugreifen darfst.",
  "The model file was not found (HTTP {{status}}). Check for Scriber updates.":
    "Die Modelldatei wurde nicht gefunden (HTTP {{status}}). Prüfe, ob es ein Update für Scriber gibt.",
  "The model host is limiting downloads (HTTP {{status}}). Wait a few minutes before trying again.":
    "Der Anbieter begrenzt die Anzahl der Downloads (HTTP {{status}}). Warte einige Minuten und versuche es erneut.",
  "The model host could not complete the download (HTTP {{status}}). Try again later.":
    "Der Anbieter konnte den Download nicht abschließen (HTTP {{status}}). Versuche es später erneut.",
  "The download was interrupted. Check your internet connection and try again.":
    "Der Download wurde unterbrochen. Prüfe deine Internetverbindung und versuche es erneut.",
  "Check your internet connection and free disk space, then try downloading the model again.":
    "Prüfe deine Internetverbindung und den freien Speicherplatz auf dem Laufwerk. Lade das Modell dann erneut herunter.",
  "Downloading model files ({{quantization}}). This can take a while...":
    "Modelldateien werden heruntergeladen ({{quantization}}). Dies kann eine Weile dauern ...",
  "Downloading files {{current}}/{{total}}...": "Dateien werden heruntergeladen: {{current}}/{{total}} ...",
  "Preparing local model package...": "Lokales Modellpaket wird vorbereitet ...",
  "Downloading {{file}} ({{downloaded}}/{{total}})": "{{file}} wird heruntergeladen ({{downloaded}}/{{total}})",
  "Download failed: {{error}}": "Download fehlgeschlagen: {{error}}",
  Deleted: "Gelöscht",
  "Delete failed": "Löschen fehlgeschlagen",
  "Local polishing model could not be loaded.": "Das lokale Nachbearbeitungsmodell konnte nicht geladen werden.",
  "Local polishing model status is invalid.": "Der Status der lokalen Nachbearbeitungsmodelle ist ungültig.",
  "Live cleanup now runs on this device.": "Die Live-Bereinigung läuft jetzt auf diesem Gerät.",
  "Live cleanup now uses the selected cloud model.":
    "Die Live-Bereinigung verwendet jetzt das ausgewählte Cloud-Modell.",
  "Credential not confirmed": "Speichern nicht bestätigt",
  "Cleanup setting unconfirmed": "Nachbearbeitung noch ungeklärt",
  "Cloud cleanup may be active. Wait for confirmation before using the cleanup shortcut.":
    "Die Cloud könnte aktiv sein. Prüfe die Einstellung, bevor du mit Nachbearbeitung diktierst.",
  "Check cleanup setting": "Einstellung prüfen",
  "Checking…": "Prüfung läuft…",
  "Live post-processing disabled.": "Live-Nachbearbeitung deaktiviert.",
  "Update failed": "Update fehlgeschlagen",
  Downloading: "Wird heruntergeladen",
  Error: "Fehler",
  Skipped: "Übersprungen",
  Local: "Lokal",
  "Local ONNX": "Lokal (ONNX)",
  "Verifying model files...": "Modelldateien werden geprüft ...",
  "Checking local files...": "Lokale Dateien werden geprüft ...",
  "Download failed. Check your internet connection and available disk space.":
    "Download fehlgeschlagen. Prüfe deine Internetverbindung und den freien Speicherplatz.",
  "Provider unconfirmed": "Spracherkennung nicht bestätigt",
  "Cloud speech recognition may be active. Check the provider before dictating.":
    "Die Spracherkennung könnte in der Cloud laufen. Prüfe vor dem Diktieren den Anbieter.",
  "Check speech provider": "Anbieter prüfen",
  "Speech provider confirmed.": "Anbieter für Spracherkennung bestätigt.",
  "The speech provider change was not confirmed.": "Der Anbieterwechsel wurde nicht bestätigt.",
  "Local speech recognition was not confirmed.": "Die lokale Spracherkennung wurde nicht bestätigt.",
  Model: "Modell",
  fp16: "fp16",
  q4: "q4",
  "Downloading...": "Wird heruntergeladen ...",
  "Groq Segmented": "Groq segmentiert",
  "Creates the final transcript with speaker names and word-level timing after the meeting.":
    "Erstellt nach dem Meeting das finale Transkript mit Sprecherzuordnung und Wortzeitstempeln.",
  "Workspace controls": "Arbeitsbereich-Steuerung",
  Updates: "Updates",
  Startup: "Startverhalten",
  "Configure the main hotkey, trigger mode, and recording overlay.":
    "Konfiguriere den Haupt-Hotkey, den Auslösemodus und die Aufnahmeeinblendung.",
  "Transcript context": "Transkriptkontext",
  "Give providers and summaries the domain terms and summary behavior they need.":
    "Stelle Anbietern und Zusammenfassungen die benötigten Fachbegriffe und Vorgaben bereit.",
  "Estimate for one hour with separate microphone and system-audio tracks. Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes.":
    "Schätzung für eine Stunde mit getrennten Mikrofon- und Systemaudiospuren. Die tatsächliche Abrechnung kann je nach Sprachanteil, Token-Ausgabe, Tarif, Steuern, Wiederholungsversuchen und Anbieteränderungen abweichen.",
  "Final transcript": "Finales Transkript",
  "Remote voices coming through your speakers are separated. People sharing the selected microphone currently appear together as":
    "Entfernte Stimmen aus deinen Lautsprechern werden getrennt. Personen, die dasselbe ausgewählte Mikrofon verwenden, erscheinen derzeit gemeinsam als",
  v: "v",
  "Voice Library": "Stimmenbibliothek",
  saved: "gespeichert",
  speaker: "Sprecher",
  speakers: "Sprecher",
  "Try again": "Erneut versuchen",
  "Name saved speaker {{name}}": "Gespeicherten Sprecher {{name}} benennen",
  match: "Treffer",
  matches: "Treffer",
  SCRIBER_OUTLOOK_CLIENT_ID: "SCRIBER_OUTLOOK_CLIENT_ID",
  "Next event, {{count}} participants": "Nächster Termin, {{count}} Teilnehmer",
  Region: "Region",
  "Update app": "App aktualisieren",
  "Transcription language": "Transkriptionssprache",
  Microphone: "Mikrofon",
  choice: "Auswahl",
  choices: "Auswahlmöglichkeiten",
  "{{name}} will no longer be recognized automatically in future meetings. Existing transcripts stay intact.":
    "{{name}} wird in künftigen Meetings nicht mehr automatisch erkannt. Bestehende Transkripte bleiben unverändert.",
} satisfies TranslationCatalog;
