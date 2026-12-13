import type { TranslationCatalog } from "@/i18n/types";
import type { MediaRecoveryText } from "@/lib/media-recovery";

export const mediaRecoveryTranslations = {
  "History check unavailable": "Verlauf konnte nicht geprüft werden",
  "Scriber could not check for a matching transcript. No new job was started.":
    "Scriber konnte nicht feststellen, ob es schon ein Transkript gibt. Es wurde kein neuer Auftrag gestartet.",
  "Check your history first. If you cannot find the recording, try again shortly.":
    "Sieh zuerst im Verlauf nach. Wenn die Aufnahme fehlt, versuche es gleich noch einmal.",
  "File transcription unavailable": "Datei kann gerade nicht transkribiert werden",
  "No transcription provider is ready for this file. No new job was started.":
    "Für diese Datei ist kein Anbieter bereit. Es wurde kein neuer Auftrag gestartet.",
  "Choose an available provider in Settings and check its API key or local model.":
    "Wähle in den Einstellungen einen verfügbaren Anbieter und prüfe den API-Schlüssel oder das lokale Modell.",
  "Back online": "Wieder online",
  "Your search is still here.": "Deine Suchanfrage ist noch da.",
  "Retry when you are ready.": "Du kannst die Suche jetzt erneut starten.",
  "Start not confirmed": "Start nicht bestätigt",
  "The transcription may already be running.": "Die Transkription läuft möglicherweise schon.",
  "Check the history for this recording before starting another transcription.":
    "Prüfe zuerst im Verlauf, ob es für diese Aufnahme schon einen Auftrag gibt.",
  "Summary status unknown": "Status der Zusammenfassung unklar",
  "The summary may still be in progress.": "Die Zusammenfassung wird möglicherweise noch erstellt.",
  "Open the transcript in history and check the summary before requesting another one.":
    "Öffne das Transkript im Verlauf und prüfe vor einer neuen Anfrage den Stand.",
  "Provider result unknown": "Ergebnis beim Anbieter unklar",
  "The provider may already have processed this recording.":
    "Der Anbieter hat die Aufnahme möglicherweise schon verarbeitet.",
  "Check the history and your provider’s usage records before starting a new attempt.":
    "Prüfe vor einem neuen Versuch den Verlauf und die Nutzungsübersicht beim Anbieter.",
  "Saved progress unavailable": "Fortsetzen momentan nicht möglich",
  "Scriber could not verify that this transcription can continue safely.":
    "Scriber konnte den gespeicherten Fortschritt nicht sicher bestätigen.",
  "Check the latest status in history before starting a new attempt.":
    "Prüfe vor einem neuen Versuch den aktuellen Stand im Verlauf.",
  "Transcription interrupted": "Transkription unterbrochen",
  "Scriber has saved progress for this recording.": "Scriber hat den Fortschritt für diese Aufnahme gespeichert.",
  "Resume the transcription to reuse the parts that are already complete.":
    "Setze die Transkription fort, um die fertigen Teile weiterzuverwenden.",
  "You appear to be offline": "Du scheinst offline zu sein",
  "This step needs a connection to an online service.": "Für diesen Schritt benötigt Scriber einen Onlinedienst.",
  "Reconnect to the internet and check that you can open a website.":
    "Stelle die Internetverbindung wieder her und prüfe, ob sich eine Website öffnen lässt.",
  "Scriber service unavailable": "Scriber-Dienst nicht erreichbar",
  "The app received no response from the local Scriber service.":
    "Die App hat vom lokalen Dienst keine Antwort erhalten.",
  "Wait for Scriber to reconnect. If it stays disconnected, reopen the app.":
    "Warte kurz, bis sich Scriber wieder verbindet. Falls nötig, öffne die App erneut.",
  "Scriber session unavailable": "Scriber-Sitzung nicht verfügbar",
  "The local service did not accept this app session.": "Der lokale Dienst hat diese Sitzung abgelehnt.",
  "Reopen Scriber to establish a new session, then try again.":
    "Öffne Scriber erneut, um eine neue Sitzung zu starten, und versuche es noch einmal.",
  "Connection to Scriber interrupted": "Verbindung zu Scriber unterbrochen",
  "The local service did not reply. Work may still be in progress.":
    "Der lokale Dienst hat nicht geantwortet. Der Auftrag könnte noch laufen.",
  "Wait for Scriber to reconnect, then check history before trying again.":
    "Warte, bis Scriber wieder verbunden ist. Prüfe dann zuerst den Verlauf.",
  "Online service unreachable": "Onlinedienst nicht erreichbar",
  "Scriber could not establish or keep a connection to the service.":
    "Scriber konnte den Dienst nicht zuverlässig erreichen.",
  "Check your internet connection. If other sites work, try again later.":
    "Prüfe deine Internetverbindung. Wenn andere Seiten laden, versuche es später erneut.",
  "Response took too long": "Antwort ausgeblieben",
  "Processing may have continued after Scriber stopped waiting for a reply.":
    "Scriber hat nicht rechtzeitig eine Antwort erhalten. Der Auftrag könnte noch laufen.",
  "Search timed out": "Suche hat zu lange gedauert",
  "Scriber did not receive the search results in time.": "Scriber hat die Suchergebnisse nicht rechtzeitig erhalten.",
  "Check your internet connection and repeat the search.": "Prüfe deine Internetverbindung und wiederhole die Suche.",
  "Service temporarily unavailable": "Dienst vorübergehend nicht verfügbar",
  "The service could not complete this request.": "Der Dienst konnte die Anfrage nicht abschließen.",
  "Wait a few minutes, then try this step again.": "Warte ein paar Minuten und wiederhole dann diesen Schritt.",
  "Provider temporarily unavailable": "Anbieter vorübergehend nicht verfügbar",
  "The provider did not return a usable result.": "Der Anbieter hat kein verwertbares Ergebnis übermittelt.",
  "Access denied": "Zugriff verweigert",
  "The service did not accept this request.": "Der Dienst hat die Anfrage abgelehnt.",
  "Reopen Scriber. If the problem persists, check access to the selected service.":
    "Öffne Scriber erneut. Bleibt das Problem bestehen, prüfe den Zugang zum gewählten Dienst.",
  "Check the YouTube API key": "YouTube-API-Schlüssel prüfen",
  "Loading channels requires access to the YouTube Data API.":
    "Zum Laden von Kanälen braucht Scriber Zugriff auf die YouTube Data API.",
  "YouTube denied access": "YouTube hat den Zugriff verweigert",
  "This channel or its videos may be restricted.":
    "Der Zugriff auf den Kanal oder seine Videos ist möglicherweise eingeschränkt.",
  "YouTube quota reached": "YouTube-Kontingent ausgeschöpft",
  "Check the channel link": "Kanallink prüfen",
  "Scriber could not identify a YouTube channel.": "Scriber konnte keinen YouTube-Kanal erkennen.",
  "Enter an @handle, a channel ID or an HTTPS link to a channel.":
    "Gib einen @Namen, eine Kanal-ID oder einen HTTPS-Link zu einem Kanal ein.",
  "Channel not found": "Kanal nicht gefunden",
  "This channel may have moved or been removed.": "Der Kanal wurde möglicherweise verschoben oder entfernt.",
  "Check the channel on YouTube and copy its current link.":
    "Prüfe den Kanal auf YouTube und kopiere seinen aktuellen Link.",
  "Channel request timed out": "Zeitüberschreitung beim Kanalabruf",
  "The channel did not load in time.": "Der Kanal konnte nicht rechtzeitig geladen werden.",
  "Check your internet connection and try again.": "Prüfe deine Internetverbindung und versuche es erneut.",
  "YouTube search needs a valid key with access to the YouTube Data API.":
    "Die Suche benötigt Zugriff auf die YouTube Data API.",
  "In Settings, open API keys and check the YouTube key and its permissions.":
    "Prüfe in den Einstellungen unter „API-Schlüssel“ den YouTube-Schlüssel und seine Rechte.",
  "API key missing": "API-Schlüssel fehlt",
  "Scriber has no key for the selected provider.": "Für den gewählten Anbieter ist kein Schlüssel hinterlegt.",
  "In Settings, open API keys and add the key for the selected provider.":
    "Trage in den Einstellungen unter „API-Schlüssel“ den Schlüssel des gewählten Anbieters ein.",
  "Check the API key": "API-Schlüssel prüfen",
  "The provider did not accept the credentials for this request.": "Der Anbieter hat die Zugangsdaten abgelehnt.",
  "Check the key in Settings and make sure it belongs to the right project.":
    "Prüfe in den Einstellungen, ob der Schlüssel gültig ist und zum richtigen Projekt gehört.",
  "Scriber has no key for the selected summary model.": "Für das Zusammenfassungsmodell fehlt der Schlüssel.",
  "Add the summary provider’s API key in Settings, then retry only the summary.":
    "Hinterlege ihn in den Einstellungen und fordere nur die Zusammenfassung erneut an.",
  "The summary service did not accept the credentials for this request.":
    "Der Dienst für Zusammenfassungen hat den Schlüssel abgelehnt.",
  "Check the summary provider’s API key in Settings, then retry only the summary.":
    "Prüfe ihn in den Einstellungen und fordere nur die Zusammenfassung erneut an.",
  "Provider access denied": "Anbieter verweigert Zugriff",
  "The provider did not authorize this request.": "Der Anbieter hat die Anfrage nicht freigegeben.",
  "Check the project’s permissions and the API key selected in Scriber.":
    "Prüfe die Projektberechtigungen und den in Scriber hinterlegten API-Schlüssel.",
  "Too many requests": "Zu viele Anfragen",
  "The service is limiting how often it accepts requests.": "Der Dienst begrenzt derzeit die Zahl der Anfragen.",
  "Usage limit reached": "Nutzungslimit erreicht",
  "The provider reported a rate or quota limit.": "Das Anfragelimit oder das verfügbare Kontingent ist erreicht.",
  "Wait a few minutes. If it happens again, check the remaining quota in your provider account.":
    "Warte einige Minuten. Prüfe bei Bedarf das Restkontingent in deinem Anbieterkonto.",
  "Provider quota reached": "Kontingent beim Anbieter ausgeschöpft",
  "This request exceeds the allowance for your account.": "Diese Anfrage überschreitet das Kontingent deines Kontos.",
  "Check your quota in the provider account or wait for it to reset.":
    "Prüfe das Kontingent in deinem Anbieterkonto oder warte, bis es erneuert wird.",
  "Check the provider account": "Anbieterkonto prüfen",
  "The provider reported a billing limit or insufficient credit.":
    "Der Anbieter meldet ein erreichtes Ausgabenlimit oder zu wenig Guthaben.",
  "Check the balance, plan and spending limit in your provider account.":
    "Prüfe Guthaben, Tarif und Ausgabenlimit in deinem Anbieterkonto.",
  "YouTube search quota reached": "YouTube-Suchlimit erreicht",
  "The YouTube Data API quota for this project has been used up.":
    "Das Kontingent der YouTube Data API ist aufgebraucht.",
  "Check the quota in the Google project or wait for it to reset.":
    "Prüfe das Kontingent im Google-Projekt oder warte, bis es erneuert wird.",
  "Check the transcription model": "Transkriptionsmodell prüfen",
  "The selected model or its settings could not be used for this recording.":
    "Mit diesen Einstellungen ließ sich die Aufnahme nicht verarbeiten.",
  "Check the model and language in Settings before starting a new transcription.":
    "Prüfe vor einer neuen Transkription Modell und Sprache in den Einstellungen.",
  "Cohere Transcribe 2 needs a download": "Cohere Transcribe 2 herunterladen",
  "The local model is missing or incomplete. No new job was started.":
    "Das lokale Modell fehlt oder ist unvollständig. Es wurde kein neuer Auftrag gestartet.",
  "Download the model in Settings and wait for verification, then try again.":
    "Lade das Modell in den Einstellungen herunter. Versuche es nach der Prüfung erneut.",
  "Local model unavailable": "Lokales Modell nicht verfügbar",
  "Scriber could not load the local transcription model.":
    "Scriber konnte das lokale Transkriptionsmodell nicht laden.",
  "Check the model in Settings and make sure this version of Scriber supports it.":
    "Prüfe in den Einstellungen, ob deine Scriber-Version das Modell unterstützt.",
  "Check your search": "Suchanfrage prüfen",
  "YouTube could not use this search request.": "YouTube konnte diese Suchanfrage nicht verarbeiten.",
  "Enter a shorter search term or paste a direct link to one video.":
    "Gib einen kürzeren Suchbegriff ein oder füge den direkten Link zu einem Video ein.",
  "Check the video link": "Videolink prüfen",
  "Scriber could not identify a YouTube video from this link.":
    "Scriber konnte den Link keinem YouTube-Video zuordnen.",
  "Open the video on YouTube and copy its link using Share.":
    "Öffne das Video auf YouTube und kopiere den Link über „Teilen“.",
  "Video unavailable": "Video nicht verfügbar",
  "YouTube could not provide this video. It may have been removed or restricted.":
    "Das Video wurde möglicherweise entfernt oder der Zugriff eingeschränkt.",
  "Check the link in your browser or choose another available video.":
    "Prüfe den Link im Browser oder wähle ein anderes Video.",
  "Video access restricted": "Videozugriff eingeschränkt",
  "The video is private or limited to channel members.": "Das Video ist privat oder nur für Kanalmitglieder verfügbar.",
  "Check that the video plays in your browser, then connect that YouTube account in Scriber.":
    "Prüfe, ob das Video im Browser läuft, und verbinde dann dieses YouTube-Konto mit Scriber.",
  "YouTube sign-in required": "YouTube-Anmeldung erforderlich",
  "YouTube needs to verify your account before it can play the video.":
    "YouTube muss dein Konto vor der Wiedergabe überprüfen.",
  "Connect your YouTube sign-in in Scriber using an account that can play the video.":
    "Verbinde Scriber mit einem YouTube-Konto, das dieses Video abspielen kann.",
  "Reconnect YouTube": "YouTube erneut verbinden",
  "Scriber could not use the current YouTube sign-in.": "Scriber konnte deine YouTube-Anmeldung nicht verwenden.",
  "Connect your account again in Scriber or import a fresh YouTube sign-in file.":
    "Verbinde dein Konto erneut oder importiere eine aktuelle YouTube-Anmeldedatei.",
  "Video audio unavailable": "Videoton nicht verfügbar",
  "Scriber could not load a usable audio track from YouTube.":
    "Scriber konnte keine nutzbare Tonspur von YouTube laden.",
  "Check that the video plays with sound in your browser. If it does, try again later.":
    "Prüfe im Browser, ob das Video mit Ton läuft. Falls ja, versuche es später erneut.",
  "Not enough disk space": "Nicht genügend Speicherplatz",
  "Scriber needs more room on this computer to save its files.":
    "Scriber benötigt mehr Speicherplatz auf diesem Computer.",
  "Free up space on the drive where Scriber stores its data, then check the job status.":
    "Gib auf dem Laufwerk mit den Scriber-Daten Platz frei und prüfe dann den Auftragsstatus.",
  "Transcript save not confirmed": "Speichern nicht bestätigt",
  "Scriber could not confirm a local copy of the transcript.": "Ob das Transkript lokal gespeichert wurde, ist unklar.",
  "Check free disk space and look in history before transcribing again.":
    "Prüfe den freien Speicherplatz und den Verlauf, bevor du erneut transkribierst.",
  "Media component unavailable": "Medienkomponente fehlt",
  "A component Scriber needs to read the audio is missing or incomplete.":
    "Eine Komponente zum Lesen der Audiodaten fehlt oder ist unvollständig.",
  "Update Scriber or repair the installation before trying again.":
    "Aktualisiere Scriber oder repariere die Installation vor dem nächsten Versuch.",
  "No file data received": "Keine Dateidaten erhalten",
  "The import contains no audio or video data.": "Der Import enthält keine Audio- oder Videodaten.",
  "Make sure the file is fully downloaded and plays locally, then select it again.":
    "Prüfe, ob die Datei vollständig heruntergeladen und lokal abspielbar ist. Wähle sie dann erneut aus.",
  "Unsupported file format": "Dateiformat nicht unterstützt",
  "Scriber cannot read this type of file.": "Scriber kann diesen Dateityp nicht lesen.",
  "Export a copy as MP3, M4A or WAV and select that copy.":
    "Exportiere eine Kopie als MP3, M4A oder WAV und wähle diese Kopie aus.",
  "Audio track unreadable": "Tonspur nicht lesbar",
  "Scriber could not read the audio from this file.": "Scriber konnte den Ton dieser Datei nicht auslesen.",
  "Play the file to check for sound. If it plays, export the audio as MP3 or WAV.":
    "Prüfe beim Abspielen, ob Ton zu hören ist. Falls ja, exportiere den Ton als MP3 oder WAV.",
  "Original file unavailable": "Originaldatei nicht verfügbar",
  "Scriber can no longer open the source file.": "Scriber kann die ursprüngliche Datei nicht mehr öffnen.",
  "Check history first. Select the original file only if you need a new attempt.":
    "Prüfe den Stand im Verlauf. Wähle die Originaldatei nur für einen neuen Versuch aus.",
  "File exceeds the import limit": "Datei überschreitet das Importlimit",
  "This file is too large for Scriber to import.": "Die Datei ist für den Import in Scriber zu groß.",
  "Export a smaller copy or split the recording into shorter files.":
    "Exportiere eine kleinere Kopie oder teile die Aufnahme in kürzere Dateien auf.",
  "Audio exceeds the import limit": "Tonspur überschreitet das Importlimit",
  "Even after preparation, the audio is too large for Scriber to send to this model.":
    "Die aufbereitete Tonspur ist für die Übergabe an dieses Modell zu groß.",
  "Audio exceeds the model limit": "Audiolimit des Modells überschritten",
  "The audio is too large or too long for the selected transcription service.":
    "Die Tonspur ist für den gewählten Dienst zu groß oder zu lang.",
  "Choose a model with a higher limit or use a shorter recording.":
    "Wähle ein Modell mit höherem Limit oder eine kürzere Aufnahme.",
  "No speech recognized": "Keine Sprache erkannt",
  "The transcription produced no text.": "Die Transkription hat keinen Text ergeben.",
  "Check that speech is audible and that the selected language matches the recording.":
    "Prüfe, ob Sprache zu hören ist und die gewählte Sprache zur Aufnahme passt.",
  "Transcript unavailable": "Transkript nicht verfügbar",
  "Scriber could not find this transcript.": "Scriber konnte das Transkript nicht finden.",
  "Refresh the history and open the transcript again if it is still listed.":
    "Aktualisiere den Verlauf und öffne das Transkript erneut, falls es dort noch erscheint.",
  "Summary already in progress": "Zusammenfassung wird bereits erstellt",
  "Scriber kept the existing request for this transcript.": "Scriber verarbeitet die erste Anfrage weiter.",
  "Wait for this summary to finish. You can keep reading the transcript.":
    "Warte auf die Zusammenfassung. Du kannst das Transkript inzwischen lesen.",
  "Transcript not ready": "Transkript noch nicht bereit",
  "A summary needs a completed transcript with text.":
    "Für eine Zusammenfassung wird ein fertiges Transkript mit Text benötigt.",
  "Check the transcription status and make sure there is text to summarize.":
    "Prüfe den Stand der Transkription und ob das Transkript Text enthält.",
  "Check the summary model": "Zusammenfassungsmodell prüfen",
  "The selected model could not produce a complete summary for this transcript.":
    "Das Modell konnte den Text nicht vollständig zusammenfassen.",
  "Choose another summary model in Settings, then retry only the summary.":
    "Wähle in den Einstellungen ein anderes Modell. Wiederhole nur die Zusammenfassung.",
  "Summary interrupted": "Zusammenfassung unterbrochen",
  "Summary generation stopped. The transcript is still available.":
    "Die Erstellung wurde gestoppt. Das Transkript ist weiterhin verfügbar.",
  "Retry just the summary using the existing transcript.":
    "Lass nur die Zusammenfassung aus dem vorhandenen Transkript neu erstellen.",
  "Summary took too long": "Zusammenfassung hat zu lange gedauert",
  "Scriber stopped waiting for the summary service to reply.": "Scriber hat nicht rechtzeitig eine Antwort erhalten.",
  "Check the transcript first. If the summary has stopped, retry only the summary.":
    "Prüfe den Stand im Transkript. Ist der Vorgang beendet, wiederhole nur die Zusammenfassung.",
  "Summary incomplete": "Zusammenfassung unvollständig",
  "Scriber could not finish the summary.": "Scriber konnte die Zusammenfassung nicht fertigstellen.",
  "File import unsuccessful": "Dateiimport fehlgeschlagen",
  "There was a problem preparing the file.": "Beim Vorbereiten der Datei ist ein Fehler aufgetreten.",
  "Check Recent files first. If the file is missing, verify it plays locally before importing it again.":
    "Sieh unter „Letzte Dateien“ nach. Fehlt die Datei, prüfe vor dem Import, ob sie abspielbar ist.",
  "File import interrupted": "Dateiimport unterbrochen",
  "The transfer stopped before Scriber could prepare the file.":
    "Die Übertragung endete, bevor Scriber die Datei vorbereiten konnte.",
  "Select the file again when you are ready to import it.":
    "Wähle die Datei erneut aus, wenn du sie importieren möchtest.",
  "Search unavailable": "Suche nicht verfügbar",
  "Scriber could not load the YouTube results.": "Scriber konnte die YouTube-Ergebnisse nicht laden.",
  "Transcription incomplete": "Transkription unvollständig",
  "Scriber could not finish transcribing this recording.":
    "Scriber konnte die Aufnahme nicht vollständig transkribieren.",
  "Open the transcript and check for saved progress before starting a new attempt.":
    "Öffne das Transkript und prüfe vor einem neuen Versuch, ob Fortschritt gespeichert wurde.",
} satisfies TranslationCatalog & Record<MediaRecoveryText, string>;
