<p align="center">
  <img src="Frontend/client/public/favicon-dark.svg" width="104" alt="Scriber feather app icon">
</p>

<h1 align="center">Scriber</h1>

<p align="center">
  <strong>Speak. Scriber writes.</strong><br>
  Dictate into any Windows app. Turn meetings, videos, podcasts and recordings into text you can search, summarize and share.
</p>

<p align="center">
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest">
    <img src="https://img.shields.io/badge/Download_free_for_Windows-126B52?style=for-the-badge&logo=windows11&logoColor=white" alt="Download Scriber free for Windows">
  </a>
</p>

<p align="center">
  Free and open source · No Scriber account · Works with local or cloud models
</p>

<p align="center">
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest"><img src="https://img.shields.io/github/v/release/MyButtermilk/Scriber?style=flat-square&label=latest" alt="Latest Scriber release"></a>
  <img src="https://img.shields.io/badge/Windows-10%2F11-2775C9?style=flat-square&logo=windows11&logoColor=white" alt="Windows 10 and 11">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-126B52?style=flat-square" alt="MIT license"></a>
  <a href="https://github.com/MyButtermilk/Scriber/actions/workflows/release-windows.yml"><img src="https://github.com/MyButtermilk/Scriber/actions/workflows/release-windows.yml/badge.svg" alt="Windows release build"></a>
</p>

![Scriber on Windows: one click starts a dictation, recent recordings are listed below](docs/screenshots/live_mic.png)

## Why you'll like Scriber

- **Write at the speed of speech.** Press a shortcut, talk, and the text appears in the app you are already using.
- **Stay present in meetings.** Scriber records on your PC, with no bot in the call, and hands you the decisions and action items afterwards.
- **Get the point of a long video or podcast.** Read the summary first, then jump into the parts that matter.
- **Find anything you've heard.** Every transcript lands in one searchable library on your computer.
- **Choose your own model.** Run speech recognition offline for free, or pick from leading cloud providers and pay them directly.

## Up and running in three steps

1. **[Download the latest installer](https://github.com/MyButtermilk/Scriber/releases/latest)** and open it.
2. Go to **Settings → Speech-to-text**. Download a local model, or add an API key from your favorite provider.
3. Click into any text field, press **Ctrl + Shift + D** and start talking. Press it again, and your words are there.

The installer brings all the tools Scriber needs. If Windows asks you to confirm an
unknown publisher, you can compare the file with the SHA-256 checksum published
with every release.

## One app for everything you hear and say

### 🎙️ Dictate anywhere in Windows

Emails, chats, documents, notes: put the cursor where the text should go and speak.
A second shortcut, **Ctrl + Shift + F**, also cleans up and structures what you said,
so a quick thought becomes a message that is ready to send.

- Start the next dictation while the last one is still being processed. Your texts arrive in the right order.
- Teach Scriber names, brands and technical terms with your own vocabulary.
- Every dictation stays in your history, ready to copy again.

### 👥 Meetings without a bot in the call

Scriber records your microphone and your PC's sound directly. It works with the
meeting app you already use, and nobody has to admit an extra participant.
When the call ends, you get a transcript with speakers, a short brief, decisions,
open questions and action items.

![A meeting in Scriber with brief, decisions and links to the matching moments](docs/screenshots/meetings.png)

- **Answers with sources.** Ask your meeting a question and jump to the moment it was said.
- **Clearer sound.** Echo and background noise are reduced right on your PC.
- **Made for long calls.** Audio is saved in small parts while you record, so Scriber can recover a meeting after a crash.
- **Outlook, if you want it.** Pick today's appointment and Scriber knows the topic and participants.

### ▶️ YouTube videos you can read

Paste a link or search right inside Scriber. If a video already has captions,
Scriber uses them first, which is faster and saves transcription costs. If not,
it transcribes the audio for you.

![YouTube videos with their transcripts in Scriber](docs/screenshots/youtube.png)

Prefer to start from the video page? The optional
[Chrome extension](https://chromewebstore.google.com/detail/scriber-f%C3%BCr-youtube/ilbdnbhdihacgkaedacmndeabbiondob)
sends the current video to Scriber.

### 🎧 Podcasts that wait for you as text

Follow your favorite shows and let Scriber transcribe and summarize new episodes
while it is running. Simple rules decide which episodes are worth it.

![Podcast subscriptions with transcripts that are ready to read](docs/screenshots/podcasts.png)

### 📁 Drop in any recording

Interviews, voice memos, lectures, videos: drag in one file or many. Scriber
handles MP3, M4A, WAV, FLAC, MP4, MOV and more, and prepares large files automatically.

![Audio and video files in Scriber's transcription list](docs/screenshots/file_upload.png)

## From transcript to result

Scriber turns raw speech into something you can use: a clear summary on top, the full
text below, and side-by-side reading when you want both. Copy it with one click or
export it as **PDF** or **Word**.

![A structured summary above the full transcript](docs/screenshots/transcript_detail.png)

## Your choice of model, your costs under control

Compare providers by estimated price and error rate in one list, and switch whenever you like.
Scriber adds no fee of its own.

![Speech recognition providers with price per hour and error rate](docs/screenshots/settings_providers.png)

| You want | Choose |
| --- | --- |
| **Free and offline** | A local model such as Parakeet TDT v3 or Cohere Transcribe 2 |
| **Words while you speak** | A streaming provider such as Soniox, ElevenLabs, OpenAI or Gemini |
| **Accuracy for recordings** | A batch provider such as Microsoft MAI, Mistral or AssemblyAI |
| **The lowest cloud price** | Options that start at around €0.03 per hour of audio |

Also supported: Meta, Speechmatics, Deepgram, Gladia, Groq, Smallest AI, Modulate.AI,
Celeris and Google Cloud. Summaries and text cleanup have their own model choices.
Prices are set by the providers and can change. See the
[provider guide](docs/USER_GUIDE.md#transcription-providers) for details.

## Your words stay yours

- **Your library is local.** Transcripts, meetings and settings are stored on your PC.
- **You decide what goes online.** Audio or text is sent only to the providers you choose for a task.
- **Fully local when it matters.** Recognize speech and polish dictations with models that run on your own computer.
- **Safe to share for support.** Known API keys and session secrets are removed from support bundles.

## Feels at home on Windows

Global shortcuts, tray icon, autostart and a slim recording overlay come built in. Choose
light or dark, English or German. Updates are cryptographically checked and install when you say so.

## Questions and answers

<details>
<summary><strong>Is Scriber really free?</strong></summary>

Yes. Scriber is open source under the MIT license. Local speech recognition costs
nothing to use. If you choose a cloud provider, you pay that provider directly.
</details>

<details>
<summary><strong>Do I need an API key?</strong></summary>

Not for local speech recognition and local dictation polishing. Cloud transcription
and summaries need a key from the provider you choose.
</details>

<details>
<summary><strong>Which setup should I start with?</strong></summary>

For offline use, download a local model in Settings. For a simple cloud setup, one
Gemini API key covers both transcription and summaries.
</details>

<details>
<summary><strong>Does it work with Teams, Zoom or Google Meet?</strong></summary>

Scriber records your microphone and the sound your PC plays, so it does not depend on
a particular meeting app. Please tell the other participants before you record.
</details>

<details>
<summary><strong>Where are my transcripts stored?</strong></summary>

In Scriber's data folder on your PC. Cloud features send only the audio or text
needed for the task you chose.
</details>

<details>
<summary><strong>Does Scriber run on Mac or Linux?</strong></summary>

Scriber is built for Windows 10 and 11. Linux and macOS are used mainly for development today.
</details>

More answers, limits and settings are in the **[user guide](docs/USER_GUIDE.md)**.

## Ready to stop typing?

<p>
  <a href="https://github.com/MyButtermilk/Scriber/releases/latest">
    <img src="https://img.shields.io/badge/Download_free_for_Windows-126B52?style=for-the-badge&logo=windows11&logoColor=white" alt="Download Scriber free for Windows">
  </a>
</p>

Like Scriber? A ⭐ helps others find it. Found a problem or have an idea?
[Open an issue](https://github.com/MyButtermilk/Scriber/issues).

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

- [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md): feature details, provider limits and settings
- [`AGENTS.md`](AGENTS.md): repository editing guide and non-negotiable contracts
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): runtime architecture and ownership boundaries
- [`docs/PERFORMANCE_AND_PACKAGING.md`](docs/PERFORMANCE_AND_PACKAGING.md): performance and installer decisions
- [`docs/TESTING_AND_RELEASE.md`](docs/TESTING_AND_RELEASE.md): smoke gates, signing, updater, and release flow
- [`docs/ROADMAP_AND_KNOWN_ISSUES.md`](docs/ROADMAP_AND_KNOWN_ISSUES.md): prioritized next work and open issues

</details>
