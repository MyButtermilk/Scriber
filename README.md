<p align="center">
  <img src="Frontend/client/public/favicon-dark.svg" width="104" alt="Scriber feather app icon">
</p>

<h1 align="center">Scriber</h1>

<p align="center">
  <strong>Turn live speech, bot-free meetings, YouTube videos, and media files into useful text from one Windows workspace.</strong>
</p>

<p align="center">
  Dictate into any app. Capture calls without a joining bot. Keep every transcript searchable. Choose the cloud or local model that fits the job.
</p>

<p align="center">
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest">
    <img src="https://img.shields.io/badge/Download_for_Windows-126B52?style=for-the-badge&logo=windows11&logoColor=white" alt="Download Scriber for Windows">
  </a>
</p>

<p align="center">
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest"><img src="https://img.shields.io/github/v/release/MyButtermilk/Scriber?style=flat-square&label=latest" alt="Latest Scriber release"></a>
  <a href="https://github.com/MyButtermilk/Scriber/actions/workflows/release-windows.yml"><img src="https://github.com/MyButtermilk/Scriber/actions/workflows/release-windows.yml/badge.svg" alt="Windows release build"></a>
  <img src="https://img.shields.io/badge/Windows-10%2F11-2775C9?style=flat-square&logo=windows11&logoColor=white" alt="Windows 10 and 11">
</p>

![Scriber live transcription workspace](docs/screenshots/live_mic.png)

## Latest highlights

- **Bot-free Meetings:** record microphone and Windows system audio on one
  timeline, reduce echo, noise, and reverberation with LocalVQE v1.3, and create
  transcripts, summaries,
  decisions, action items, cited answers, and reusable exports.
- **Smarter speaker workflows:** use provider-native speaker turns or optional
  offline Sherpa-ONNX diarization, then confirm names with Meeting-local labels,
  an opt-in Voice Library, and optional Outlook Calendar context.
- **Faster everyday dictation:** separate global shortcuts for faithful text and
  prompt-driven post-processing, backed by native WASAPI capture, mic
  pre-warming, a responsive recording overlay, and optional local transcript
  polishing with a downloadable GGUF model.
- **More provider choice:** multilingual Modulate.AI batch and realtime
  transcription, Soniox US/EU routing, cloud streaming and batch providers, and
  downloadable local ONNX models share the same workflow.
- **Richer results:** German and English interface localization, synchronized
  summary navigation, transcript search, and polished PDF/DOCX export across
  Live Mic, Meetings, YouTube, and File.
- **Podcast subscriptions:** search the public Apple podcast directory or add an
  RSS feed, then automatically download, transcribe, and summarize new episodes
  with your configured models while Scriber is running.

## One desktop. Every spoken workflow.

Scriber is not another upload page wrapped around one speech API. It is a Windows-first transcription workspace for the moments before, during, and after speech becomes text.

|  | Typical transcription tools | Scriber |
| --- | --- | --- |
| **Live dictation** | Text stays inside the recorder | A global hotkey records, transcribes, and pastes into the app you are already using |
| **Input sources** | Meetings, files, or YouTube as separate products | Meetings, live microphone, YouTube, and local media share one workspace |
| **Model choice** | One vendor decides quality, latency, and price | Switch between streaming, async, batch, and local ONNX providers |
| **YouTube** | Always download and transcribe audio | Prefer captions first, then fall back to audio automatically |
| **After transcription** | Copy raw text and leave | Search, summarize, post-process, export, copy, and reopen later |
| **Desktop integration** | Browser tab and manual uploads | Native tray, hotkeys, autostart, overlay, updater, and supervised backend |
| **Troubleshooting** | Generic error message | Filtered runtime logs, redacted diagnostics, and support bundles |

## Built around the way you capture information

### 🎙️ Dictate into any Windows app

Use the normal hotkey for fast, faithful speech-to-text. Use the separate post-processing hotkey when the result should be cleaned, structured, and ready to send.

- Ready-to-use defaults on a fresh install: **Ctrl+Shift+D** for Live Mic and
  **Ctrl+Shift+F** for post-processing; existing Settings or `.env` choices are
  preserved
- Rust and WASAPI microphone capture
- Optional microphone pre-warming for lower startup latency
- Optional automatic stop after 1–10 seconds of silence, configurable under
  Settings → Recording control (off by default; five seconds when enabled)
- Start another dictation while earlier text is transcribing or being polished.
  Each recording stays in history and text is inserted in recording order.
- Choose Bars, Blue Wave, Energy wave or Blue flame under Settings → Recording.
  Preview all four recording indicators with a sample signal, without opening
  the microphone or starting a transcription.
- Raw dictation or cloud/local prompt-driven post-processing
- Cloud post-processing keeps provider fallback inside a short bounded deadline
  and then inserts the raw transcript instead of delaying through a long serial
  retry chain; repeatedly rejected credentials are skipped on subsequent
  dictations until their key/model changes or Scriber restarts. Settings lets
  you choose the OpenRouter fallback model. Whenever that fallback actually
  completes a dictation, Scriber shows a native Windows toast even while the
  main window is hidden; browser and shell-failure paths retain an in-app toast
- Keep the destination field selected when you stop dictating. If you switch
  windows before delivery, the text stays in Live Mic for copying. By default
  Chrome and Electron receive individual characters without using the clipboard.
- For one paste per ready block in Chrome, WhatsApp and other apps, set
  `SCRIBER_FAST_CLIPBOARD_PASTE=1` in your Windows user environment and restart
  Scriber. Supported Office editors still receive the block directly. This
  option allows clipboard helpers without an identifiable window to read
  dictated text briefly after Ctrl+V. A clipboard manager may see it.
  Scriber restores saved text and images after allowing 300 ms for further
  reads in browsers. If you copy something else, your newer copy wins.
- Searchable recent recordings with useful transcript excerpts

### ▶️ YouTube captions when possible. Audio when needed.

Paste a video URL, search YouTube inside Scriber, or hand the current video over
from Chrome without copying the URL. Creator captions and automatic captions are
tried first, which can make a transcript available faster and avoid unnecessary
provider cost. If captions are unavailable, Scriber prepares the audio and
continues automatically.

![Scriber YouTube transcription](docs/screenshots/youtube.png)

- Caption-first behavior is configurable under **Settings > Summarization**
- Current yt-dlp extraction with EJS and a bundled offline QuickJS-ng wrapper
- Bundled ffmpeg and ffprobe media preparation
- Durable progress, retry, cancel, and recovery state
- Transcript and summary saved beside every other source

Open **Subscriptions** to preview a public channel by `@handle`,
channel link or ID. You can also select the channel name on a video result.
Scriber needs a YouTube Data API key for this lookup. Subscriptions are local
to Scriber. They do not change your YouTube account. You choose when to
refresh, mark uploads as seen or transcribe a video. A matching completed or
running transcription is offered before starting another job.

#### When YouTube requires sign-in

Choose **Sign in to YouTube** in Scriber's recovery message or Settings. Scriber
opens a private Chrome or Edge window. Complete sign-in there; Scriber takes
over the YouTube connection and retries the failed video automatically. No
browser add-on or cookie export is required. You can cancel at any time.
The temporary window closes after sign-in, cancellation, or a five-minute wait.
Only YouTube cookies are used, in memory for up to two hours or until Scriber
closes. Existing browser profiles and saved passwords are not accessed.

#### Start directly from a YouTube page in Chrome

Install [Scriber für YouTube from the Chrome Web Store](https://chromewebstore.google.com/detail/scriber-f%C3%BCr-youtube/ilbdnbhdihacgkaedacmndeabbiondob).
Chrome asks you to confirm installation; Scriber links directly to the listing.
The extension is optional and does not need a Scriber API key. Optional
YouTube sign-in uses a one-use connection to the local app.

1. Install a Scriber build that contains the `scriber://` browser handoff.
2. Install the extension from the Store link above. Developers can also load
   `browser-extension/chrome` unpacked through `chrome://extensions`.
3. Open a YouTube video and choose **Mit Scriber transkribieren** beside the
   video actions. The extension toolbar popup provides the same handoff.
4. Confirm Chrome's **Open Scriber** prompt on first use. Scriber opens the
   queued transcript immediately and keeps showing progress through completion.

With extension **0.2.1 or later**, open its toolbar popup and start the
video there. Allow its optional YouTube/local-Scriber permissions once. The
extension then passes your YouTube session automatically before transcription,
including later starts from the in-page button. No cookie export is needed.
Cookies stay on this computer and in memory, for up to two hours or until
Scriber closes. Clear them in Settings at any time. Declining the optional
permission keeps the existing public-video handoff available, including the
in-page button. Anonymous visitor cookies never replace an existing sign-in.
Rapid video handoffs are queued while session acceptance and job creation finish.

The Store listing was verified at 0.1.0 on 2026-10-04. The new automatic session
handoff requires the corrected 0.2.1 extension update to be published as well.
Until that version is available, use the private sign-in window in Scriber.
Unpacked builds can send video links; session transfer accepts only the official
Store extension ID.

The link carries only the public YouTube video ID plus the visible title and
channel. Scriber validates that exact contract in the desktop shell; the
session token never leaves the app.

Privacy details are documented in the
[Chrome extension privacy policy](docs/CHROME_EXTENSION_PRIVACY.md).

### 🎧 Follow podcasts and keep their ideas searchable

Search podcasts without another account or API key, or paste a public RSS feed.
New subscriptions start in manual mode. For automatic processing, preview
rules against the latest episodes before enabling them. You can include
keywords, exclude trailers or other titles, and limit episode length. Scriber
checks feeds every 30 minutes while running. Up to three episodes can run at
once, using your configured providers and their normal usage charges.

New episodes are marked **New** until you have seen them, and ready episodes stay
**Unread** until you open the transcript or play the audio. The Podcasts tab
counts both, an **Unread** filter lists what is left to read, and you can mark an
episode or a whole podcast as read. A notification announces newly found episodes
and every episode that becomes ready to read, with a direct link to it.

Search saved podcast and episode titles offline across subscriptions. Narrow
the results with **With transcript** or **Unread**. Scriber remembers your position
locally for longer episodes. After a restart, playback waits for your click.

Pause automatic processing for an individual subscription, stream audio from the
publisher, open transcripts and summaries, or retry a failed step. Listening
requires an internet connection and does not queue a download or transcription.
Processing downloads are deleted after both transcription and summary succeed;
the saved text remains. Older completed downloads are also cleaned up after
verifying their saved results. Downloads are limited to 256 MiB per episode and a 2 GiB local cache. Removing
a subscription also removes its downloaded audio and keeps completed transcripts.
An interrupted job retains its transcript identity; a failed transcription needs
an explicit retry before Scriber creates another provider attempt.

### 📁 Bring recordings in without upload gymnastics

Drop in audio, video, or several files at once. Scriber extracts audio, compresses large inputs when useful, tracks the queue, and keeps completed work organized.

If the same source bytes were previously identified, Scriber offers the
existing transcript or the running job first, even after a rename. You can
still start a separate transcription. Older files without a source fingerprint
cannot be matched reliably.

![Scriber file transcription and processing queue](docs/screenshots/file_upload.png)

- MP3, M4A, WAV, MP4, MOV, and other common media formats
- Multi-file batch import
- Automatic audio extraction from video
- Provider-aware preparation for large inputs
- Progress, cancellation, retry, and durable job state
- PDF and DOCX export from completed transcripts, plus a summary-only PDF

### 👥 Capture meetings without a joining bot

The Meetings workspace records microphone and Windows system audio locally while
the call is in progress. LocalVQE v1.3 uses the system-audio reference to reduce
speaker echo, background noise, and reverberation in the microphone track. The
model runs locally on the CPU and is included in the app. Scriber keeps the
separate audio tracks during capture and processing for crash recovery. After
successful processing it keeps one synchronized Opus recording for playback,
audio export and later retranscription. It also creates a timestamped transcript,
summary, decisions, action items, cited chat answers, and reusable exports.

![Scriber bot-free meeting workspace](docs/screenshots/meetings.png)

- Independent raw mic, AEC-clean mic, and system tracks on one timeline
- Crash-safe chunks, pause/resume gaps, startup recovery, and configurable audio retention
- Provider-native timestamps and speaker turns where supported
- Optional offline Sherpa-ONNX speaker separation for STT models without native
  diarization; the signed app supplies an isolated static worker while only the
  models are downloaded, shared by File, YouTube, Meetings, and Meeting imports
- Import an existing audio or video recording directly into the Meeting workspace
- **Ctrl+Shift+M** opens, restores, and focuses the Meeting workspace on a fresh
  install; an existing custom shortcut remains unchanged
- Optional local speaker library with explicit biometric opt-in and deletion
- Optional Outlook Calendar connection with a refreshable list of today's
  events from one calendar selected in Settings (the personal default calendar
  is selected automatically),
  organizer and attendee details, and an explicit event/no-event choice;
  the selected details are frozen with the Meeting and no bot joins the call.
  Scriber shows when the calendar was last refreshed, warns if a selected event
  was moved or removed, and offers a clear reconnect path when Microsoft access
  expires.
- Voice Library and local-account matches are suggested first after the Meeting;
  optional AI suggestions for unresolved speakers always require confirmation
- Name unresolved speakers directly in the Meeting, including people, teams,
  rooms, or shared microphones. These meeting-local labels do not create Outlook
  identities, rename Voice Library profiles, or add email recipients
- Permanently merge duplicate speaker identities when one person was detected as
  two speakers; Scriber preserves explicitly assigned Meeting labels and asks for
  confirmation before changing the local Voice Library
- Email drafts reuse the selected event's suitable participant addresses and
  show recipients for review before sending
- Markdown, JSON, PDF, DOCX and a downloadable Opus recording

## ✨ The transcript is the beginning, not the result

Every source lands in the same local transcript library. From there, Scriber helps turn raw speech into something you can actually use.

![Scriber transcript summary and table of contents](docs/screenshots/transcript_detail.png)

- Search across live recordings, Meetings, YouTube videos, and imported files
- Automatic or manual summaries
- Follow structured File and YouTube summaries with a scroll-synchronized table of contents whose label follows the summary language
- Separate models and prompts for summaries and live post-processing
- Copy transcript or summary independently
- Export polished results to PDF or DOCX
- Preserve speaker labels for supported diarized batch providers
- Reopen processing, failed, stopped, summary-failed, and completed jobs with clear state

## Choose the model. Keep the workflow.

Latency, accuracy, price, privacy, and language support vary by task. Scriber keeps the workflow stable while you choose the provider.

![Scriber speech-to-text provider selection](docs/screenshots/settings_providers.png)

### Cloud streaming

Use a realtime provider when words should appear while you speak.

### Cloud async and batch

Use completed-audio processing for long recordings, file imports, and providers optimized for accuracy or cost.

### Microsoft MAI through Azure or one OpenRouter key

Microsoft MAI-Transcribe-2.5 is the default for both Azure direct and
OpenRouter. With OpenRouter, the same API key covers MAI
transcription and Scriber's existing OpenRouter summaries and post-processing.
Scriber enables enhanced mode and requests clean text on both routes.
Azure direct uses your Speech resource's own key and region. Microsoft lists
65 supported languages, including German, and supports vocabulary hints for
specialized terms. [Azure Speech setup and supported regions](https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-transcribe?pivots=programming-language-rest)

File and YouTube imports that need conversion use compact mono 64-kbit/s MP3
for OpenRouter. Files that fit the provider's request limits stay intact.
OpenRouter's 25 MB JSON request limit leaves room for up to 18,746,928 bytes of
MP3 audio per request after base64 encoding. The direct Microsoft REST endpoint
requires less than 250 MB and less than two hours per request. Larger recordings
use verified parts with short overlapping context, preferably cut at pauses.
MAI-Transcribe-2.5 word timestamps help join matching speech on the original
timeline. Uncertain boundaries remain visible for review; Scriber does not
rewrite them with a language model. Resuming a saved job preserves the model
and response format originally selected for the job.
Successful File-job parts are saved before the next request. Eligible failed or
stopped jobs can resume from their saved parts; a request whose remote outcome
is unknown is blocked from automatic replay. See the
[provider limits and recovery contract](docs/ARCHITECTURE.md#provider-boundary)
for the exact boundaries and remaining limitations.
Microsoft lists **$0.10 per audio hour through the end of 2026**.
[Microsoft model and pricing](https://microsoft.ai/models/mai-transcribe-2-5/)

Scriber recommends Azure direct for Meeting final transcription.
MAI-Transcribe-2.5 supplies native speaker separation, word timestamps, and clean
text. Optional live Meeting captions still use Soniox. A recorded Meeting has
two audio tracks, so final transcription is estimated at **$0.20 per meeting
hour**, plus live-caption costs when enabled; a single imported audio track is
**$0.10 per audio hour**.
OpenRouter currently charges **5.5% (minimum $0.80) on standard credit
purchases** or **5% on cryptocurrency purchases**; this is an account-funding
fee, not a markup on the model's inference price.
[See the OpenRouter model page.](https://openrouter.ai/microsoft/mai-transcribe-2.5)
[See the OpenRouter fee details.](https://openrouter.ai/docs/faq)

### Meta Muse Voice Transcribe

Choose **Meta Muse Voice Transcribe Realtime** for live microphone transcription,
or **Meta Muse Voice Transcribe Async** to transcribe after stopping. Both use
`muse-voice-transcribe-1.0`, released by Meta on September 1, 2026, and the
existing **Meta Model API** credential in Settings (`MODEL_API_KEY`). Model API
access must be enabled for your Meta project; a Muse Spark entitlement alone
does not prove Voice access.

Realtime displays replaceable partials and injects only completed speech turns.
It does not run local VAD or speaker detection. Async buffers one recording and
submits one HTTP upload; Meta documents no separate async model or job-polling
endpoint. File, YouTube and Meeting final transcription use that same upload
route, with native speaker labels when requested.

Limits: 60 minutes per realtime session; 10 minutes per upload. Uploads must fit
32 MB including multipart overhead. Scriber prepares mono PCM16 WAV at 16 kHz
when necessary and also accepts verified 24 kHz mono PCM16 WAV unchanged.
There are 25 documented languages including German; use automatic language
detection or a supported language hint. Custom vocabulary becomes Meta's
`keywords`. Turn timestamps are approximate processed-audio boundaries, not
word timestamps. The published rate is $0.18 per audio hour for both endpoints.

Optional environment configuration (the UI stores credentials through the
existing secret configuration path):

```dotenv
MODEL_API_KEY=your-meta-model-api-key
SCRIBER_DEFAULT_STT=meta_stt
# Use meta_stt_async above for transcription after stop.
SCRIBER_META_STT_MODEL=muse-voice-transcribe-1.0
```

Unknown model IDs fail closed until their audio contract is verified. Cancellation
never submits buffered audio. Failed uploads and interrupted streams are not
automatically replayed. No local model download or new ML dependency is needed.

[Meta announcement](https://research.meta.ai/blog/introducing-muse-voice-transcribe),
[Voice guide and limits](https://dev.meta.ai/docs/speech-to-text),
[HTTP API](https://dev.meta.ai/docs/api-reference/voice/transcribe),
[WebSocket protocol](https://dev.meta.ai/docs/api-reference/voice/realtime).

### Modulate.AI multilingual transcription

Modulate.AI is available for multilingual batch and realtime transcription.
Scriber keeps only final transcript text: partial results and optional emotion,
accent, deepfake, and PII/PHI signals are disabled. The provider's published base
prices are **$0.03 per audio hour** for batch and **$0.06 per audio hour** for
streaming, without optional add-ons. Settings uses **4.43% word error rate** as
the comparison benchmark and sorts models by their displayed error rate.
[See Modulate's official API pricing.](https://www.modulate.ai/api-pricing)
[Transcription quick start.](https://docs.modulate.ai/quickstart)

### Soniox US and EU regions

Soniox defaults to its US region. Open the Soniox API-key popup in Settings to
switch both realtime and uploaded-audio transcription to the EU region. EU
access must first be enabled for your Soniox organization: contact
[support@soniox.com](mailto:support@soniox.com), create an EU project, and use
that project's region-specific API key. The region selection and key must match;
a US project key does not provide EU data residency.
[Read the official Soniox data-residency guide.](https://soniox.com/docs/data-residency)

### Local ONNX

In **Settings → Speech recognition**, select a local model and download it
once. Choose **Use Local ONNX** to switch from a cloud provider. The model
selection and the active provider are separate. Parakeet TDT v3 remains the
default local model. No speech recognition API key is needed.

[**Cohere Transcribe 2**](https://huggingface.co/ryusei-46/cohere-transcribe-2-ONNX)
is an optional community ONNX export of the full model. The Q4 download is
about 1.42 GB. Scriber verifies the files and runs recognition on the CPU.
Automatic language detection and explicit selection cover Arabic, Chinese,
Dutch, English, French, German, Greek, Italian, Japanese, Korean, Polish,
Portuguese, Spanish and Vietnamese. This integration returns text without
word timestamps. The first use loads the model while you dictate.

Local recognition never sends audio to a configured cloud fallback. Online
video and podcast retrieval, live meeting captions and optional cloud text
cleanup or summaries are separate features. Check those choices before
working offline.

### Local transcript polishing (GGUF)

Local polishing is QAD-only: the sole model is **LFM2.5 350M · QAD Q4_0**.
Scriber downloads its public, immutable GGUF without an account, verifies every
file, and runs it with the bundled llama.cpp runtime. Vulkan acceleration is
preferred and CPU is the fallback. The selected artifact reproduced 600/600
frozen runtime-regression cases exactly; unfamiliar input still remains behind
the fail-closed content-preservation checks. Distribution retains the exact
attribution `Praxist by Sapient Intelligence`. The former local Gemma models
have been removed; no alternative local model or quantization is offered.

Current provider coverage includes Soniox, Modulate.AI, AssemblyAI, Microsoft
MAI through direct Azure or OpenRouter, OpenAI, Celeris, Deepgram, Mistral,
Gladia, Groq, Speechmatics, Smallest AI, ElevenLabs, Gemini 3.5 Transcribe
(async and live), Google Cloud, and ONNX.

## 🔑 Credentials and AI behavior stay understandable

Provider credentials, transcription models, summary models, prompts, language behavior, and update controls live in one Settings workspace. Unavailable cloud models remain visibly gated until the matching credential exists. Local ONNX transcription and the public local-polishing model download do not require provider credentials.

![Scriber API keys and summarization settings](docs/screenshots/settings.png)

- Credential status and direct provider links
- Separate STT, summarization, primary post-processing, and post-processing
  fallback model choices
- Canonical custom OpenRouter `author/model` choices for summaries and primary
  post-processing; Scriber applies the Nitro route at request time
- Practical price and error estimates where benchmark data is available
- Custom vocabulary for names, brands, and domain language
- Automatic summarization and caption-first controls
- Gemini, Meta Muse Spark, OpenRouter, OpenAI, Cerebras, and Celeris summary paths. Scriber does not send an
  application-defined maximum output-token value for File, YouTube, or Meeting summaries; the selected model
  decides the required response length, while incomplete provider responses are rejected instead of saved.
- Under Settings → Meetings, choose the saved OpenRouter podcast model or enter a
  separate OpenRouter model code. Changing this setting leaves transcription
  and podcast summaries unchanged.
- Light, dark, and system theme support
- Complete German and English interface with a persistent language switch in
  the app shell and Settings; transcription-language choices remain separate
  from the interface language

## 🛡️ Local-first where it matters

Scriber runs its desktop shell, frontend, backend, transcript database, settings, and history on your machine.

| Data | What happens |
| --- | --- |
| **Transcript history** | Stored locally in Scriber's user data directory |
| **Microphone and media** | Sent only when the selected transcription provider is cloud-based |
| **Summaries and post-processing** | Text is sent only to the model provider you choose for that action |
| **Local transcript polishing** | Public QAD-Q4_0 GGUF is downloaded on request, verified locally, and run only on this device |
| **Local ONNX transcription** | Runs without an STT API key |
| **Credentials** | Stored for the configured provider and redacted from support diagnostics |
| **Support bundles** | Known API keys, bearer tokens, and session secrets are redacted |

Scriber does not require a Scriber account. Cloud providers still apply their own pricing, retention, and privacy terms.

## 🧰 A debugging console you can actually use

Transcription crosses microphones, media tools, model APIs, networking, and desktop integration. Scriber makes those boundaries visible without exposing raw transcript content in diagnostics.

![Scriber debugging console](docs/screenshots/debug_console.png)

- Workflow, severity, source, date, component, message, and metadata filters
- Latest microphone-ready, text-insertion, and clipboard-restoration timings,
  shown separately so unrelated operation durations are never averaged together
- A virtualized log list and cached unchanged log snapshots for responsive browsing
- Clear selected view or persisted runtime logs
- Copy visible diagnostics
- Generate a redacted support bundle; the Windows app asks where to save it and
  then offers Open file, Open folder, and Copy file actions
- Inspect post-processing health without logging transcript text
- Track live runtime state and provider failures
- Turn diagnostic logging off in Settings → Transcription → App behavior. The
  preference also stops native shell logs, backend output capture, and persisted
  timing diagnostics; turning it back on appends to the existing logs

## Windows-native by design

The installed app is more than a packaged website:

- **Tauri 2 shell** for tray actions, autostart, global shortcuts, single-instance behavior, updates, and backend supervision
- **Rust audio sidecar** for crash-isolated WASAPI microphone capture and pre-warming
- **React workspace** for fast navigation across Live Mic, Meetings, YouTube, File, Podcasts, Settings, Console, and transcript details
- **Python backend sidecar** for provider routing, job state, summaries, local storage, and support tooling
- **Bundled media stack** with ffmpeg, ffprobe, yt-dlp extraction support, and a bounded QuickJS-ng runtime
- **Signed updater artifacts** with published checksums and release diagnostics
- **Quiet updates** from Settings → App & updates or directly from the Windows
  tray. Choose **Install and restart** for an available version, even when the
  main window is closed. Scriber checks for active work before and after the
  download. If recording resumes, wait until it finishes and choose Install
  again. Only one installation can run at a time.

## Download and start

<p>
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest">
    <img src="https://img.shields.io/badge/Download_for_Windows-126B52?style=for-the-badge&logo=windows11&logoColor=white" alt="Download Scriber for Windows">
  </a>
</p>

1. Download the latest Windows installer.
2. Open **Settings** and choose a transcription provider.
3. Add the matching API key, or download a supported local ONNX transcription model.
4. Start with a short Live Mic recording, then try YouTube or a media file.

The standard installer includes the desktop shell, frontend, backend sidecar, Rust audio sidecar, and media tools needed for normal use.

> **Windows is the primary supported platform.** Linux and macOS paths are intended mainly for development and fallback use today.

## Frequently asked questions

<details>
<summary><strong>Can I use Scriber without an API key?</strong></summary>

Yes. Choose a supported local ONNX transcription model and optionally install
the public QAD-only local polishing model. Both work without an API key. Cloud
transcription, summarization, and post-processing still require the credentials
of the provider you select.
</details>

<details>
<summary><strong>Does YouTube transcription always download the video?</strong></summary>

No. Caption-first mode checks useful creator and automatic caption tracks first. Audio is prepared only when captions are disabled or unavailable.
</details>

<details>
<summary><strong>Can I use different models for transcription and summaries?</strong></summary>

Yes. Speech-to-text, summarization, and live post-processing have separate model and prompt choices.
</details>

<details>
<summary><strong>Where are my transcripts stored?</strong></summary>

Transcript history and runtime data stay in Scriber's local user data directory. Selected cloud features send only the audio or text required by that provider action.
</details>

<details>
<summary><strong>What should I try first?</strong></summary>

For a simple cloud setup, configure a Gemini API key for Gemini 3.5 Transcribe
(async or live) and summaries. For local transcription, download an ONNX model
from Settings.
</details>

## For developers

<details>
<summary><strong>Architecture, setup, build, and test commands</strong></summary>

### Requirements

- Windows 10 or newer for the primary desktop runtime
- Python 3.15.3
- Node.js 26.12.1 and npm
- Stable Rust toolchain
- Git

### Start the desktop app in development

```powershell
git clone https://github.com/MyButtermilk/Scriber.git
cd Scriber\Frontend
npm install
npm run tauri:dev
```

Run the backend and frontend separately when you are working on one layer:

```powershell
cd Scriber
py -3.15 -m venv venv
venv\Scripts\python.exe -m pip install -c requirements-test-constraints.txt -r requirements.txt -r requirements-test.txt
scripts\project-python.cmd -m src.web_api
```

```powershell
cd Scriber\Frontend
npm install
npm run dev:client
```

### Build a Windows installer

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build_windows.ps1 `
  -FastLocalInstaller `
  -RunInstallerFrontendSmoke `
  -RunInstallerMediaPreparationSmoke
```

The NSIS installer is written to:

```text
Frontend\src-tauri\target\release\bundle\nsis\
```

Windows builds use the official 64-bit CPython 3.15.3 interpreter with its
default tail-call interpreter and JIT disabled. Recreate a 3.14 project venv
before installing dependencies. The Windows wheels, exact versions and
verification steps are in the [test handbook](docs/TESTING_AND_RELEASE.md#python-315-runtime-selection).

### Test

Ruff is intentionally separate from the Windows test dependency closure.
Install the CI-pinned version once in Scriber's project environment:

```powershell
scripts\project-python.cmd -m pip install ruff==0.15.22
```

```powershell
scripts\project-python.cmd -m pytest -n 4 --dist loadfile -ra
scripts\project-python.cmd -m ruff check src tests scripts
scripts\project-python.cmd -m ruff format --check src tests scripts
scripts\project-python.cmd -m mypy src\api src\core src\runtime src\data
```

```powershell
cd Frontend
npm run check
npm test
npm run build
```

```powershell
cd Frontend\src-tauri
cargo test
```

Run the real-browser frontend smoke against its privacy-safe synthetic backend:

```powershell
scripts\project-python.cmd scripts\smoke_frontend_browser.py --output tmp\frontend-browser-smoke.json
```

For the File-ingest vertical slice, run Chrome and the real React/Vite frontend
against the production `src.web_api.create_app` composition and durable
`JobStore`:

```powershell
scripts\project-python.cmd scripts\smoke_real_file_upload_browser.py --output tmp\real-file-browser-smoke.json
```

This smoke stops at the durable queued boundary. It does not claim an installed
Tauri build or an external-provider transcription.

### Active documentation

- [`AGENTS.md`](AGENTS.md): repository editing guide and non-negotiable contracts
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): runtime architecture and ownership boundaries
- [`docs/PERFORMANCE_AND_PACKAGING.md`](docs/PERFORMANCE_AND_PACKAGING.md): performance and installer decisions
- [`docs/TESTING_AND_RELEASE.md`](docs/TESTING_AND_RELEASE.md): smoke gates, signing, updater, and release flow
- [`docs/ROADMAP_AND_KNOWN_ISSUES.md`](docs/ROADMAP_AND_KNOWN_ISSUES.md): prioritized next work and open issues

</details>

---

<p align="center">
  <strong>Speech becomes valuable when it can move.</strong><br>
  Capture it once. Search it, shape it, and use it anywhere.
</p>
