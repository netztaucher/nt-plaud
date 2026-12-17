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

## Running Tests

```bash
python3 -m unittest discover -v
```

## Related Projects

- **[OpenPlod](https://github.com/RemiPelloux/OpenPlod)** — Local-first desktop & mobile vault for Plaud recordings (waveform player, transcripts, chapters, search, and AI chat). Point OpenPlod's *Plaud Sync Folder* to `nt-plaud`'s `openplod.inbox_dir` for seamless automatic import without needing Partner API BLE credentials (see [OpenPlod Discussion #1](https://github.com/RemiPelloux/OpenPlod/discussions/1)).
- **[@plaud-ai/cli](https://www.npmjs.com/package/@plaud-ai/cli)** — Official Plaud CLI used by `nt-plaud` to fetch recordings from a regular consumer account.

## License

[MIT](LICENSE)
