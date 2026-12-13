import type { TranslationCatalog } from "@/i18n/types";

export const settingsTranslations = {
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
  "Confirm the installation in Chrome, then allow YouTube sign-in in the add-on when sending a video.":
    "Bestätige die Installation in Chrome. Gib anschließend beim Übertragen eines Videos im Add-on deine YouTube-Anmeldung frei.",
  "Sign in to YouTube in a private browser window. No add-on is required. Scriber uses only your YouTube sign-in, for up to two hours or until Scriber closes.":
    "Melde dich in einem privaten Browserfenster bei YouTube an. Dafür ist kein Add-on nötig. Scriber verwendet nur deine YouTube-Anmeldung, höchstens zwei Stunden oder bis Scriber geschlossen wird.",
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
  "Optional: the Scriber browser add-on can reuse your YouTube sign-in when you send a video, reducing repeated sign-in prompts.":
    "Optional: Mit dem Scriber-Browser-Add-on wird deine YouTube-Anmeldung beim Übertragen eines Videos übernommen. So musst du dich seltener erneut anmelden.",
  "YouTube requires sign-in. Connect your YouTube account below to continue.":
    "YouTube verlangt eine Anmeldung. Verbinde unten dein YouTube-Konto, um fortzufahren.",
  "YouTube rejected playback extraction. Connect a fresh YouTube sign-in below to try again.":
    "YouTube hat das Laden abgelehnt. Melde dich unten erneut bei YouTube an, um es noch einmal zu versuchen.",
  "Start the video with the Scriber browser extension. Allow YouTube sign-in once in its toolbar popup; future videos use it automatically. The session stays on this computer for up to two hours or until Scriber closes.":
    "Starte das Video über die Scriber-Browsererweiterung. Gib im Erweiterungssymbol einmal deine YouTube-Anmeldung frei; weitere Videos verwenden sie automatisch. Die Sitzung bleibt auf diesem Computer, höchstens zwei Stunden oder bis Scriber geschlossen wird.",
  "Advanced: import a sign-in file": "Erweitert: Anmeldedatei importieren",
  "YouTube requires sign-in. Start this video with the Scriber browser extension and allow YouTube sign-in once.":
    "YouTube verlangt eine Anmeldung. Starte dieses Video über die Scriber-Browsererweiterung und gib dort einmal deine YouTube-Anmeldung frei.",
  "YouTube rejected playback extraction. Open the video in your browser and start it again with the Scriber extension.":
    "YouTube hat das Laden abgelehnt. Öffne das Video im Browser und starte es erneut über die Scriber-Erweiterung.",
  "YouTube rejected playback extraction. Try a fresh YouTube sign-in. If it still fails, an upstream YouTube fix is needed.":
    "YouTube hat das Laden des Videos abgelehnt. Versuche eine frisch exportierte YouTube-Anmeldung. Scheitert es weiterhin, ist eine Korrektur bei yt-dlp oder YouTube erforderlich.",
  "How to export YouTube sign-in": "Anleitung: YouTube-Anmeldung exportieren",
  "YouTube requires sign-in. Import your YouTube sign-in in Settings, then retry this video.":
    "YouTube verlangt eine Anmeldung. Importiere deine YouTube-Anmeldung in den Einstellungen und wiederhole das Video.",
  "YouTube sign-in": "YouTube-Anmeldung",
  "If YouTube asks you to sign in, import an exported YouTube cookies.txt file, then retry the video. Only YouTube cookies are used, for up to two hours or until Scriber closes.":
    "Wenn YouTube eine Anmeldung verlangt, importiere eine exportierte YouTube-cookies.txt-Datei und wiederhole das Video. Verwendet werden nur YouTube-Cookies, höchstens zwei Stunden oder bis Scriber geschlossen wird.",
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
  "Local dictation in Remote Desktop (experimental)": "Lokal diktieren in Remote Desktop (experimentell)",
  "Windows: keep dictation hotkeys local in the classic Remote Desktop client, including full screen. Enable clipboard sharing to paste into the remote text field. Requires a modifier with a letter, digit, function key, Space, Enter, Tab or Escape.":
    "Windows: Diktierkürzel im klassischen Remote-Desktop-Client lokal verwenden, auch im Vollbild. Aktiviere die Freigabe der Zwischenablage zum Einfügen ins entfernte Textfeld. Erfordert eine Zusatztaste mit Buchstabe, Ziffer, Funktionstaste, Leertaste, Enter, Tab oder Escape.",
  "Remote Desktop hotkeys could not be enabled. Use a modifier with a letter, digit, function key, Space, Enter, Tab or Escape, then try again.":
    "Remote-Desktop-Kürzel konnten nicht aktiviert werden. Verwende eine Zusatztaste mit Buchstabe, Ziffer, Funktionstaste, Leertaste, Enter, Tab oder Escape und versuche es erneut.",
  "Stop after silence": "Bei Stille stoppen",
  "Automatically stops Live Mic after you finish speaking. Applies to new recordings.":
    "Beendet neue Diktate automatisch nach der gewählten Sprechpause.",
  "Silence duration": "Dauer der Stille",
  "1 second": "1 Sekunde",
  "{{seconds}} seconds": "{{seconds}} Sekunden",
  "Automatic stop settings updated.": "Einstellungen für den automatischen Stopp aktualisiert.",
  "Automatic stop settings could not be saved.":
    "Die Einstellungen für den automatischen Stopp konnten nicht gespeichert werden.",
  "Live partials and completed turns · up to 60 minutes · Meta Model API key":
    "Live-Zwischenstände und abgeschlossene Äußerungen · bis 60 Minuten · Meta-Model-API-Schlüssel",
  "Transcribes after stop · files up to 10 minutes · Meta Model API key":
    "Transkription nach dem Stoppen · Dateien bis 10 Minuten · Meta-Model-API-Schlüssel",
  "Native speaker labels and approximate turn timestamps. Maximum 10 minutes per recording.":
    "Native Sprechertrennung und ungefähre Zeitstempel je Äußerung. Maximal 10 Minuten pro Aufnahme.",
  // Languages and shared settings states.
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
  Never: "Nie",
  Unknown: "Unbekannt",
  "Not set": "Nicht festgelegt",
  Default: "Standard",
  auto: "auto",
  en: "en",
  "No microphones available.": "Keine Mikrofone verfügbar.",
  "Mark a microphone with the star to prefer it when connected.":
    "Mit dem Stern legst du fest, welches Mikrofon Scriber bevorzugt.",
  "Your favorite microphone is unavailable. It stays saved for the next connection.":
    "Dein bevorzugtes Mikrofon ist gerade nicht verfügbar. Es bleibt als Favorit gespeichert.",
  "Clear favorite": "Favorit entfernen",
  "Loading devices...": "Geräte werden geladen ...",
  "Select a device...": "Gerät auswählen ...",
  "Device {{number}}": "Gerät {{number}}",
  "{{size}} GB": "{{size}} GB",
  "{{size}} MB": "{{size}} MB",

  // Provider metrics, credentials, and provider-specific guidance.
  "Local (ONNX) - No API Key": "Lokal (ONNX) – kein API-Schlüssel",
  "{{price}}€/M blended, ~{{tokensPerSecond}} Token/s": "{{price}} €/M gemischt, ~{{tokensPerSecond}} Token/s",
  "{{price}}€/M blended, ~{{tokens}} Token/s": "{{price}} €/M gemischt, ~{{tokens}} Token/s",
  "{{price}}€/M with AA Score {{score}}": "{{price}} €/M mit AA-Score {{score}}",
  "{{price}}/M blended · ~{{tokens}} tokens/s": "{{price}}/M gemischt · ~{{tokens}} Token/s",
  "{{price}}/M blended · AA score {{score}} · ~{{tokens}} tokens/s":
    "{{price}}/M gemischt · AA-Score {{score}} · ~{{tokens}} Token/s",
  "{{price}}/M · AA score {{score}}": "{{price}}/M · AA-Score {{score}}",
  "{{price}}€/h with {{errorRate}}% Error": "{{price}} €/h bei {{errorRate}} % Fehlerquote",
  "{{price}}€/h with {{error}}% Error": "{{price}} €/h bei {{error}} % Fehlerquote",
  "{{price}}€/h with model-dependent Error": "{{price}} €/h · variable Fehlerquote",
  "{{price}}/h · WER {{error}}%": "{{price}}/Std. · WER {{error}} %",
  "{{price}}/h · model-dependent WER": "{{price}}/Std. · modellabhängige WER",
  "{{ready}} of {{total}} providers ready": "{{ready}} von {{total}} Anbietern einsatzbereit",
  "Ready only": "Nur einsatzbereite",
  "0,00€/h with model-dependent Error": "0,00 €/h · variable Fehlerquote",
  "Benchmark notes": "Hinweise zu Benchmarks",
  "WER (word error rate) is the share of words a benchmark transcribed incorrectly; lower is better.":
    "Die WER (Wortfehlerrate) gibt an, welcher Anteil der Wörter im Benchmark falsch transkribiert wurde; niedriger ist besser.",
  "AA score compares model answer quality in an independent benchmark; higher is better.":
    "Der AA-Score vergleicht die Antwortqualität von Modellen in einem unabhängigen Benchmark; höher ist besser.",
  "Standard tier · prompts and responses are not used to train Meta models":
    "Standardtarif · Prompts und Antworten werden nicht zum Training von Meta-Modellen verwendet",
  "Contributor tier · prompts and responses may be used to train future Meta models":
    "Contributor-Tarif · Prompts und Antworten dürfen zum Training künftiger Meta-Modelle verwendet werden",
  "Same Muse Spark checkpoint score · not separately benchmarked · Contributor data-use warning applies":
    "Score desselben Muse-Spark-Checkpoints · nicht separat gemessen · Hinweis zur Contributor-Datennutzung gilt",
  "Custom OpenRouter model": "Benutzerdefiniertes OpenRouter-Modell",
  "Enter a canonical author/model code. Scriber applies the OpenRouter Nitro route automatically.":
    "Gib einen kanonischen Code im Format Autor/Modell ein. Scriber verwendet automatisch die OpenRouter-Nitro-Route.",
  "Use custom model": "Benutzerdefiniertes Modell verwenden",
  "Enter a canonical OpenRouter model code such as author/model.":
    "Gib einen kanonischen OpenRouter-Modellcode wie Autor/Modell ein.",
  "Active custom model: {{model}}": "Aktives benutzerdefiniertes Modell: {{model}}",
  "Nitro route · {{model}}": "Nitro-Route · {{model}}",
  "Blended token price uses the listed benchmark blend when available; otherwise it averages input and output rates.":
    "Der gemischte Tokenpreis verwendet, sofern vorhanden, den ausgewiesenen Benchmark-Mix; andernfalls ist er der Mittelwert aus Ein- und Ausgabepreis.",
  "Euro estimates use a fixed rate of {{rate}}. Provider prices may change.":
    "Euro-Beträge sind Schätzungen mit dem festen Kurs {{rate}}. Anbieterpreise können sich ändern.",
  "Provider rate varies": "Anbieterpreis variiert",
  "Estimate for one hour with separate microphone and system-audio tracks. Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes. Azure MAI-Transcribe-2.5 launch pricing applies through December 31, 2026.":
    "Schätzung für eine Stunde mit getrennten Mikrofon- und Systemaudiospuren. Tatsächliche Kosten können je nach Sprachanteil, Textausgabe, Tarif, Steuern, Wiederholungen und Anbieteränderungen abweichen. Der Einführungspreis für Azure MAI-Transcribe-2.5 gilt bis zum 31.12.2026.",
  "Microsoft MAI · OpenRouter": "Microsoft MAI · OpenRouter",
  "Microsoft MAI · Azure direct": "Microsoft MAI · Azure direkt",
  "One key for STT and AI · about 5% credit purchase fee":
    "Ein Schlüssel für STT und KI · rund 5 % Gebühr beim Guthabenkauf",
  "Azure direct · $0.10/audio hour through December 31, 2026 · no OpenRouter fee":
    "Azure direkt · 0,10 $/Audiostunde bis 31.12.2026 · keine OpenRouter-Gebühr",
  "Gemini 3.5 Transcribe": "Gemini 3.5 Transcribe",
  "Gemini 3.5 Transcribe Live": "Gemini 3.5 Transcribe Live",
  "Interim and final text · smart transcription": "Zwischen- und Endergebnisse · intelligente Transkription",
  "Speaker diarization and word timestamps · final text": "Sprechertrennung und Wortzeitstempel · finaler Text",
  "$0.00 / meeting hour": "0,00 $ / Meetingstunde",
  "{{price}} / meeting hour": "{{price}} / Meetingstunde",
  "~{{price}} / meeting hour": "~{{price}} / Meetingstunde",
  "~${{price}} / meeting hour": "~{{price}} $ / Meetingstunde",
  "{{label}} logo": "{{label}}-Logo",
  "Add API Key": "API-Schlüssel hinzufügen",
  "Get key": "Schlüssel abrufen",
  "Celeris Console": "Celeris-Konsole",
  "OpenAI keys": "OpenAI-Schlüssel",
  "Deepgram console": "Deepgram-Konsole",
  "AssemblyAI dashboard": "AssemblyAI-Dashboard",
  "Meta Model API dashboard": "Meta-Model-API-Dashboard",
  "OpenRouter keys": "OpenRouter-Schlüssel",
  "Google Cloud credentials": "Google-Cloud-Anmeldedaten",
  "Soniox console": "Soniox-Konsole",
  "Smallest AI console": "Smallest-AI-Konsole",
  "Mistral API keys": "Mistral-API-Schlüssel",
  "Modulate.AI API keys": "Modulate.AI-API-Schlüssel",
  "ElevenLabs API keys": "ElevenLabs-API-Schlüssel",
  "Azure MAI Speech resource": "Azure-MAI-Speech-Ressource",
  "Gladia API keys": "Gladia-API-Schlüssel",
  "Groq API keys": "Groq-API-Schlüssel",
  "Speechmatics portal": "Speechmatics-Portal",
  "Soniox API key": "Soniox-API-Schlüssel",
  "Modulate.AI API key": "Modulate.AI-API-Schlüssel",
  "Gemini API key": "Gemini-API-Schlüssel",
  "Meta Model API key": "Meta-Model-API-Schlüssel",
  "Mistral API key": "Mistral-API-Schlüssel",
  "Smallest AI API key": "Smallest-AI-API-Schlüssel",
  "AssemblyAI API key": "AssemblyAI-API-Schlüssel",
  "Deepgram API key": "Deepgram-API-Schlüssel",
  "OpenAI API key": "OpenAI-API-Schlüssel",
  "Azure MAI Speech key and region": "Azure-MAI-Speech-Schlüssel und -Region",
  "Gladia API key": "Gladia-API-Schlüssel",
  "Groq API key": "Groq-API-Schlüssel",
  "Speechmatics API key": "Speechmatics-API-Schlüssel",
  "ElevenLabs API key": "ElevenLabs-API-Schlüssel",
  "Cerebras API key": "Cerebras-API-Schlüssel",
  "Celeris API key": "Celeris-API-Schlüssel",
  "OpenRouter API key": "OpenRouter-API-Schlüssel",
  "Data processing region": "Region der Datenverarbeitung",
  "This selection applies to Soniox realtime and uploaded-audio transcription.":
    "Diese Auswahl gilt für Soniox-Echtzeittranskription und die Transkription hochgeladener Audiodateien.",
  "Soniox data processing region": "Soniox-Region für die Datenverarbeitung",
  "US - Region (default)": "USA – Region (Standard)",
  "Use the standard Soniox US project and API endpoint.":
    "Verwendet das standardmäßige US-Projekt und den US-API-Endpunkt von Soniox.",
  "EUR - Region (recommended for better latency)": "EU – Region (für geringere Latenz empfohlen)",
  "Process and store audio and transcripts in the European Union.":
    "Audio und Transkripte werden in der Europäischen Union verarbeitet und gespeichert.",
  "EU access must be enabled by Soniox first": "Der EU-Zugriff muss zuerst von Soniox freigeschaltet werden",
  "Email Soniox with your Organization ID so they can enable regional deployments. Then open the Soniox API Console, create a new project with the European Union region, and paste that separate EU project's API key above. The selected region and API key must match.":
    "Sende Soniox deine Organisations-ID per E-Mail, damit regionale Bereitstellungen freigeschaltet werden können. Öffne anschließend die Soniox-API-Konsole, erstelle ein neues Projekt mit der Region Europäische Union und füge oben den API-Schlüssel dieses separaten EU-Projekts ein. Ausgewählte Region und API-Schlüssel müssen übereinstimmen.",
  "Open Soniox API Console": "Soniox-API-Konsole öffnen",
  "Email Soniox support": "Soniox-Support per E-Mail kontaktieren",
  "Read the official setup guide": "Offizielle Einrichtungsanleitung lesen",
  Credential: "Anmeldedaten",
  "Add or update the credential for this provider.":
    "Füge die Anmeldedaten für diesen Anbieter hinzu oder aktualisiere sie.",
  "Enter {{provider}} credential": "{{provider}}-Anmeldedaten eingeben",
  "Hide credential": "Anmeldedaten ausblenden",
  "Show credential": "Anmeldedaten anzeigen",
  "Open provider page": "Anbieterseite öffnen",
  Open: "Öffnen",

  // Meeting transcription provider explanations.
  "Keeps live and final transcription with the same service. Separates speakers on shared microphones and system audio and keeps exact timing for meetings up to 5 hours.":
    "Verwendet denselben Dienst für Live- und finale Transkription. Trennt Sprecher an gemeinsam genutzten Mikrofonen sowie im Systemaudio und erhält bei Meetings bis zu 5 Stunden exakte Zeitangaben.",
  "Strong speaker naming and timing for meetings up to 5 hours.":
    "Zuverlässige Sprecherbenennung und Zeitangaben für Meetings bis zu 5 Stunden.",
  "Includes speaker names and timing for recordings up to 30 minutes.":
    "Enthält Sprechernamen und Zeitangaben für Aufnahmen bis zu 30 Minuten.",
  "Includes word timing and speaker names. The current Scriber setup is not recommended for 5-hour meetings.":
    "Enthält Wortzeitangaben und Sprechernamen. Die aktuelle Scriber-Konfiguration wird für 5-stündige Meetings nicht empfohlen.",
  "Includes speaker names and timing for recordings up to 2 hours 15 minutes.":
    "Enthält Sprechernamen und Zeitangaben für Aufnahmen bis zu 2 Stunden und 15 Minuten.",
  "Can include speaker names when they are available.": "Kann Sprechernamen übernehmen, wenn sie verfügbar sind.",
  "Includes speaker names in the completed transcript.": "Enthält Sprechernamen im fertigen Transkript.",
  "Creates the final transcript quickly. Scriber can add speaker names on this device.":
    "Erstellt das finale Transkript schnell. Scriber kann auf diesem Gerät Sprechernamen ergänzen.",
  "Creates the final transcript, then Scriber can add speaker names on this device.":
    "Erstellt das finale Transkript; anschließend kann Scriber auf diesem Gerät Sprechernamen ergänzen.",
  "MAI-Transcribe-2.5 creates the final transcript with native speaker separation, word timestamps, and clean text. Optional live captions use Soniox. Azure launch price: $0.10/audio hour through December 31, 2026.":
    "MAI-Transcribe-2.5 erstellt das fertige Transkript mit eigener Sprechertrennung, Wortzeitstempeln und bereinigtem Text. Optionale Live-Untertitel verwenden Soniox. Azure-Einführungspreis: 0,10 $/Audiostunde bis 31.12.2026.",
  "MAI-Transcribe-2.5 produces clean text through OpenRouter using the same key as summaries and cloud cleanup. Scriber can add speaker names on this device.":
    "MAI-Transcribe-2.5 liefert bereinigten Text über OpenRouter. Dafür gilt derselbe Schlüssel wie für Zusammenfassungen und Cloud-Bereinigung. Scriber kann auf diesem Gerät Sprechernamen ergänzen.",
  "Creates one multilingual final transcript for meetings up to 3 hours without Modulate enrichment signals. Scriber can add speaker names on this device.":
    "Erstellt ein mehrsprachiges finales Transkript für Meetings bis zu 3 Stunden, ohne Anreicherungssignale von Modulate anzufordern. Scriber kann auf diesem Gerät Sprechernamen ergänzen.",
  "Configured local model": "Konfiguriertes lokales Modell",

  // Load, save, and action feedback.
  "Saved speakers unavailable ({{status}})": "Gespeicherte Sprecher nicht verfügbar ({{status}})",
  "Microphones unavailable ({{status}})": "Mikrofone nicht verfügbar ({{status}})",
  "Meeting transcription options unavailable ({{status}})":
    "Optionen für die Meeting-Transkription nicht verfügbar ({{status}})",
  "Speaker model unavailable ({{status}})": "Sprechermodell nicht verfügbar ({{status}})",
  "Outlook status unavailable ({{status}})": "Outlook-Status nicht verfügbar ({{status}})",
  "Saved speaker deleted": "Gespeicherter Sprecher gelöscht",
  "Speaker name saved": "Sprechername gespeichert",
  "Saved speaker could not be updated": "Gespeicherter Sprecher konnte nicht aktualisiert werden",
  "Voice recognition ready": "Stimmerkennung ist bereit",
  "Scriber can now recognize familiar speakers in new meetings.":
    "Scriber kann vertraute Sprecher jetzt in neuen Meetings erkennen.",
  "Voice recognition download failed": "Download der Stimmerkennung fehlgeschlagen",
  "{{name}} is ready": "{{name}} ist bereit",
  "is ready": "ist bereit",
  "Scriber can match this voice in future meetings.": "Scriber kann diese Stimme künftig in Meetings zuordnen.",
  "Duplicate speakers merged": "Doppelte Sprecher zusammengeführt",
  "Speakers could not be merged": "Sprecher konnten nicht zusammengeführt werden",
  "Continue in your browser": "Im Browser fortfahren",
  "Outlook calendar synchronized": "Outlook-Kalender synchronisiert",
  "Outlook calendar selection saved": "Outlook-Kalenderauswahl gespeichert",
  "Outlook calendar could not be selected": "Outlook-Kalender konnte nicht ausgewählt werden",
  "Outlook disconnected": "Outlook getrennt",
  "Outlook action failed": "Outlook-Aktion fehlgeschlagen",
  "Failed to load settings": "Einstellungen konnten nicht geladen werden",
  "Failed to load microphones": "Mikrofone konnten nicht geladen werden",
  "Could not load settings": "Einstellungen konnten nicht geladen werden",
  "The requested settings action failed.": "Die angeforderte Einstellungsaktion ist fehlgeschlagen.",
  "Save failed": "Speichern fehlgeschlagen",
  Saved: "Gespeichert",
  "{{provider}} settings updated.": "{{provider}}-Einstellungen aktualisiert.",
  "Favorite set": "Favorit festgelegt",
  "Favorite cleared": "Favorit entfernt",
  "This microphone will be used automatically when available.":
    "Dieses Mikrofon wird automatisch verwendet, sobald es verfügbar ist.",
  "No preferred microphone set.": "Kein bevorzugtes Mikrofon festgelegt.",
  "Local model selection updated.": "Auswahl des lokalen Modells aktualisiert.",
  "Quantization updated.": "Quantisierung aktualisiert.",
  "Starting download...": "Download wird gestartet ...",
  "Download finished": "Download abgeschlossen",
  "Model downloaded successfully.": "Modell erfolgreich heruntergeladen.",
  "Download failed": "Download fehlgeschlagen",
  "Model action not confirmed": "Modellaktion nicht bestätigt",
  "Check the model status before trying again.": "Prüfe vor einem erneuten Versuch den Modellstatus.",
  "The model is busy. Wait for the current operation to finish before trying again.":
    "Das Modell ist gerade in Verwendung. Warte, bis der laufende Vorgang abgeschlossen ist, und versuche es erneut.",
  "Scriber could not complete the action (HTTP {{status}}). Check the model status before trying again.":
    "Scriber konnte den Vorgang nicht abschließen (HTTP {{status}}). Prüfe vor einem erneuten Versuch den Modellstatus.",
  "Scriber could not load model status (HTTP {{status}}). Wait a moment and try again.":
    "Scriber konnte den Modellstatus nicht laden (HTTP {{status}}). Warte einen Moment und versuche es erneut.",
  "Scriber could not load model status. Check that the local service is running and try again.":
    "Scriber konnte den Modellstatus nicht laden. Prüfe, ob der lokale Dienst läuft, und versuche es erneut.",
  "ONNX is unavailable. Check your Scriber installation, then try again.":
    "ONNX ist nicht verfügbar. Prüfe deine Scriber-Installation und versuche es erneut.",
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
  "Model removed from cache.": "Modell aus dem Cache entfernt.",
  "Delete failed": "Löschen fehlgeschlagen",
  "Summarization model updated.": "Zusammenfassungsmodell aktualisiert.",
  "Live post-processing model updated.": "Modell für die Live-Nachbearbeitung aktualisiert.",
  "Fallback model updated.": "Fallback-Modell aktualisiert.",
  "Local polishing model could not be loaded.": "Das lokale Nachbearbeitungsmodell konnte nicht geladen werden.",
  "Local polishing model status is invalid.": "Der Status der lokalen Nachbearbeitungsmodelle ist ungültig.",
  "Local model not ready": "Lokales Modell nicht bereit",
  "Install a local model, then choose Use locally.":
    "Installiere ein lokales Modell und wähle anschließend „Lokal verwenden“.",
  "Live cleanup now runs on this device.": "Die Live-Bereinigung läuft jetzt auf diesem Gerät.",
  "Live cleanup now uses the selected cloud model.":
    "Die Live-Bereinigung verwendet jetzt das ausgewählte Cloud-Modell.",
  "Download started": "Download gestartet",
  "The model will stay inactive until you choose Use locally.":
    "Das Modell bleibt inaktiv, bis du „Lokal verwenden“ auswählst.",
  "Download canceled": "Download abgebrochen",
  "Cancellation requested": "Abbruch angefordert",
  "Cancel failed": "Abbruch fehlgeschlagen",
  "Credential not confirmed": "Speichern nicht bestätigt",
  "Your entry is still here. Check the Scriber connection, then save again.":
    "Deine Eingabe bleibt hier erhalten. Prüfe die Verbindung zu Scriber und speichere dann erneut.",
  "Cleanup setting unchanged": "Einstellung zur Nachbearbeitung nicht übernommen",
  "Cleanup setting unconfirmed": "Nachbearbeitung noch ungeklärt",
  "Cloud cleanup may be active. Wait for confirmation before using the cleanup shortcut.":
    "Die Cloud könnte aktiv sein. Prüfe die Einstellung, bevor du mit Nachbearbeitung diktierst.",
  "Check cleanup setting": "Einstellung prüfen",
  "Waiting for Scriber to confirm the cleanup setting.": "Scriber prüft, wo die Nachbearbeitung läuft.",
  "Checking…": "Prüfung läuft…",
  "Local model removed": "Lokales Modell entfernt",
  "Auto-summarize enabled.": "Automatische Zusammenfassung aktiviert.",
  "Auto-summarize disabled.": "Automatische Zusammenfassung deaktiviert.",
  "YouTube captions will be used before audio transcription.":
    "YouTube-Untertitel werden vor der Audiotranskription verwendet.",
  "YouTube videos will always be transcribed from audio.": "YouTube-Videos werden immer aus dem Audio transkribiert.",
  "Voice Library will recognize recurring speakers in new meetings after its local model is installed.":
    "Die Stimmenbibliothek erkennt wiederkehrende Sprecher in neuen Meetings, sobald ihr lokales Modell installiert ist.",
  "Scriber will not learn new voices. Existing saved speakers remain until you delete them.":
    "Scriber lernt keine neuen Stimmen. Bereits gespeicherte Sprecher bleiben erhalten, bis du sie löschst.",
  "Delete failed ({{status}})": "Löschen fehlgeschlagen ({{status}})",
  "Voice data deleted": "Stimmdaten gelöscht",
  "All saved speakers and the local download were removed.":
    "Alle gespeicherten Sprecher und der lokale Download wurden entfernt.",
  "Live post-processing enabled.": "Live-Nachbearbeitung aktiviert.",
  "Live post-processing disabled.": "Live-Nachbearbeitung deaktiviert.",
  "Saved, hotkey refresh failed": "Gespeichert, Hotkey-Aktualisierung fehlgeschlagen",
  "Hotkey updated.": "Hotkey aktualisiert.",
  "Post-processing hotkey updated.": "Hotkey für die Nachbearbeitung aktualisiert.",
  "Meeting hotkey updated.": "Meeting-Hotkey aktualisiert.",
  "Meeting hotkey save failed": "Meeting-Hotkey konnte nicht gespeichert werden",
  "Meeting settings saved": "Meeting-Einstellungen gespeichert",
  "New meetings will use these choices.": "Neue Meetings verwenden diese Auswahl.",
  "Meeting settings could not be saved": "Meeting-Einstellungen konnten nicht gespeichert werden",
  "Component status failed ({{status}})": "Komponentenstatus konnte nicht geladen werden ({{status}})",
  "Install failed ({{status}})": "Installation fehlgeschlagen ({{status}})",
  "Local speaker separation installed": "Lokale Sprechertrennung installiert",
  "Local speaker separation is ready to use.": "Die lokale Sprechertrennung ist einsatzbereit.",
  "Local speaker separation could not be installed": "Lokale Sprechertrennung konnte nicht installiert werden",
  "Summarization prompt updated.": "Prompt für Zusammenfassungen aktualisiert.",
  "Autostart enabled": "Autostart aktiviert",
  "Autostart disabled": "Autostart deaktiviert",
  "Update available": "Update verfügbar",
  "Update check finished": "Update-Prüfung abgeschlossen",
  "Update check failed": "Update-Prüfung fehlgeschlagen",
  "Live post-processing prompt updated.": "Prompt für die Live-Nachbearbeitung aktualisiert.",
  "Live post-processing prompt reset.": "Prompt für die Live-Nachbearbeitung zurückgesetzt.",
  "Update failed": "Update fehlgeschlagen",
  "Weekly update checks enabled.": "Wöchentliche Update-Prüfungen aktiviert.",
  "Automatic update checks disabled.": "Automatische Update-Prüfungen deaktiviert.",
  "Reminder set": "Erinnerung festgelegt",
  "Scriber will remind you about this update tomorrow.": "Scriber erinnert dich morgen an dieses Update.",
  "Update skipped": "Update übersprungen",
  "This version will not be announced again.": "Diese Version wird nicht erneut angekündigt.",
  "Mic pre-warming enabled": "Mikrofon-Vorwärmung aktiviert",
  "Mic pre-warming disabled": "Mikrofon-Vorwärmung deaktiviert",
  "Silero voice detection enabled.": "Silero-Spracherkennung aktiviert.",
  "Silero voice detection disabled.": "Silero-Spracherkennung deaktiviert.",
  "Silero voice detection could not be saved.": "Die Silero-Spracherkennung konnte nicht gespeichert werden.",
  "Mikrofon getrennt": "Mikrofon getrennt",
  "Das ausgewahlte Mikrofon ist nicht mehr verfugbar. Es wurde auf Default zuruckgestellt.":
    "Das ausgewählte Mikrofon ist nicht mehr verfügbar. Es wurde auf das Standardgerät zurückgesetzt.",
  "Microphone disconnected": "Mikrofon getrennt",
  "The selected microphone is no longer available. Scriber switched back to the Windows default.":
    "Das ausgewählte Mikrofon ist nicht mehr verfügbar. Scriber hat auf das Windows-Standardmikrofon zurückgeschaltet.",
  "Favorite mic restored": "Favorisiertes Mikrofon wiederhergestellt",
  "Favorite microphone '{{microphone}}' is available again.":
    "Das favorisierte Mikrofon „{{microphone}}“ ist wieder verfügbar.",
  "Favorite microphone '{{name}}' is available again.": "Das favorisierte Mikrofon „{{name}}“ ist wieder verfügbar.",

  // Local model and desktop-update statuses.
  Downloaded: "Heruntergeladen",
  Downloading: "Wird heruntergeladen",
  Error: "Fehler",
  "Not downloaded": "Nicht heruntergeladen",
  Skipped: "Übersprungen",
  Later: "Später",
  "Not checked": "Nicht geprüft",
  "Not configured": "Nicht konfiguriert",
  "Automatic checks disabled": "Automatische Prüfungen deaktiviert",
  "When Scriber starts": "Beim Start von Scriber",
  "Check failed": "Prüfung fehlgeschlagen",
  "No newer version": "Keine neuere Version",
  "Cloud streaming": "Cloud-Streaming",
  "True realtime STT streams.": "Streamt STT in Echtzeit.",
  "Cloud async / segmented / batch": "Cloud – asynchron / segmentiert / Stapelverarbeitung",
  "Uploads completed speech segments or finalizes captured audio after recording stops.":
    "Lädt abgeschlossene Sprachsegmente hoch oder finalisiert das aufgenommene Audio nach dem Ende der Aufnahme.",
  Local: "Lokal",
  "Local ONNX": "Lokal (ONNX)",
  "Local ONNX STT": "Lokale ONNX-STT",
  "Runs on this device.": "Wird auf diesem Gerät ausgeführt.",
  "Select provider": "Anbieter auswählen",

  // Transcription settings.
  "Custom vocabulary": "Benutzerdefiniertes Vokabular",
  "Names, brands, and domain terms passed to supported STT providers.":
    "Namen, Marken und Fachbegriffe, die an unterstützte STT-Anbieter übergeben werden.",
  "Enter terms, one per line...": "Begriffe eingeben, einen pro Zeile ...",
  "Live post-processing": "Live-Nachbearbeitung",
  "A separate live-mic shortcut cleans dictation before paste. Files and YouTube stay unchanged.":
    "Ein eigener Live-Mikrofon-Hotkey bereinigt Diktate vor dem Einfügen. Dateien und YouTube bleiben unverändert.",
  "Post-processing hotkey": "Hotkey für die Nachbearbeitung",
  "Starts Live Mic with cleanup enabled.": "Startet das Live-Mikrofon mit aktivierter Bereinigung.",
  "Processing engine": "Verarbeitungsart",
  "Cleanup runs only on this device. A failure returns the original transcript.":
    "Die Bereinigung läuft nur auf diesem Gerät. Bei einem Fehler wird das ursprüngliche Transkript verwendet.",
  "Cleanup uses the selected cloud model and custom prompt.":
    "Die Bereinigung verwendet das ausgewählte Cloud-Modell und den eigenen Prompt.",
  Cloud: "Cloud",
  "Local polishing model": "Lokales Nachbearbeitungsmodell",
  Experimental: "Experimentell",
  "When local polishing is available, transcript text stays on this device. Cloud speech recognition may still upload audio.":
    "Wenn die lokale Nachbearbeitung verfügbar ist, bleibt der Transkripttext auf diesem Gerät. Eine Cloud-Spracherkennung kann weiterhin Audio hochladen.",
  "Scriber supports only one local model: LFM2.5 350M quantized with QAD to Q4_0. Praxist by Sapient Intelligence.":
    "Scriber unterstützt nur ein lokales Modell: LFM2.5 350M, mit QAD auf Q4_0 quantisiert. Praxist by Sapient Intelligence.",
  "Loading local polishing model...": "Lokales Nachbearbeitungsmodell wird geladen ...",
  "Local polishing is not available in this Scriber build.":
    "Lokale Nachbearbeitung ist in diesem Scriber-Build nicht verfügbar.",
  "The local polishing model is unavailable in this build.":
    "Das lokale Nachbearbeitungsmodell ist in dieser Version nicht verfügbar.",
  "In use": "Wird verwendet",
  Verifying: "Wird geprüft",
  Canceling: "Wird abgebrochen",
  Canceled: "Abgebrochen",
  "Not installed": "Nicht installiert",
  "Optimized for fast, high-quality German dictation cleanup directly on this device.":
    "Für eine schnelle, hochwertige Bereinigung deutscher Diktate direkt auf diesem Gerät optimiert.",
  "Runtime unavailable": "Lokale Laufzeit nicht verfügbar",
  "The verified local runtime could not start. Reinstall Scriber or use cloud cleanup.":
    "Die geprüfte lokale Laufzeit konnte nicht starten. Installiere Scriber neu oder verwende die Cloud-Bereinigung.",
  "{{model}} download progress": "Downloadfortschritt für {{model}}",
  "Verifying model files...": "Modelldateien werden geprüft ...",
  "Checking local files...": "Lokale Dateien werden geprüft ...",
  "Download failed. Check your internet connection and available disk space.":
    "Download fehlgeschlagen. Prüfe deine Internetverbindung und den freien Speicherplatz.",
  "Downloading model files...": "Modelldateien werden heruntergeladen ...",
  "Canceling download...": "Download wird abgebrochen ...",
  "About {{minutes}} min remaining": "Noch etwa {{minutes}} Min.",
  "Use locally": "Lokal verwenden",
  "Try download again": "Download erneut versuchen",
  "Press the key combination for cleaned live dictation.": "Drücke die Tastenkombination für bereinigte Live-Diktate.",
  "Post-processing hotkey capture area": "Eingabebereich für den Nachbearbeitungs-Hotkey",
  "Post-processing model": "Modell für die Nachbearbeitung",
  "Use a low-cost, low-latency model for simple dictation cleanup.":
    "Verwende für die einfache Diktatbereinigung ein kostengünstiges Modell mit niedriger Latenz.",
  "Select cleanup model": "Bereinigungsmodell auswählen",
  "Fallback model (OpenRouter)": "Fallback-Modell (OpenRouter)",
  "Used through OpenRouter when a direct primary cloud model cannot complete the cleanup.":
    "Wird über OpenRouter verwendet, wenn ein direkt angebundenes primäres Cloud-Modell die Bereinigung nicht abschließen kann.",
  "Select fallback model": "Fallback-Modell auswählen",
  "Live cleanup prompt": "Prompt für die Live-Bereinigung",
  "Use {{placeholder}} where the raw transcript should be inserted.":
    "Verwende {{placeholder}} an der Stelle, an der das Rohtranskript eingefügt werden soll.",
  Use: "Verwende",
  "where the raw transcript should be inserted.": "an der Stelle, an der das Rohtranskript eingefügt werden soll.",
  "Reset prompt": "Prompt zurücksetzen",
  "Summarization prompt": "Prompt für Zusammenfassungen",
  "Controls content and emphasis. Scriber always applies a safe HTML structure for display.":
    "Steuert Inhalt und Schwerpunkte. Scriber verwendet für die Anzeige immer eine sichere HTML-Struktur.",
  "Summarize the key points, decisions, and action items. Keep it concise and structured.":
    "Fasse die wichtigsten Punkte, Entscheidungen und Aufgaben knapp und strukturiert zusammen.",
  "ONNX model": "ONNX-Modell",
  "Local speech recognition is active.": "Die lokale Spracherkennung ist aktiv.",
  "Provider unconfirmed": "Spracherkennung nicht bestätigt",
  "Cloud speech recognition may be active. Check the provider before dictating.":
    "Die Spracherkennung könnte in der Cloud laufen. Prüfe vor dem Diktieren den Anbieter.",
  "Check speech provider": "Anbieter prüfen",
  "Checking speech provider…": "Anbieter wird geprüft…",
  "Speech provider confirmed.": "Anbieter für Spracherkennung bestätigt.",
  "The speech provider change was not confirmed.": "Der Anbieterwechsel wurde nicht bestätigt.",
  "ONNX Runtime": "ONNX Runtime",
  "Download a model once for offline speech recognition.":
    "Lade einmalig ein Modell für die Offline-Spracherkennung herunter.",
  "14 languages with automatic detection": "14 Sprachen mit automatischer Erkennung",
  "The first transcription can take longer while the model loads into memory.":
    "Die erste Transkription kann länger dauern, weil Scriber das Modell in den Arbeitsspeicher lädt.",
  "Languages and model source": "Sprachen und Modellquelle",
  "Unofficial export for local CPU transcription.": "Inoffizieller Export für die lokale Transkription auf der CPU.",
  "No word timestamps.": "Keine Zeitmarken für einzelne Wörter.",
  "{{provider}} is still selected. Choose Local ONNX to transcribe on this device.":
    "{{provider}} ist weiterhin ausgewählt. Wähle „Lokal (ONNX)“, um auf diesem Gerät zu transkribieren.",
  "{{provider}} is still selected. Once Cohere is installed and verified, choose Local ONNX.":
    "{{provider}} bleibt aktiv. Wähle nach der Installation von Cohere „Lokal (ONNX)“.",
  "Cohere uses auto-detect for your current setting. Speech outside the 14 supported languages may be transcribed incorrectly.":
    "Bei dieser Einstellung erkennt Cohere die Sprache automatisch. Außerhalb der 14 unterstützten Sprachen ist die Transkription unzuverlässig.",
  "The separate cleanup shortcut still sends dictated text to the cloud.":
    "Der separate Hotkey für die Nachbearbeitung sendet den diktierten Text weiterhin in die Cloud.",
  "Automatic summaries send file and YouTube transcripts to your summary provider.":
    "Für automatische Zusammenfassungen erhält dein Anbieter die Transkripte von Dateien und YouTube-Videos.",
  "Use Local ONNX": "Lokal (ONNX) verwenden",
  "Local speech recognition was not confirmed.": "Die lokale Spracherkennung wurde nicht bestätigt.",
  "Loading local models...": "Lokale Modelle werden geladen ...",
  "onnx-asr is not installed.": "onnx-asr ist nicht installiert.",
  Model: "Modell",
  "Select local model": "Lokales Modell auswählen",
  Quantization: "Quantisierung",
  "Select quantization": "Quantisierung auswählen",
  int8: "int8",
  fp16: "fp16",
  fp32: "fp32",
  q4: "q4",
  "Downloading...": "Wird heruntergeladen ...",
  Download: "Herunterladen",
  "Speech-to-text provider": "Spracherkennungsanbieter",
  "Choose the primary transcription provider.": "Wähle den primären Transkriptionsanbieter.",
  "Current provider": "Aktueller Anbieter",
  "Model Name": "Modellname",
  "Mistral Segmented (Voxtral)": "Mistral segmentiert (Voxtral)",
  "Mistral Segmented": "Mistral segmentiert",
  "Groq Segmented": "Groq segmentiert",
  "Creates the final transcript with speaker names and word-level timing after the meeting.":
    "Erstellt nach dem Meeting das finale Transkript mit Sprecherzuordnung und Wortzeitstempeln.",
  "{{group}} transcription providers": "Transkriptionsanbieter: {{group}}",

  // Page shell and primary transcription controls.
  "Workspace controls": "Arbeitsbereich-Steuerung",
  "Configure capture, transcription providers, AI processing, credentials, updates, and language behavior.":
    "Konfiguriere Aufnahme, Transkriptionsanbieter, KI-Verarbeitung, Anmeldedaten, Updates und Spracheinstellungen.",
  "Settings sections": "Einstellungsbereiche",
  "Search settings": "Einstellungen suchen",
  "No matching settings.": "Keine passenden Einstellungen gefunden.",
  "Vocabulary & cleanup": "Wortliste & Korrektur",
  "Teach Scriber your terminology and choose how to polish live dictation.":
    "Ergänze häufige Begriffe und lege fest, wie Scriber deine Diktate überarbeitet.",
  "App & updates": "App & Updates",
  "Automatic updates": "Automatische Updates",
  "Filter providers and models": "Anbieter und Modelle filtern",
  "Filter providers and models…": "Anbieter und Modelle filtern…",
  "No providers match these filters.": "Kein Anbieter passt zu diesen Filtern.",
  Transcription: "Transkription",
  "Speech-to-text": "Spracherkennung",
  "API keys": "API-Schlüssel",
  "Add or update access to your transcription and summary providers.":
    "Verwalte die Zugänge für Spracherkennung und Zusammenfassungen.",
  Summarization: "Zusammenfassung",
  Updates: "Updates",
  "Control how audio is captured and how the recording hotkey behaves.":
    "Lege fest, wie Audio aufgenommen wird und wie sich der Aufnahme-Hotkey verhält.",
  Startup: "Startverhalten",
  "Control whether Scriber is ready after Windows login.":
    "Lege fest, ob Scriber nach der Windows-Anmeldung bereitsteht.",
  "Start with Windows": "Mit Windows starten",
  "Launch Scriber when you log in.": "Scriber bei der Anmeldung starten.",
  "Microphone input": "Mikrofoneingang",
  "Choose the active device and keep capture warm when low latency matters.":
    "Wähle das aktive Gerät und halte die Aufnahme für minimale Latenz bereit.",
  "Input device": "Eingabegerät",
  "Default microphone": "Standardmikrofon",
  "Select the active microphone.": "Wähle das aktive Mikrofon.",
  "Select input device": "Eingabegerät auswählen",
  "Select microphone {{microphone}}": "Mikrofon {{microphone}} auswählen",
  "Remove {{microphone}} from favorites": "{{microphone}} aus den Favoriten entfernen",
  "Set {{microphone}} as favorite": "{{microphone}} als Favorit festlegen",
  "Remove from favorites": "Aus Favoriten entfernen",
  "Set as favorite": "Als Favorit festlegen",
  "Favorite microphone is used automatically when connected.":
    "Das favorisierte Mikrofon wird automatisch verwendet, sobald es verbunden ist.",
  "Mic always on": "Mikrofon immer aktiv",
  "Keep the microphone ready for faster dictation. Recognized webcam microphones are released between recordings.":
    "Hält das Mikrofon für einen schnelleren Diktatstart bereit. Erkannte Webcam-Mikrofone gibt Scriber zwischen Aufnahmen frei.",
  "Recording control": "Aufnahmesteuerung",
  "Configure the main hotkey, trigger mode, and recording overlay.":
    "Konfiguriere den Haupt-Hotkey, den Auslösemodus und die Aufnahmeeinblendung.",
  "Recording mode": "Aufnahmemodus",
  "Choose how the hotkey behaves.": "Zum Diktieren einmal drücken oder gedrückt halten.",
  Toggle: "Umschalten",
  "Push-to-talk": "Gedrückt halten",
  "Silero voice detection": "Pausenerkennung mit Silero",
  "Native realtime streams do not need local Silero segmentation. The provider stream or recording stop controls finalization.":
    "Für das gewählte Echtzeitmodell ist keine zusätzliche Pausenerkennung nötig.",
  "Optional. Detect pauses for segmented and async transcription. When off, Silero is not loaded and the recording is transcribed as one continuous segment.":
    "Teilt die Aufnahme bei Sprechpausen. Ist die Option aus, wird die Aufnahme am Stück transkribiert.",
  "Global hotkey": "Globales Tastenkürzel",
  "Shortcut to start or stop recording.": "Tastenkürzel zum Starten oder Beenden der Aufnahme.",
  "Record hotkey": "Aufnahme-Hotkey festlegen",
  "Press the key combination you want to use as a shortcut.":
    "Drücke die Tastenkombination, die du als Hotkey verwenden möchtest.",
  "Hotkey capture area": "Eingabebereich für den Hotkey",
  "Overlay visualization": "Aufnahmeanzeige",
  "Overlay visualization style": "Stil der Aufnahmeanzeige",
  Bars: "Balken",
  "Energy wave": "Energiewelle",
  "Visualizer bars": "Anzahl der Balken",
  "Current count: {{count}}": "Aktuell {{count}}",
  "Controls Live Mic and the classic bar overlay.": "Gilt für das Live-Mikrofon und die Balkenanzeige.",
  "Transcript context": "Transkriptkontext",
  "Give providers and summaries the domain terms and summary behavior they need.":
    "Stelle Anbietern und Zusammenfassungen die benötigten Fachbegriffe und Vorgaben bereit.",

  // Meeting preferences.
  "Choose how new meetings are transcribed, summarized, protected, and connected to Outlook. Changes apply to new meetings.":
    "Lege fest, wie neue Meetings transkribiert, zusammengefasst, geschützt und mit Outlook verbunden werden. Änderungen gelten für neue Meetings.",
  "Choose whether to see live text or wait for the accurate transcript after the meeting.":
    "Lege fest, ob du Live-Text sehen oder auf das genaue Transkript nach dem Meeting warten möchtest.",
  "Meeting transcription timing": "Zeitpunkt der Meeting-Transkription",
  "Transcript after meeting": "Transkript nach dem Meeting",
  "Lowest cost": "Niedrigste Kosten",
  "Records safely without cloud live text. The accurate transcript appears after you stop.":
    "Nimmt sicher ohne Cloud-Live-Text auf. Das genaue Transkript erscheint nach dem Beenden.",
  "Live text + accurate transcript": "Live-Text + genaues Transkript",
  "Live captions": "Live-Untertitel",
  "Shows words while people speak, then transcribes both saved tracks again for the final version.":
    "Zeigt Wörter während des Gesprächs an und transkribiert anschließend beide gespeicherten Spuren erneut für die finale Version.",
  "Estimate for a typical meeting hour with separate microphone and system-audio tracks. Provider prices can change.":
    "Schätzung für eine typische Meetingstunde mit getrennten Mikrofon- und Systemaudiospuren. Anbieterpreise können sich ändern.",
  "Estimate for one hour with separate microphone and system-audio tracks. Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes.":
    "Schätzung für eine Stunde mit getrennten Mikrofon- und Systemaudiospuren. Die tatsächliche Abrechnung kann je nach Sprachanteil, Token-Ausgabe, Tarif, Steuern, Wiederholungsversuchen und Anbieteränderungen abweichen.",
  "Estimate for one hour with separate microphone and system-audio tracks. Actual invoices can vary with speech volume, token output, plan, taxes, retries, and provider changes. Deepgram uses the conservative multilingual Nova-3 rate; a fixed monolingual language can cost less.":
    "Schätzung für eine Stunde mit getrennten Mikrofon- und Systemaudiospuren. Die tatsächliche Abrechnung kann je nach Sprachanteil, Token-Ausgabe, Tarif, Steuern, Wiederholungsversuchen und Anbieteränderungen abweichen. Für Deepgram wird vorsichtshalber der mehrsprachige Nova-3-Tarif angesetzt; eine feste einsprachige Auswahl kann günstiger sein.",
  "Live text": "Live-Text",
  "Shows words from your microphone and speakers as people talk.":
    "Zeigt während des Gesprächs Wörter aus Mikrofon und Lautsprechern an.",
  Off: "Aus",
  "No live provider cost": "Keine Kosten für einen Live-Anbieter",
  "Soniox Realtime": "Soniox Realtime",
  "Final transcript": "Finales Transkript",
  "Choose the service that creates the accurate transcript and speaker names after the meeting.":
    "Wähle den Dienst, der nach dem Meeting das genaue Transkript und die Sprechernamen erstellt.",
  "Final meeting transcription model": "Modell für die finale Meeting-Transkription",
  "Recommended: {{provider}}": "Empfohlen: {{provider}}",
  "Recommended: ": "Empfohlen: ",
  Recommended: "Empfohlen",
  "Ready for 5 hours": "Für 5 Stunden geeignet",
  "Not for 5-hour meetings": "Nicht für 5-stündige Meetings geeignet",
  "Includes speaker names and exact timing.": "Enthält Sprechernamen und exakte Zeitangaben.",
  "Scriber can add speaker names on this device.": "Scriber kann auf diesem Gerät Sprechernamen ergänzen.",
  "Works with meetings up to 5 hours.": "Funktioniert mit Meetings bis zu 5 Stunden.",
  "Choose a 5-hour option for very long meetings.": "Wähle für sehr lange Meetings eine Option für 5 Stunden.",
  "Remote voices coming through your speakers are separated. People sharing the selected microphone currently appear together as You.":
    "Entfernte Stimmen aus deinen Lautsprechern werden getrennt. Personen, die dasselbe ausgewählte Mikrofon verwenden, erscheinen derzeit gemeinsam als „Du“.",
  "Remote voices coming through your speakers are separated. People sharing the selected microphone currently appear together as":
    "Entfernte Stimmen aus deinen Lautsprechern werden getrennt. Personen, die dasselbe ausgewählte Mikrofon verwenden, erscheinen derzeit gemeinsam als",
  "Remote voices and people sharing the selected microphone are separated when speaker detection is available. A single detected microphone speaker appears as You.":
    "Entfernte Stimmen und Personen am gemeinsam genutzten Mikrofon werden getrennt, wenn die Sprechererkennung verfügbar ist. Ein einzelner erkannter Mikrofonsprecher erscheint als „Du“.",
  You: "Du",
  "During meeting": "Während des Meetings",
  "After meeting": "Nach dem Meeting",
  "Estimated total": "Geschätzte Gesamtkosten",
  "Prices checked {{date}}": "Preise geprüft am {{date}}",
  "Prices checked": "Preise geprüft",
  "Add speaker names locally": "Sprechernamen lokal hinzufügen",
  "When the chosen service cannot identify speakers, Scriber can do it on this device for File, YouTube, and Meetings.":
    "Wenn der ausgewählte Dienst Sprecher nicht erkennen kann, kann Scriber dies auf diesem Gerät für Datei-, YouTube- und Meeting-Transkriptionen übernehmen.",
  "Add speaker names on this device when needed": "Sprechernamen bei Bedarf auf diesem Gerät hinzufügen",
  "Local speaker separation": "Lokale Sprechertrennung",
  Installed: "Installiert",
  "Unavailable in this build": "In diesem Build nicht verfügbar",
  "Optional download": "Optionaler Download",
  "Separates speakers on this device for recordings up to 60 minutes. For longer recordings, choose a service that already includes speaker names.":
    "Trennt Sprecher auf diesem Gerät bei Aufnahmen bis zu 60 Minuten. Wähle für längere Aufnahmen einen Dienst, der Sprechernamen bereits unterstützt.",
  "Install speaker tool": "Sprecherwerkzeug installieren",
  "v{{version}} · {{size}} MB installed locally": "v{{version}} · {{size}} MB lokal installiert",
  v: "v",
  "MB installed locally": "MB lokal installiert",
  "This version of Scriber does not include local speaker separation. Update Scriber or choose a service that includes speaker names.":
    "Diese Scriber-Version enthält keine lokale Sprechertrennung. Aktualisiere Scriber oder wähle einen Dienst, der Sprechernamen unterstützt.",
  "Keep live sentences together": "Live-Sätze zusammenhalten",
  "Smart Turn V3 improves where the live preview ends a thought. It does not change the final transcript or its price.":
    "Smart Turn V3 verbessert, an welcher Stelle die Live-Vorschau einen Gedanken beendet. Das finale Transkript und dessen Preis bleiben unverändert.",
  "Keep meeting live sentences together across short pauses":
    "Live-Sätze in Meetings über kurze Pausen hinweg zusammenhalten",
  "Why Scriber does not upload one-minute pieces": "Warum Scriber keine einminütigen Abschnitte hochlädt",
  "Small cloud requests do not reduce the audio duration you pay for and can reset speaker labels or cut words at the boundary. Scriber instead protects audio locally every 30 seconds, then gives the final service the longest supported context.":
    "Kleine Cloud-Anfragen verringern nicht die berechnete Audiodauer und können Sprecherbezeichnungen zurücksetzen oder Wörter an Abschnittsgrenzen abschneiden. Scriber sichert das Audio stattdessen alle 30 Sekunden lokal und übergibt dem finalen Dienst anschließend den längsten unterstützten Kontext.",
  "Clean up meeting audio": "Meeting-Audio bereinigen",
  "Reduces speaker echo, background noise, and reverberation locally on your computer.":
    "Reduziert Lautsprecherechos, Hintergrundgeräusche und Hall lokal auf deinem Computer.",
  "Summaries and storage": "Zusammenfassungen und Speicherung",
  "Choose how Scriber creates the meeting brief and how long it keeps local audio.":
    "Lege fest, wie Scriber die Meeting-Zusammenfassung erstellt und wie lange lokales Audio aufbewahrt wird.",
  "Meeting shortcut": "Meeting-Hotkey",
  "Open the meeting workspace from anywhere in Windows.": "Öffnet den Meeting-Arbeitsbereich von überall in Windows.",
  "Press the key combination that should open the meeting workspace.":
    "Drücke die Tastenkombination, die den Meeting-Arbeitsbereich öffnen soll.",
  "Meeting shortcut capture area": "Eingabebereich für den Meeting-Hotkey",
  "Summary model": "Zusammenfassungsmodell",
  "Creates the summary, decisions, action items, and answers after the transcript is ready.":
    "Erstellt Zusammenfassung, Entscheidungen, Aufgaben und Antworten, sobald das Transkript bereit ist.",
  "Meeting summary model": "Modell für Meeting-Zusammenfassungen",
  "Create meeting brief automatically": "Meeting-Zusammenfassung automatisch erstellen",
  "Creates the summary, decisions, and action items when transcription is finished.":
    "Erstellt Zusammenfassung, Entscheidungen und Aufgaben nach Abschluss der Transkription.",
  "Automatically analyze completed meetings": "Abgeschlossene Meetings automatisch analysieren",
  "Keep meeting audio": "Meeting-Audio aufbewahren",
  "Choose how long audio stays on this device. The transcript and notes remain until you delete them.":
    "Lege fest, wie lange Audio auf diesem Gerät bleibt. Transkript und Notizen bleiben erhalten, bis du sie löschst.",
  "Default meeting audio retention": "Standardmäßige Aufbewahrung von Meeting-Audio",
  "Until deleted": "Bis zum Löschen",
  "7 days": "7 Tage",
  "30 days": "30 Tage",
  "90 days": "90 Tage",
  "Protected every 30 seconds.": "Alle 30 Sekunden gesichert.",
  "Scriber saves audio and transcript progress while the meeting runs, so a crash should not lose the whole meeting.":
    "Scriber speichert während des Meetings den Audio- und Transkriptfortschritt, sodass bei einem Absturz nicht das gesamte Meeting verloren gehen sollte.",

  // Voice Library.
  "Voice Library": "Stimmenbibliothek",
  "Optionally remember familiar voices and add their names in future meetings. Voice data stays on this device and is never included in exports or support files.":
    "Speichert auf Wunsch vertraute Stimmen und ergänzt ihre Namen in künftigen Meetings. Stimmdaten bleiben auf diesem Gerät und werden nie in Exporte oder Supportdateien aufgenommen.",
  "Recognize familiar speakers": "Vertraute Sprecher erkennen",
  "Turn this on only when everyone has agreed. Saved voice data stays on this device.":
    "Aktiviere dies nur mit Zustimmung aller Beteiligten. Gespeicherte Stimmdaten bleiben auf diesem Gerät.",
  "Delete voice data": "Stimmdaten löschen",
  "Recognize familiar speakers in future meetings": "Vertraute Sprecher in künftigen Meetings erkennen",
  "Voice recognition download": "Download der Stimmerkennung",
  "A one-time local download. Scriber checks it before use and applies it automatically to new meetings.":
    "Ein einmaliger lokaler Download. Scriber prüft ihn vor der Verwendung und wendet ihn automatisch auf neue Meetings an.",
  Ready: "Bereit",
  "Installed, off": "Installiert, deaktiviert",
  "Turn on first": "Zuerst aktivieren",
  "Voice recognition is ready": "Stimmerkennung ist bereit",
  "Voice recognition is off": "Stimmerkennung ist deaktiviert",
  "Add a short named sample now, or let Scriber learn familiar voices from meetings. Saved voice data never leaves this device.":
    "Füge jetzt eine kurze benannte Probe hinzu oder lasse Scriber vertraute Stimmen aus Meetings lernen. Gespeicherte Stimmdaten verlassen dieses Gerät nie.",
  "Download voice recognition above before adding a named voice sample.":
    "Lade oben zuerst die Stimmerkennung herunter, bevor du eine benannte Stimmprobe hinzufügst.",
  "Turn on familiar speaker recognition before adding a named voice sample.":
    "Aktiviere zuerst die Erkennung vertrauter Sprecher, bevor du eine benannte Stimmprobe hinzufügst.",
  "{{count}} saved speaker": "{{count}} gespeicherter Sprecher",
  "{{count}} saved speakers": "{{count}} gespeicherte Sprecher",
  saved: "gespeichert",
  speaker: "Sprecher",
  speakers: "Sprecher",
  "Add voice": "Stimme hinzufügen",
  "Loading saved speakers": "Gespeicherte Sprecher werden geladen",
  "Saved speakers could not be loaded.": "Gespeicherte Sprecher konnten nicht geladen werden.",
  "Try again": "Erneut versuchen",
  "No saved speakers yet. Add a named voice sample, or let Scriber learn familiar voices from future meetings.":
    "Noch keine Sprecher gespeichert. Füge eine benannte Stimmprobe hinzu oder lasse Scriber vertraute Stimmen aus künftigen Meetings lernen.",
  "Name saved speaker {{name}}": "Gespeicherten Sprecher {{name}} benennen",
  "Rename saved speaker": "Gespeicherten Sprecher umbenennen",
  "Named voice sample saved. {{count}} sample total.": "Benannte Stimmprobe gespeichert. Insgesamt {{count}} Probe.",
  "Named voice sample saved. {{count}} samples total.": "Benannte Stimmprobe gespeichert. Insgesamt {{count}} Proben.",
  sample: "Probe",
  samples: "Proben",
  "{{count}} meeting match. Name saved.": "{{count}} Meeting-Treffer. Name gespeichert.",
  "{{count}} meeting matches. Name saved.": "{{count}} Meeting-Treffer. Name gespeichert.",
  "{{count}} meeting match. Choose a name.": "{{count}} Meeting-Treffer. Namen auswählen.",
  "{{count}} meeting matches. Choose a name.": "{{count}} Meeting-Treffer. Namen auswählen.",
  match: "Treffer",
  matches: "Treffer",
  "Name saved.": "Name gespeichert.",
  "Choose a name.": "Namen auswählen.",
  "Delete saved speaker {{name}}": "Gespeicherten Sprecher {{name}} löschen",
  "Merge duplicate speakers": "Doppelte Sprecher zusammenführen",
  "Keep the correct speaker and merge the duplicate into it.":
    "Behalte den richtigen Sprecher und führe das Duplikat mit ihm zusammen.",
  "Saved speaker to keep": "Zu behaltender Sprecher",
  "Keep speaker…": "Behalten …",
  "Duplicate saved speaker": "Doppelter gespeicherter Sprecher",
  "Merge duplicate…": "Duplikat wählen …",
  "Merge speakers": "Sprecher zusammenführen",
  "Play voice sample for {{name}}": "Stimmprobe von {{name}} abspielen",
  "Stop voice sample for {{name}}": "Stimmprobe von {{name}} stoppen",
  "No sample yet": "Noch keine Probe",
  "Voice sample is unavailable": "Stimmprobe ist nicht verfügbar",
  "Try again. If the problem continues, record a new named sample.":
    "Versuche es erneut. Wenn das Problem bleibt, nimm eine neue benannte Probe auf.",
  "A reference sample will be saved after this voice is heard again.":
    "Eine Referenzprobe wird gespeichert, sobald diese Stimme erneut erkannt wird.",

  // Outlook calendar.
  "The last Microsoft sign-in was canceled. Connect again when you are ready.":
    "Die letzte Microsoft-Anmeldung wurde abgebrochen. Stelle die Verbindung erneut her, wenn du bereit bist.",
  "Microsoft needs you to connect Outlook again before the calendar can refresh.":
    "Microsoft verlangt eine erneute Verbindung mit Outlook, bevor der Kalender aktualisiert werden kann.",
  "Outlook could not be reached. Check your connection, then choose Sync now.":
    "Outlook konnte nicht erreicht werden. Prüfe deine Verbindung und wähle anschließend „Jetzt synchronisieren“.",
  "The last calendar refresh did not finish. Your previously saved meetings are unchanged; choose Sync now to retry.":
    "Die letzte Kalenderaktualisierung wurde nicht abgeschlossen. Deine zuvor gespeicherten Meetings bleiben unverändert; wähle zum erneuten Versuch „Jetzt synchronisieren“.",
  "Outlook calendar": "Outlook-Kalender",
  "Calendar used for meetings": "Für Meetings verwendeter Kalender",
  "Only appointments from this Outlook calendar appear in Scriber.":
    "In Scriber erscheinen nur Termine aus diesem Outlook-Kalender.",
  "Choose Outlook calendar": "Outlook-Kalender auswählen",
  "Unnamed calendar": "Unbenannter Kalender",
  "Connect Outlook once. Scriber then suggests meeting titles and participants and addresses recap emails for you.":
    "Verbinde Outlook einmalig. Scriber schlägt anschließend Meetingtitel und Teilnehmer vor und adressiert Zusammenfassungs-E-Mails für dich.",
  "Checking Outlook": "Outlook wird geprüft",
  "Outlook status could not be checked": "Outlook-Status konnte nicht geprüft werden",
  "Finish signing in with Microsoft": "Microsoft-Anmeldung abschließen",
  "Outlook is connected": "Outlook ist verbunden",
  "Outlook needs to reconnect": "Outlook muss erneut verbunden werden",
  "Outlook is ready to connect": "Outlook kann verbunden werden",
  "Outlook is not available in this release": "Outlook ist in dieser Version nicht verfügbar",
  Checking: "Wird geprüft",
  Unavailable: "Nicht verfügbar",
  Waiting: "Wartet",
  Connected: "Verbunden",
  "Not connected": "Nicht verbunden",
  "Scriber could not check the protected Outlook sign-in right now. Previously synchronized calendar entries stay on this device; choose Check again before reconnecting.":
    "Scriber konnte die geschützte Outlook-Anmeldung gerade nicht prüfen. Zuvor synchronisierte Kalendereinträge bleiben auf diesem Gerät; wähle vor einer erneuten Verbindung „Erneut prüfen“.",
  "Complete the Microsoft sign-in in your browser. This page updates automatically when you return.":
    "Schließe die Microsoft-Anmeldung im Browser ab. Diese Seite wird nach deiner Rückkehr automatisch aktualisiert.",
  "Upcoming meeting titles and participants now appear automatically. Scriber cannot edit your calendar or see your Microsoft password.":
    "Titel und Teilnehmer bevorstehender Meetings erscheinen jetzt automatisch. Scriber kann deinen Kalender nicht bearbeiten und dein Microsoft-Passwort nicht sehen.",
  "Click Connect Outlook below. Microsoft opens in your browser and asks for read-only calendar access.":
    "Klicke unten auf „Outlook verbinden“. Microsoft wird im Browser geöffnet und bittet um schreibgeschützten Kalenderzugriff.",
  "This release was published without Microsoft sign-in. Reinstalling the same version will not fix it. Check for a newer release that lists Outlook calendar support.":
    "Diese Version wurde ohne Microsoft-Anmeldung veröffentlicht. Eine Neuinstallation derselben Version behebt das nicht. Suche nach einer neueren Version, die Outlook-Kalenderunterstützung aufführt.",
  "Connected as": "Verbunden als",
  "Last sync ·": "Letzte Synchronisierung ·",
  "Restart Scriber.": "Scriber neu starten.",
  "Return to this page and check the Outlook status again.":
    "Zu dieser Seite zurückkehren und den Outlook-Status erneut prüfen.",
  "If the message remains, check for a newer Scriber release.":
    "Wenn die Meldung weiterhin angezeigt wird, nach einer neueren Scriber-Version suchen.",
  "Return to the Microsoft sign-in in your browser.": "Zur Microsoft-Anmeldung im Browser zurückkehren.",
  "Finish signing in and allow read-only calendar access.":
    "Anmeldung abschließen und schreibgeschützten Kalenderzugriff erlauben.",
  "Come back to Scriber; this status updates automatically.":
    "Zu Scriber zurückkehren; dieser Status wird automatisch aktualisiert.",
  "Choose Connect Outlook below.": "Unten „Outlook verbinden“ auswählen.",
  "Sign in with Microsoft and allow read-only calendar access.":
    "Bei Microsoft anmelden und schreibgeschützten Kalenderzugriff erlauben.",
  "Return to Scriber; upcoming meetings sync automatically.":
    "Zu Scriber zurückkehren; bevorstehende Meetings werden automatisch synchronisiert.",
  "Check whether a newer Scriber version is available.": "Prüfen, ob eine neuere Scriber-Version verfügbar ist.",
  "Read its release notes and install a version that lists Outlook calendar support.":
    "Die Versionshinweise lesen und eine Version installieren, die Outlook-Kalenderunterstützung aufführt.",
  "Restart Scriber, then return here and choose Connect Outlook.":
    "Scriber neu starten, anschließend hierher zurückkehren und „Outlook verbinden“ auswählen.",
  "Help for self-built copies": "Hilfe für selbst erstellte Builds",
  "Before starting Scriber, set": "Vor dem Start von Scriber festlegen:",
  SCRIBER_OUTLOOK_CLIENT_ID: "SCRIBER_OUTLOOK_CLIENT_ID",
  "to the application ID from your Microsoft Entra public-client registration.":
    "auf die Anwendungs-ID aus deiner Microsoft-Entra-Registrierung für öffentliche Clients.",
  "Next event, {{count}} participants": "Nächster Termin, {{count}} Teilnehmer",
  "Next event,": "Nächster Termin,",
  participants: "Teilnehmer",
  "Check again": "Erneut prüfen",
  "Reopen Microsoft sign-in": "Microsoft-Anmeldung erneut öffnen",
  "Sync now": "Jetzt synchronisieren",
  "Disconnect Outlook": "Outlook trennen",
  "Reconnect Outlook": "Outlook erneut verbinden",
  "Connect Outlook": "Outlook verbinden",

  // API keys and summarization.
  "Manage provider credentials without expanding the whole page.":
    "Verwalte Anmeldedaten der Anbieter, ohne die gesamte Seite aufzuklappen.",
  "Credential required before model selection.": "Vor der Modellauswahl sind Anmeldedaten erforderlich.",
  "Key missing": "Schlüssel fehlt",
  "below, or choose a model that already has credentials.":
    "unten oder wähle ein Modell aus, für das bereits Anmeldedaten hinterlegt sind.",
  "No cloud STT credentials are saved yet.": "Noch keine Cloud-STT-Anmeldedaten gespeichert.",
  "Used for OpenAI STT and summarization.": "Wird für OpenAI-STT und Zusammenfassungen verwendet.",
  "One key unlocks Gemini STT, summaries, and cleanup.":
    "Ein Schlüssel aktiviert Gemini-STT, Zusammenfassungen und Bereinigung.",
  "One OpenRouter API key covers Microsoft MAI STT, summaries, meeting analysis, and cloud cleanup. OpenRouter does not mark up model prices; buying credits currently adds about 5%: 5.5% (minimum $0.80) for standard payments or 5% for crypto.":
    "Ein OpenRouter-API-Schlüssel deckt Microsoft-MAI-STT, Zusammenfassungen, Meeting-Analysen und Cloud-Bereinigung ab. OpenRouter erhebt keinen Aufschlag auf Modellpreise; beim Guthabenkauf fallen derzeit rund 5 % an: 5,5 % (mindestens 0,80 $) bei normalen Zahlungen oder 5 % bei Krypto.",
  "Used for direct Cerebras summary and cleanup models.":
    "Wird für direkte Cerebras-Modelle zur Zusammenfassung und Bereinigung verwendet.",
  "Short structured summaries with an 8K context window":
    "Kurze strukturierte Zusammenfassungen mit einem 8K-Kontextfenster",
  "Used for Celeris summaries in Meetings, YouTube, and File.":
    "Wird für Celeris-Zusammenfassungen in Meetings, YouTube und Datei verwendet.",
  "Used for search and metadata in the YouTube tab.": "Wird für Suche und Metadaten im YouTube-Tab verwendet.",
  "Used for direct Meta summaries in Meetings, YouTube, and File.":
    "Wird für direkte Meta-Zusammenfassungen in Meetings, YouTube und Datei verwendet.",
  "Meta Contributor data-use warning": "Hinweis zur Datennutzung von Meta Contributor",
  "Contributor data use": "Datennutzung im Contributor-Tarif",
  "Meta may use prompts and responses sent with the Contributor model to improve future Meta models. This model is not recommended for sensitive or confidential content.":
    "Meta darf Prompts und Antworten, die mit dem Contributor-Modell gesendet werden, zur Verbesserung künftiger Meta-Modelle verwenden. Dieses Modell wird nicht für sensible oder vertrauliche Inhalte empfohlen.",
  "Contributor availability depends on access for your Meta project. If Meta does not list this model for the project, use Muse Spark 1.3 Standard or request Contributor access in the Meta dashboard.":
    "Die Verfügbarkeit von Contributor hängt vom Zugriff Ihres Meta-Projekts ab. Wenn Meta dieses Modell für das Projekt nicht aufführt, verwenden Sie Muse Spark 1.3 Standard oder beantragen Sie den Contributor-Zugriff im Meta-Dashboard.",
  "Use one Soniox API key and choose where Soniox processes your audio.":
    "Verwende einen Soniox-API-Schlüssel und wähle aus, wo Soniox dein Audio verarbeitet.",
  "One key enables multilingual realtime and batch transcription. Scriber requests final transcript text only and leaves enrichment signals off.":
    "Ein Schlüssel aktiviert mehrsprachige Echtzeit- und Stapeltranskription. Scriber fordert nur den finalen Transkripttext an und lässt Anreicherungssignale deaktiviert.",
  "Enter Modulate.AI API key": "Modulate.AI-API-Schlüssel eingeben",
  "C:\\\\path\\\\to\\\\service-account.json": "C:\\\\path\\\\to\\\\service-account.json",
  northeurope: "northeurope",
  "MAI-Transcribe-2.5": "MAI-Transcribe-2.5",
  "Google Cloud STT uses Cloud credentials, not the Gemini API key. Enter the service account JSON path for the speech.googleapis.com project.":
    "Google Cloud STT verwendet Cloud-Anmeldedaten, nicht den Gemini-API-Schlüssel. Gib den JSON-Pfad des Dienstkontos für das Projekt mit speech.googleapis.com ein.",
  "The key must belong to a region that supports the configured model.":
    "Der Schlüssel muss zu einer Region gehören, die das konfigurierte Modell unterstützt.",
  Region: "Region",
  "Choose the model and automatic summary behavior.":
    "Wähle das Modell und das Verhalten für automatische Zusammenfassungen.",
  "Summary models": "Zusammenfassungsmodelle",
  "Auto-summarize": "Automatisch zusammenfassen",
  "Summarize new transcripts automatically.": "Neue Transkripte automatisch zusammenfassen.",
  "YouTube captions first": "YouTube-Untertitel zuerst",
  "Prefer available captions, then fall back to audio.":
    "Bevorzuge verfügbare Untertitel und verwende andernfalls das Audio.",
  "Use YouTube captions before audio transcription": "YouTube-Untertitel vor der Audiotranskription verwenden",

  // Desktop updates and transcription language.
  "Update app": "App aktualisieren",
  "Keep Scriber current without interrupting recordings.": "Halte Scriber aktuell, ohne Aufnahmen zu unterbrechen.",
  "Update status": "Update-Status",
  "Automatic checks": "Automatische Prüfungen",
  "Weekly background checks via GitHub.": "Wöchentliche Hintergrundprüfungen über GitHub.",
  "Check for updates": "Nach Updates suchen",
  "Install and restart": "Installieren und neu starten",
  "Remind tomorrow": "Morgen erinnern",
  "Skip version": "Version überspringen",
  "Release notes": "Versionshinweise",
  "Choose the interface and spoken languages separately.":
    "Oberfläche und gesprochene Sprache lassen sich getrennt einstellen.",
  "Transcription language": "Transkriptionssprache",
  "With auto-detect, your provider identifies the spoken language.":
    "Mit „Automatisch“ erkennt dein Anbieter die gesprochene Sprache.",

  // Voice enrollment and destructive confirmations.
  "Teach Scriber a voice": "Scriber eine Stimme beibringen",
  "Record one short sample so Scriber can show this person's name in future meeting transcripts.":
    "Nimm eine kurze Probe auf, damit Scriber den Namen dieser Person künftig in Meeting-Transkripten anzeigen kann.",
  "Scriber can now match this voice in future meetings. You can rename or delete it from the list at any time.":
    "Scriber kann diese Stimme künftig in Meetings zuordnen. Du kannst sie jederzeit in der Liste umbenennen oder löschen.",
  "A short reference clip was saved locally so you can verify the name. Nothing was uploaded.":
    "Ein kurzer Referenzclip wurde lokal gespeichert, damit du den Namen prüfen kannst. Es wurde nichts hochgeladen.",
  Done: "Fertig",
  "Person's name": "Name der Person",
  "For example, Alex": "Zum Beispiel Alex",
  "This name appears beside matching transcript segments.":
    "Dieser Name erscheint neben passenden Transkriptabschnitten.",
  Microphone: "Mikrofon",
  "Windows default microphone": "Windows-Standardmikrofon",
  "(currently default)": "(derzeit Standard)",
  " (currently default)": " (derzeit Standard)",
  "Looking for microphones": "Mikrofone werden gesucht",
  "Microphone choices could not be loaded. Windows default can still be used.":
    "Die Mikrofonauswahl konnte nicht geladen werden. Das Windows-Standardmikrofon kann weiterhin verwendet werden.",
  "{{count}} microphone choice found.": "{{count}} Mikrofon gefunden.",
  "{{count}} microphone choices found.": "{{count}} Mikrofone gefunden.",
  choice: "Auswahl",
  choices: "Auswahlmöglichkeiten",
  "Windows default will be used.": "Das Windows-Standardmikrofon wird verwendet.",
  "Starting the microphone": "Mikrofon wird gestartet",
  "Creating the voice profile": "Stimmprofil wird erstellt",
  "Listening to {{name}}": "{{name}} wird aufgenommen",
  "Scriber is finishing the sample on this device. Keep the app open.":
    "Scriber stellt die Probe auf diesem Gerät fertig. Lasse die App geöffnet.",
  "Speak naturally in a quiet room until the recording finishes. Keep Scriber open.":
    "Sprich in einem ruhigen Raum natürlich, bis die Aufnahme beendet ist. Lasse Scriber geöffnet.",
  "Voice sample progress": "Fortschritt der Stimmprobe",
  "The voice sample was not saved.": "Die Stimmprobe wurde nicht gespeichert.",
  "Check the microphone and try again.": "Prüfe das Mikrofon und versuche es erneut.",
  "Scriber listens for about 8 seconds and keeps a short local reference clip so you can verify the saved name. Nothing is uploaded.":
    "Scriber hört etwa 8 Sekunden lang zu und speichert einen kurzen lokalen Referenzclip, damit du den Namen prüfen kannst. Es wird nichts hochgeladen.",
  "Saving voice": "Stimme wird gespeichert",
  "Recording voice": "Stimme wird aufgenommen",
  "Try sample again": "Probe erneut versuchen",
  "Record 8-second sample": "8-sekündige Probe aufnehmen",
  "Delete this saved speaker?": "Diesen gespeicherten Sprecher löschen?",
  "This speaker": "Dieser Sprecher",
  "{{name}} will no longer be recognized automatically in future meetings. Existing transcripts stay intact.":
    "{{name}} wird in künftigen Meetings nicht mehr automatisch erkannt. Bestehende Transkripte bleiben unverändert.",
  "will no longer be recognized automatically in future meetings. Existing transcripts stay intact.":
    "wird in künftigen Meetings nicht mehr automatisch erkannt. Bestehende Transkripte bleiben unverändert.",
  "Delete speaker": "Sprecher löschen",
  "Disconnect Outlook?": "Outlook trennen?",
  "Scriber will remove the protected Microsoft sign-in and its locally synchronized calendar entries. Existing meetings, transcripts, and exports stay available. You can connect this or another Microsoft account again later.":
    "Scriber entfernt die geschützte Microsoft-Anmeldung und die lokal synchronisierten Kalendereinträge. Bestehende Meetings, Transkripte und Exporte bleiben verfügbar. Du kannst dieses oder ein anderes Microsoft-Konto später erneut verbinden.",
  "Keep connected": "Verbunden lassen",
  "Delete all saved voice data?": "Alle gespeicherten Stimmdaten löschen?",
  "This removes every saved speaker and the local voice-recognition download, then turns off future recognition. Existing meetings and transcripts remain available.":
    "Dadurch werden alle gespeicherten Sprecher und der lokale Download für die Stimmerkennung entfernt und die künftige Erkennung deaktiviert. Bestehende Meetings und Transkripte bleiben verfügbar.",
  Preview: "Vorschau",
  "Recording indicator": "Aufnahmeanzeige",
  "Simulated signal without microphone access.": "Beispielsignal ohne Mikrofonzugriff.",
  "Previous style": "Vorheriger Stil",
  "Next style": "Nächster Stil",
  "Use style": "Übernehmen",
  Freeze: "Anhalten",
  Replay: "Wiederholen",
  "Blue Wave": "Blue Wave",
  "Blue flame": "Blaue Flamme",
  "App behavior": "App-Verhalten",
  "Choose startup and diagnostic preferences.": "Startverhalten und Diagnose einstellen.",
  "Diagnostic logging": "Diagnoseprotokoll",
  "Record local logs for troubleshooting.": "Lokale Protokolle zur Fehlersuche aufzeichnen.",
  "Record diagnostic logs": "Diagnoseprotokolle aufzeichnen",
  "When disabled, Scriber stops recording diagnostic logs in the app and backend. Existing logs are kept. You can turn logging back on whenever you need to investigate a problem.":
    "Wenn ausgeschaltet, zeichnet Scriber keine Diagnoseprotokolle mehr in der App und im Hintergrunddienst auf. Vorhandene Protokolle bleiben erhalten. Für die Fehlersuche kannst du die Aufzeichnung jederzeit wieder einschalten.",
  "Session sharing requires add-on version 0.2.1 or later. You can sign in above at any time.":
    "Die Übernahme der Anmeldung benötigt Add-on-Version 0.2.1 oder neuer. Du kannst dich jederzeit oben direkt anmelden.",
} satisfies TranslationCatalog;
