# nt-plaud

> Automatic, local-first sync pipeline for Plaud recordings — **zero Plaud transcription minutes, no Partner API required, works with EU/consumer accounts, and feeds [OpenPlod](https://github.com/RemiPelloux/OpenPlod) automatically.**

[Deutsche Version (README.de.md)](README.de.md)

## Why?

Direct Bluetooth extraction from Plaud recorders requires a Plaud Partner API identity (`plaud-device.json`), which is not available to regular consumer accounts (and has no EU partner endpoint).

`nt-plaud` bridges that gap cleanly:
1. Your Plaud recorder syncs over Bluetooth to the official Plaud phone app (transport only — **0 Plaud AI minutes consumed**).
2. `nt-plaud` polls your Plaud account every 15 minutes via the official [`@plaud-ai/cli`](https://www.npmjs.com/package/@plaud-ai/cli) using your regular consumer login.
3. Everything else runs **100% locally** on your Mac or Linux machine:
   - **Verify** audio integrity (duration check via `ffprobe` + SHA-256)
   - **Transcribe** locally with `whisper.cpp` (`ggml-large-v3` + Silero VAD, `-mc 0` anti-hallucination, auto language)
   - **Archive** atomically (`*.part` + `fsync` + `rename`) into any local or synced folder (Nextcloud, Dropbox, Syncthing, iCloud, etc.)
   - **Feed OpenPlod** automatically by dropping `.ogg` copies into OpenPlod's *Plaud Sync Folder* (including original recording timestamps and Plaud hardware chapter markers!)
   - **Optional:** Create a denoised listening copy with [DeepFilterNet 3](https://github.com/Rikorose/DeepFilterNet) (keeping the untouched original for Whisper)
   - **Optional:** Generate a local Markdown summary via any OpenAI-compatible local LLM server (LM Studio, Ollama, llama.cpp) with automatic chunked map-reduce for multi-hour recordings
   - **Optional (macOS):** Add a Things 3 inbox task per new recording

## Architecture

```mermaid
flowchart TD
  A[Plaud Recorder] -->|Bluetooth| B[Plaud Mobile App]
  B -->|Upload| C[Plaud Account]
  C -->|@plaud-ai/cli every 15 min| D[nt-plaud / plaud_sync.py]
  D -->|whisper.cpp + Silero VAD| E[Local Transcript txt/srt/json]
  D -->|Atomic .ogg copy| F[OpenPlod Sync Folder]
  D -.->|Optional: DeepFilterNet 3| G[Denoised listening copy .m4a]
  E -.->|Optional: Local LLM| H[Chunked Markdown Summary]
  E --> I[Archive Folder / Nextcloud / Dropbox]
  G -.-> I
  H -.-> I
```

## Design Guarantees

- **Zero Python dependencies:** Pure Python 3.10+ standard library.
- **Non-destructive:** Never deletes recordings from Plaud or locally.
- **Idempotent & resumable:** Every stage is checkpointed in `state.json`; interrupted runs resume cleanly without redoing work.
- **Sync-client safe:** Files are written to `*.part`, `fsync`ed, and atomically renamed so Nextcloud/Dropbox/Syncthing never sync half-written files.
- **Single-instance lock:** PID lock directory prevents overlapping runs and recovers stale locks automatically.

## Quick Start (macOS)

### 1. Prerequisites

```bash
brew install python ffmpeg whisper-cpp
# Node.js 20+ (via Homebrew, fnm, or nvm)
```

Download Whisper & Silero VAD models (if using local transcription):
```bash
mkdir -p ~/.local/share/whisper
# Download ggml-large-v3.bin and ggml-silero-v5.1.2.bin into ~/.local/share/whisper/
```

### 2. Install LaunchAgent & `@plaud-ai/cli`

```bash
git clone https://github.com/netztaucher/nt-plaud.git
cd nt-plaud
bash install.sh
```

### 3. Log in to Plaud once

```bash
node "$HOME/Library/Application Support/nt-plaud/cli/node_modules/@plaud-ai/cli/dist/index.js" login
```

### 4. Configure

Edit `~/Library/Application Support/nt-plaud/config.json` (created automatically from [`config.example.json`](config.example.json)):

- Set `target_dir` to your archive folder (e.g., `~/PlaudRecordings` or your Nextcloud/Dropbox folder).
- Set `openplod.inbox_dir` and point OpenPlod → **Settings → Plaud Sync Folder** to the same path with **Auto-import** enabled.
- Optionally enable `denoise`, `summary` (LM Studio / Ollama), or `notifications.things`.

### 5. Run manually or check status

```bash
# Trigger an immediate run on macOS
launchctl kickstart gui/$(id -u)/org.nt-plaud.sync

# Or run directly on macOS / Linux
python3 plaud_sync.py /path/to/config.json

# Check last run status
cat "$HOME/Library/Application Support/nt-plaud/status.json"
```

### Uninstall (macOS LaunchAgent)

```bash
bash install.sh --uninstall
```
This removes only the LaunchAgent; your config, Plaud login, and archived recordings are never touched.

## Optional: `openplod-whisper` Wrapper

If you use OpenPlod's built-in local transcription, [`openplod/openplod-whisper`](openplod/openplod-whisper) is an optional `WHISPER_BIN` wrapper that swaps in `ggml-large-v3-turbo.bin` and enables Silero VAD so silent passages don't produce hallucinated subtitles.

## Archive: mirror OpenPlod collections (`plaud_archive.py`)

OpenPlod is where recordings get sorted into (nested) collections. `plaud_archive.py` keeps the archive folder in the same shape, so the folder tree you see in OpenPlod is the folder tree in your synced folder:

```text
<target>/<Collection>/<Subcollection>/<recording folder>/   recordings in a collection
<target>/<YYYY>/<recording folder>/                         recordings in no collection
```

Each recording folder holds all files of that recording: what `plaud_sync.py` wrote (audio, transcript, summary), OpenPlod's own summary and transcript as Markdown, a copy of the audio when the folder has none yet (for example an upload that never went through `plaud_sync.py`), and one descriptor file.

**The descriptor** (`recording.json` by default) is the machine-readable entry point for other tools. It carries `schema: "nt-plaud/recording/1"`, the recording (OpenPlod id, title, time, duration, audio SHA-256, source), its collections with their folder paths, the folder's location relative to the archive root, the transcript version, the analysis (summary object and tasks, or `null`), and a `files` list that names every file in the folder with its `role` (`audio`, `audio-denoised`, `transcript-text`, `summary`, `openplod-summary`, `openplod-transcript`, `plaud-meta`, `other`), its `source` (`plaud-sync`, `openplod`, `unknown`), size and media type.

How it behaves:

- **Never changes OpenPlod's data.** It only sends `GET` requests to the local API (`/api/v1/collections`, `/api/recordings`, `/api/recordings/:id`, `/api/recordings/:id/audio`) with the pairing token read from `token_file`. The token is never logged. The one exception is opt-in, see *Documents* below.
- **Existing folders are found by content, not by name:** the audio SHA-256 in `meta.json` is matched against OpenPlod's fingerprint, later runs use the OpenPlod id in the descriptor.
- **Moves, never copies.** A recording added to a collection moves from its year folder into the collection folder; removed from every collection it moves back under its year. With several collections the first path in alphabetical order holds the folder and the descriptor lists all of them.
- **Collections are tracked by id.** Each collection folder holds a small `.nt-plaud-collection.json`, so renaming or re-parenting a collection in OpenPlod renames the folder. A collection deleted in OpenPlod loses that marker; its folder is removed only when nothing else is left in it.
- **Nothing foreign is overwritten or deleted.** A taken destination name gets a short id suffix. Only the files this script generates are rewritten, and only when their content changes. Recordings in OpenPlod's Trash and recordings still processing are left alone.
- **`plaud_sync.py` stays consistent.** Both scripts take the same lock, and after a move the folder path stored in `plaud_sync.py`'s `state.json` is updated (a backup `state.json.bak-archive-<run>` is written first). Set `archive.plaud_sync_state` to enable this.
- **Every folder move is journaled** in `<base_dir>/archive-journal.jsonl`.
- **Documents (opt-in).** OpenPlod keeps documents in their own folders, separate from collections, and has a managed Markdown export for them. With `archive.openplod.export_documents: true` each run ends with one `POST /api/v1/exports/markdown`, which asks OpenPlod to refresh that export (a dry run asks for a dry run). Choose the export folder in OpenPlod first, for example `<target>/Documents`. Documents changed outside OpenPlod are reported and left alone.

```bash
# Show what would change; writes nothing
python3 plaud_archive.py --dry-run

# Run for real (add --verbose to list every action)
python3 plaud_archive.py

# Reverse the folder moves of the last run (generated files stay where they are)
python3 plaud_archive.py --undo
```

Configuration lives in the `archive` block of `config.json` (see [`config.example.json`](config.example.json)). `archive.target_dir` falls back to the top-level `target_dir`. Not yet wired into `install.sh`. To run it every 15 minutes on macOS, copy `plaud_archive.py` to `<base_dir>/bin/`, fill in [`launchd/plaud-archive.plist.template`](launchd/plaud-archive.plist.template) and load it with `launchctl bootstrap gui/$(id -u) <plist>`; `launchctl bootout gui/$(id -u)/<label>` stops it again and leaves all files in place.

Known limits: every run fetches each recording's full transcript from OpenPlod; links created earlier by the optional Things notification keep pointing at the old folder after a move.

## Running Tests

```bash
python3 -m unittest discover -v
```

## Related Projects

- **[OpenPlod](https://github.com/RemiPelloux/OpenPlod)** — Local-first desktop & mobile vault for Plaud recordings (waveform player, transcripts, chapters, search, and AI chat). Point OpenPlod's *Plaud Sync Folder* to `nt-plaud`'s `openplod.inbox_dir` for seamless automatic import without needing Partner API BLE credentials (see [OpenPlod Discussion #1](https://github.com/RemiPelloux/OpenPlod/discussions/1)).
- **[@plaud-ai/cli](https://www.npmjs.com/package/@plaud-ai/cli)** — Official Plaud CLI used by `nt-plaud` to fetch recordings from a regular consumer account.

## License

[MIT](LICENSE)
