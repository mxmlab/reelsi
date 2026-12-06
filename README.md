# Reelsi

[![CI](https://github.com/mxmlab/reelsi/actions/workflows/ci.yml/badge.svg)](https://github.com/mxmlab/reelsi/actions/workflows/ci.yml)

Reelsi is a local editing assistant for talking-head video. AI cuts footage by content and builds ready-to-edit projects for Adobe Premiere Pro and After Effects — or renders the finished clip itself, without After Effects. Nothing is uploaded to remote servers, except what is needed by your chosen cloud AI provider: transcript text, and if cloud features are enabled, audio for transcription and images for insert description and generation; when cutting, the video's audio also goes to the provider if the cut model hears sound (the default «sound» decision path; choose «Text» in ⚙ → Cut to send only text); with local models, nothing leaves your machine.

> **Project status: final release.** Reelsi 1.0.0 is the author's last release. The project is provided as is:
> it is no longer developed, tested or supported, and issues and pull requests are not monitored.
> Forks are welcome under the AGPL-3.0 license.

> Russian version: [README.ru.md](README.ru.md).

![Reelsi in action](docs/img/demo.webp)

## What it does

### Cut

- **Multicam audio sync**: aligns several camera tracks automatically by audio correlation. Built for up to four cameras, verified on two.
- **Semantic AI cutting**: cuts speech by transcript content through a local model (LM Studio, Ollama) or a cloud provider. Cutting is a set of stages you choose: pauses, semantic cut, code cleanup of repeats and slips, snap to silence, breaths, draft mp4. On the decision path «sound» the model also listens to the video, and by measurement it cuts twice as accurately; the recommended model is Gemini 3.8 Flash.
- **Word-level transcription**: pluggable speech recognition engines (Whisper, whisper.cpp, GigaAM v3/v4) that give every word its own timing.
- **Second text pass (optional)**: the setting **Cutting engine (text)** (⚙ → Cut, off by default) lets Whisper correct the spelling of the words GigaAM recognised; the timings stay GigaAM's. With it on, the subtitles go into the XML already when the clip is cut.
- **Decision path «sound»**: instead of the text, a model with audio input listens to the whole video and reads the transcript; it makes half as many errors but costs several times more (about 3.7 times the text path per call). The choice is **Decision path** (⚙ → Cut), and the sound-path model is set separately from the text one. Measured on 10 clips with the owner's edits: Gemini 3.8 Flash at reasoning level low made 106 and 116 errors against about 225 on the text path, at about $0.006 per clip. This path is the default: if the setting was never changed, cutting goes by sound when the sound-path model takes audio input (by the model catalog), and otherwise by the text, with the reason in the job log. An explicit **Sound** with a model that cannot hear gives a clear error; an explicit **Text** always cuts by the text. With a cloud model that hears, the video's sound goes to that model's provider; choose **Text** to send only text.
- **Listening when deciding (on by default)**: the cut model sees each phrase with sound tags (emotional, loud or quiet, lively or monotone, fast or slow), so it can pick the take that sounds better. The switch is **Listen to the sound when deciding** (⚙ → Cut); without the emotion model the loudness, pitch and tempo tags are still used.
- **Breath removal**: finds breaths before phrases and cuts them out; the disputed ones are shown as an orange strip in the editor and go with one click. Coughs and throat clearing are found in short 0.2 s windows: in a pause or at the start of a phrase they are cut out, inside a word they are only marked.
- **Cut editor**: corrects the result by hand — the cursor, the block edges, the removed pieces brought back with a double click, the cut-out audio for listening, and saving back to the XML. With the second text pass on, a piece brought back gets its subtitles again from the source words.
- **Batch queue**: many clips in one queue, cameras paired by name or by sound, and clips that already have a cut skipped.
- **Draft mp4**: a quick draft of every cut, to preview the result before markup.
- **Podcast → reels (step 1)**: a long podcast becomes vertical 1080×1920 reels. Take a local file or a YouTube link (best quality, with a choice of audio track), transcribe it, let the AI pick N self-contained pieces, adjust them in a 16:9 editor, then **Convert to reels**: the speaker stays centred, and each reel joins the step 1 queue as a one-camera clip, which you cut with AI yourself. YouTube downloads need `yt-dlp` and `node` (see Requirements). The block is an ordinary card under Google Drive; it can be hidden in ⚙ → Cut → Cut page.

### Preview and editing

- **In-browser scene preview**: the whole assembled scene — cuts, subtitles, inserts, intro — before export, with drag-and-drop edits of insert position, intro position and timing.
- **Camera layout**: chooses which camera is on screen for every piece, saves the layout and resets it to auto; a player lets you listen to another camera to check the sync.
- **Batch markup**: subtitles run one clip after another on the GPU, and the cloud steps (highlights, inserts) start for a clip as soon as its own subtitles are ready, so a whole set is marked up in one pass.
- **Insert editor**: timing, position and scale of every insert; a card keeps its identity even when several inserts share one file, and every edit can be undone and redone.
- **Clip work kept on disk**: speaker, camera setup, inserts, style and intro of a clip come back after a reload or a rescan, and a deleted clip or podcast goes to a recycle bin from which it is restored. The bin is emptied for good only in ⚙ → Cut.
- **Roto and head tracking in the preview**: one button computes the speaker's cut-out figure and the head track on the GPU, with progress and Stop, and shows both in the preview.

### Sound

- **Voice processing per speaker**: an AI denoiser and a chain of VST3 plug-ins ("denoiser first, then plug-ins"), with live monitoring through the plug-in window and volume sliders; the processed voice is baked into one track shared by the preview and the project, and the cut is made by this cleaned voice.
- **Automatic sound (auto)**: a clip's sound is checked first; bad recordings are restored with the Sidon model, noise in pauses is reduced and loudness is evened out. It is on by default for everyone (switch it off in the voice panel). The installer downloads about 2 GB of auto-sound models (Sidon from Hugging Face, Silero, Squim); at server start, whatever is still missing is fetched in the background.
- **Music**: kept in the style with a per-clip override; the chosen random track is shown by name, "Another track" re-picks it, and a link can be downloaded up front instead of during the build.

### Design

- **Word-level subtitles**: animated subtitle graphics with per-word highlights, smart line wrapping, a background plate and a text shadow (all set in the style), plus plain `.srt`.
- **Word highlights**: the AI picks the key words; yellow words rise, fade and blur in as they are spoken, stack one word at a time in a row, and a camera zoom lands only on the strongest ones.
- **Intro**: a hook and animated title cards built from the transcript, with accent rows, glow, shadow, per-camera position, scale and edge margins. The length of a title row is a style setting (20 characters by default), and a call word in quotes at the end of the video becomes the last accent.
- **Camera work**: zoom animation (smooth, jumps, drift), zoom-ins inside long takes and on highlighted words, framing by hand (fill, zoom point, frame offset, horizon) and head follow — with two cameras that each have their own zoom, framing, colour and intro.
- **Pauses around zoom-ins**: a pause after each cut and a pause between zoom-ins, set for each camera in the style ("Pause after cut" and "Pause between pushes").
- **Inserts**: photo and video assets matched from a local library by meaning or generated with an AI provider, or taken from the stock libraries Pexels, Unsplash, Pixabay and Openverse, all connected ones at once and shown in turn (Coverr behind a flag); a plate mode cuts the photo's background out, and censoring hides a region with a mosaic. A word from your personal `named_inserts.json` dictionary (repository root; the shared example is `data/named_inserts.example.json`) puts its library picture on that word.
- **Background cut-out model**: u2net (fast, the default, about 0.7 s per picture) or BiRefNet (cleaner edges; with onnxruntime-gpu it runs on the video card, about 0.3 s per picture, and without it about 8 s on a processor), chosen in ⚙ → Generation; BiRefNet downloads its ~1 GB model on first use.
- **Roto**: GPU background matting puts the speaker's cut-out figure above the intro and the inserts.
- **Speaker and project styling**: a style panel with every knob, presets, a style bound to a speaker, and the layer order of the assembled scene.
- **Text extras**: a glossary of terms for recognition, censor word lists with a whole-word option, a caption under the video, and a disclaimer whose scale and position are adjusted in the preview.

### Export and render

- **Multiformat export**: timeline export to Premiere Pro (XML), After Effects (`.jsx` scripts) and DaVinci Resolve (`.drp` projects).
- **Headless After Effects render**: a set is built and rendered without opening the AE interface; several After Effects copies build the clips in parallel and one more merges them into a single project, with progress, ETA and Stop.
- **Built-in render without After Effects**: a second engine draws the frames with the very same scene preview in a windowless Chrome and mixes the audio from the scene plan, so After Effects is not needed at all. This path repeats the preview approximately — glow, Lumetri and the censor mosaic are close, motion blur is not there.
- **Progress, queue and logs**: every long job shows the clip, the queue and the stage, with a Stop button.

### Extras

- **Interface language**: Russian and English, switched in the header.
- **Command line**: cutting, highlights and the After Effects script are also available from the console, without the web interface.
- **Footage from Google Drive**: paste a shared link (`rclone`) and a "Where to put what" window opens for it — subfolders, root files grouped by name prefix (C…, DSC_…) and single files, with the cameras preselected; each camera downloads straight into its folder, and a summary per destination follows at the end.

## How processing works

1. **Sources**: one to four camera files in folders next to the repository; multi-camera tracks are aligned with each other by sound.
2. **Recognition**: the speech is transcribed with word-level timings (Whisper, whisper.cpp or GigaAM). With the optional second text pass, Whisper also corrects the spelling; the source words are kept next to the XML (`<stem>.srcwords.json`), so the subtitles of a piece brought back in the editor can be rebuilt.
3. **Cutting**: the transcript goes to a language model that decides what to remove, locally or through the chosen provider; the code then restores pauses, repeats and breaths and assembles the timeline.
4. **Editing**: the cut and the camera layout are corrected by hand in the editor.
5. **Markup and design**: subtitles, highlights, inserts, the intro and the camera work are computed per clip; assets come from the local library or from the AI provider.
6. **Assembly and render**: the scene plan becomes a Premiere XML, an AE script, a Resolve project, or a finished clip from the built-in engine.

A podcast takes its own path: **file or YouTube → transcript → AI picks N pieces → 16:9 editor → Convert to reels (angles, heads, speaker centred) → 1080×1920 file → step 1 queue**.

Models — recognition, breaths, emotions, denoising — are computed by one local model service: it keeps the weights in memory instead of loading them per clip and counts several clips at once, up to a limit. Where it computes is a machine setting: the video card by default, the processor on a machine without a card or to keep the card free for a local LLM (LM Studio, Ollama). A render does not stop the service: it waits for its turn in the queue, and the service unloads idle models itself when the render needs the video memory.

## Requirements

Tested only on Windows 11 with an NVIDIA GPU and Adobe After Effects / Premiere Pro. Other platforms are untested; porting notes: [docs/PLATFORMS.md](docs/PLATFORMS.md).

- Python 3.10 and ffmpeg in PATH.
- PyTorch, installed separately and first, in the build for your hardware: a CPU build works too, but the GPU-bound steps then run tens of times slower (`install.ps1 -Cpu`).
- A Chromium-based browser (Chrome, Edge, Brave and the like). It is recommended for the preview: in Firefox the source audio of camera files with PCM tracks is not decoded at all, so the preview stays silent until it switches to the preview proxy. The built-in render needs a Chromium browser outright — it draws the frames in a windowless browser of its own.
- An NVIDIA GPU with CUDA support is what the project is verified on; models can also be computed on the processor (⚙ → "Cut" → "Where models are computed"). On a card more recognitions run in parallel and it is faster, on the processor no video memory is taken at all.
- A language model for the semantic steps — LM Studio or Ollama locally, or an API key for a cloud provider. The key is entered once per **connection** (⚙ "Connections"); a profile is a connection plus a model, so a new model of the same provider does not need the key copied. In each step's settings you pick a connection and a model from that provider's list; the profile for it is created automatically. Cutting without a language model works too: "Custom" with the "Meaning (AI)" stage switched off.
- Adobe After Effects is optional: it is needed for the headless AE render and for editing the built `.jsx` by hand, while the built-in engine renders without it. Adobe Premiere Pro is optional as well — it is only needed to open the exported XML, Reelsi itself does not call it.
- Optional tools: `rclone` (Google Drive downloads), `yt-dlp` (music and podcasts from YouTube). YouTube downloads also need `node` in PATH: yt-dlp runs with it as the JavaScript runtime.
- Optional Python packages from `requirements-optional.txt` come one by one: every one enables exactly one feature and everything else keeps working (`pedalboard` — live monitoring through VST3 plug-ins and the output device list; `gigaam` — word-level cuts (without it cutting runs on the CTC model `ctc:ru`); `silero-vad`, `rembg`, `anthropic`, `yt-dlp`). `python doctor.py` names what is missing and what turns off without it.
- `sentence-transformers` (insert library search, from `requirements-optional.txt`): the model `google/embeddinggemma-2` (about 1.5 GB) downloads on the first search.
- The AI denoiser arrives on demand: the RoFormer engine is a separate environment with its own models, downloaded from the Voice panel, and without it the previous deep-filter binary is used.
- Subtitle templates use SF Pro; rebuild them for another font via `python tools/harvest_good.py "path/to/reference.xml"`.

## Installation

Run all commands from the `reelsi/` clone folder.

Non-editable installation (`pip install .` or `pipx`) is not supported because templates, static assets, and user configuration files live inside the repository clone folder.

Run the automated installer — `install.ps1` on Windows, `install.sh` on macOS and Linux:

```bash
powershell -ExecutionPolicy Bypass -File install.ps1   # Windows
bash install.sh                                        # macOS and Linux
```

Both installers only install dependencies: the `reelsi`, `reelsi-webui` and `reelsi-doctor` commands appear after `pip install -e .`. Neither installs Python or ffmpeg — `install.sh` needs a system `python3` and both stop and tell you what is missing instead of installing it.

Or install manually:

```bash
pip install torch==2.11.0 torchaudio==2.11.0 torchvision==0.26.0 --index-url https://download.pytorch.org/whl/cu126
pip install -r requirements.txt -c constraints.txt
pip install -r requirements-optional.txt -c constraints.txt
```

Editable installation from clone (registers CLI commands `reelsi`, `reelsi-webui`, `reelsi-doctor`):

```bash
pip install -e .
# with optional dependencies:
pip install -e ".[optional]"
```

Dependency versions in `requirements.txt` carry an upper bound. Leave it in place: a fresh major release can break the subtitle step on a clean install — librosa 1.0 dropped its `audioread` fallback, and PyAV 19 removed an argument that faster-whisper 1.2 still passes, so PyAV is pinned below 19. If `pip check` or the subtitle step reports a version conflict, reinstall with the pinned versions rather than unpinning. The installers install exact versions from `constraints.txt` — the set the tests were run on; `torch` is not in it, the installer installs it for your graphics card.

Verify your environment with `python doctor.py` (or `reelsi-doctor`), which checks installed tools, GPU acceleration, and missing components.

## Quick start

Clone the repository into your workspace, next to your footage folders:

```
my_workspace/
├── reelsi/            ← this repository
├── camera1/           ← camera footage
├── camera2/
└── music/
```

Start the web interface:

```bash
python webui.py          # or: reelsi-webui
```

Open http://127.0.0.1:5001 to run the three-step wizard (Cut, Markup, After Effects). On first run, `webui.py` creates `insertlib.json`, `styles/`, and `speakers/` from `examples/*.example.json`. Configure AI keys via ⚙ in the UI (stored in gitignored `ai_config.json`).

CLI commands:

```bash
python -m core.omni_cut --cam1 A.MP4 --cam2 B.MP4 --out cut.xml
```

## Known limitations

- Verified only on Windows 11 with NVIDIA GPU and Adobe applications.
- The After Effects path is the only one verified end to end; the Premiere XML and `.drp` exports work but are tested less.
- Premiere XML and `.drp` export contain known issues documented in [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md).
- The built-in render repeats the preview approximately: glow, Lumetri and the censor mosaic are close to the After Effects result, but motion blur is not there.
- The Lumetri colour in the browser preview is an approximation: the real Lumetri curves are closed, so the preview shows the direction of the correction, not the exact result.
- Beta status: configuration and project schemas may change between releases.

## Documentation

- [docs/FEATURES.md](docs/FEATURES.md) — every feature, step by step (English); Russian version: [docs/FEATURES.ru.md](docs/FEATURES.ru.md).
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — detailed architecture (Russian); English overview: [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md).
- [docs/CUTTING_SPEC.md](docs/CUTTING_SPEC.md) — the full cutting architecture (Russian).
- [docs/INSERTS_SPEC.md](docs/INSERTS_SPEC.md) — photo and video inserts (Russian).
- [docs/INTRO_SPEC.md](docs/INTRO_SPEC.md) — the intro text behind the speaker (Russian).
- [docs/HIGHLIGHT_SPEC.md](docs/HIGHLIGHT_SPEC.md) — subtitle word highlights (Russian).
- [docs/DESIGN.md](docs/DESIGN.md) — interface style reference (Russian).
- [docs/DRP_SPEC.md](docs/DRP_SPEC.md) — DaVinci Resolve `.drp` export (Russian).
- [docs/PLATFORMS.md](docs/PLATFORMS.md) — porting notes for macOS, AMD and Linux (Russian).
- [docs/ROADMAP.md](docs/ROADMAP.md) — open directions and the history of decisions (Russian).
- [docs/KNOWN_ISSUES.md](docs/KNOWN_ISSUES.md) — known defects (Russian).
- [docs/CLA.md](docs/CLA.md) — contributor license agreement.
- [docs/TRADEMARK.md](docs/TRADEMARK.md) — trademark policy.
- [.github/CONTRIBUTING.md](.github/CONTRIBUTING.md) — contribution guidelines.
- [CHANGELOG.md](CHANGELOG.md) — release history.

## Development

Install development dependencies and configure git hooks:

```bash
pip install -r requirements-dev.txt
pre-commit install
```

Run test suite and linters locally (CI validates the same checks):

```bash
python -m pytest tests -q
python -m pytest tests -q -n auto --dist loadgroup -m "not perf"   # as in CI
ruff check .
mypy
```

The second form is what CI runs: `-n auto` (pytest-xdist) spreads the suite over
workers, `--dist loadgroup` keeps the tests that start a real Chrome
(`xdist_group("chrome")`) inside one worker — several browsers at once measure
geometry unreliably — and `-m "not perf"` leaves out the time-budget tests, which
measure the runner rather than the code (they run locally). Keep the two flags
together: without the group the Chrome tests scatter over workers.

## License

Reelsi is licensed under AGPL-3.0-or-later. You may modify and redistribute it under the same license, or contact the author for commercial licensing.

- Third-party inventory: [NOTICE](NOTICE)
- Trademark policy: [docs/TRADEMARK.md](docs/TRADEMARK.md)
- Security policy: [.github/SECURITY.md](.github/SECURITY.md)

Third-party components:
- Adobe, Premiere Pro, and After Effects are trademarks of Adobe Inc., not affiliated with this project.
- Robust Video Matting is licensed under GPL-3.0 and downloaded when rotoscoping is used.
- GigaAM and Qwen2.5-Omni model weights are governed by their respective licenses.
- SF Pro font is not distributed with this repository.
- `yt-dlp`: users are responsible for downloaded media content.
