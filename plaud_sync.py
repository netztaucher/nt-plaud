#!/usr/bin/env python3
"""nt-plaud: Pull Plaud recordings via the official @plaud-ai/cli, transcribe locally
with whisper.cpp, archive atomically to any local or synced folder, feed OpenPlod's
Sync Folder, and optionally denoise (DeepFilterNet) or summarize with a local LLM.

Core guarantees:
- Idempotent per recording (state.json resumes cleanly after interruptions)
- Single-instance PID lock (never runs twice concurrently)
- Non-destructive (never deletes recordings from Plaud or locally)
- Atomic writes (*.part + fsync + os.replace so sync clients never see partial files)
- Zero third-party Python dependencies (pure standard library, Python 3.10+)
"""

from __future__ import annotations

import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")

PROMPTS = {
    "en": {
        "overall": (
            "Summarize this conversation transcript factually. Never invent facts, names, or dates. "
            "If something is unclear, state that explicitly. Output Markdown with the sections: "
            "'Summary', 'Topics', 'Decisions', and 'Action Items' (with owner if explicitly mentioned)."
        ),
        "chunk": (
            "You are given one part of a conversation transcript. Write concise bullet notes covering "
            "topics, key statements, decisions, and action items with owners if mentioned. Never invent facts."
        ),
        "compress": (
            "You are given notes from consecutive parts of a conversation. Condense them into concise "
            "bullet points without losing any decisions or action items. Never invent facts."
        ),
        "summary_heading": r"^#+\s*\**(?:Summary|Kurzfassung)\**\s*$(.*?)(?=^#+\s|\Z)",
    },
    "de": {
        "overall": (
            "Du fasst deutsche Gespraechstranskripte sachlich zusammen. Erfinde nichts. "
            "Wenn etwas unklar ist, schreibe das. Ausgabe in Markdown mit den Abschnitten "
            "'Kurzfassung', 'Themen', 'Entscheidungen', 'Aufgaben' (mit Verantwortlichem, falls genannt)."
        ),
        "chunk": (
            "Du bekommst einen Teil eines deutschen Gespraechstranskripts. Schreibe knappe Notizen als "
            "Stichpunkte: Themen, Aussagen, Entscheidungen, Aufgaben mit Verantwortlichem. Erfinde nichts."
        ),
        "compress": (
            "Du bekommst Notizen zu aufeinanderfolgenden Teilen eines Gespraechs. Verdichte sie zu "
            "knappen Stichpunkten, ohne Entscheidungen oder Aufgaben zu verlieren. Erfinde nichts."
        ),
        "summary_heading": r"^#+\s*\**(?:Kurzfassung|Summary)\**\s*$(.*?)(?=^#+\s|\Z)",
    },
}


class AuthError(Exception):
    """Raised when the Plaud CLI reports an expired or missing login (exit code 2)."""


def default_base_dir() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/nt-plaud")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(xdg, "nt-plaud")


def _expand(path: str) -> str:
    return os.path.expanduser(path) if path else ""


def _resolve_binary(configured: str, name: str, extra_dirs: tuple[str, ...] = ()) -> str:
    if configured:
        return _expand(configured)
    found = shutil.which(name)
    if found:
        return found
    candidates = [
        *extra_dirs,
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
    ]
    for directory in candidates:
        path = os.path.join(directory, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return name


@dataclass
class Config:
    base_dir: str = field(default_factory=default_base_dir)
    target_dir: str = field(default_factory=lambda: os.path.expanduser("~/PlaudRecordings"))
    require_mount: str = ""
    require_sync_db_root: str = ""

    node_bin: str = ""
    cli_script: str = ""
    ffmpeg_bin: str = ""
    ffprobe_bin: str = ""
    whisper_cli_bin: str = ""
    deep_filter_bin: str = ""
    lms_bin: str = ""

    transcription_enabled: bool = True
    whisper_model: str = field(default_factory=lambda: os.path.expanduser("~/.local/share/whisper/ggml-large-v3.bin"))
    vad_model: str = field(default_factory=lambda: os.path.expanduser("~/.local/share/whisper/ggml-silero-v5.1.2.bin"))
    language: str = "auto"
    threads: int = 8

    openplod_inbox: str = ""

    denoise_enabled: bool = False
    attenuation_db: str = "30"
    max_denoise_attempts: int = 3

    summary_enabled: bool = False
    llm_base: str = "http://127.0.0.1:1234"
    llm_model: str = "google/gemma-3-27b"
    summary_language: str = "en"
    chunk_chars: int = 10_000
    max_summary_attempts: int = 5
    autostart_lm_studio: bool = False

    macos_error_notifications: bool = True
    things_enabled: bool = False
    things_notify_since_utc: str = ""
    things_max_attempts: int = 3
    things_web_url_prefix: str = ""
    things_web_url_root: str = ""

    def __post_init__(self) -> None:
        self.base_dir = _expand(self.base_dir)
        self.target_dir = _expand(self.target_dir)
        self.require_mount = _expand(self.require_mount)
        self.require_sync_db_root = _expand(self.require_sync_db_root)
        self.whisper_model = _expand(self.whisper_model)
        self.vad_model = _expand(self.vad_model)
        self.openplod_inbox = _expand(self.openplod_inbox)
        self.things_web_url_root = _expand(self.things_web_url_root)

        self.node_bin = _resolve_binary(self.node_bin, "node")
        self.ffmpeg_bin = _resolve_binary(self.ffmpeg_bin, "ffmpeg")
        self.ffprobe_bin = _resolve_binary(self.ffprobe_bin, "ffprobe")
        self.whisper_cli_bin = _resolve_binary(self.whisper_cli_bin, "whisper-cli")
        self.deep_filter_bin = _resolve_binary(self.deep_filter_bin, "deep-filter")
        self.lms_bin = _resolve_binary(self.lms_bin, "lms")
        if not self.cli_script:
            self.cli_script = os.path.join(
                self.base_dir, "cli", "node_modules", "@plaud-ai", "cli", "dist", "index.js"
            )
        else:
            self.cli_script = _expand(self.cli_script)

    @property
    def queue_dir(self) -> str:
        return os.path.join(self.base_dir, "queue")

    @property
    def state_path(self) -> str:
        return os.path.join(self.base_dir, "state.json")

    @property
    def status_path(self) -> str:
        return os.path.join(self.base_dir, "status.json")

    @property
    def lock_dir(self) -> str:
        return os.path.join(self.base_dir, "lock")

    @property
    def log_path(self) -> str:
        return os.path.join(self.base_dir, "logs", "sync.log")

    def env(self) -> dict[str, str]:
        path_parts = [
            os.path.dirname(self.node_bin) if os.path.isabs(self.node_bin) else "",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            os.path.expanduser("~/.local/bin"),
            os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        ]
        return {
            **os.environ,
            "PATH": ":".join(p for p in path_parts if p),
            "NO_COLOR": "1",
            "HF_HUB_OFFLINE": "1",
        }

    @classmethod
    def load(cls, config_path: str | None = None) -> "Config":
        path = config_path or os.environ.get("NT_PLAUD_CONFIG") or os.path.join(default_base_dir(), "config.json")
        path = _expand(path)
        raw: dict[str, Any] = {}
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)

        bins = raw.get("binaries") or {}
        tr = raw.get("transcription") or {}
        op = raw.get("openplod") or {}
        dn = raw.get("denoise") or {}
        sm = raw.get("summary") or {}
        nt = raw.get("notifications") or {}
        th = nt.get("things") or {}

        base_dir = raw.get("base_dir") or default_base_dir()
        return cls(
            base_dir=base_dir,
            target_dir=raw.get("target_dir") or os.path.expanduser("~/PlaudRecordings"),
            require_mount=raw.get("require_mount", ""),
            require_sync_db_root=raw.get("require_sync_db_root", ""),
            node_bin=bins.get("node", ""),
            cli_script=bins.get("plaud_cli", ""),
            ffmpeg_bin=bins.get("ffmpeg", ""),
            ffprobe_bin=bins.get("ffprobe", ""),
            whisper_cli_bin=bins.get("whisper_cli", ""),
            deep_filter_bin=bins.get("deep_filter", ""),
            lms_bin=bins.get("lms", ""),
            transcription_enabled=bool(tr.get("enabled", True)),
            whisper_model=tr.get("model") or os.path.expanduser("~/.local/share/whisper/ggml-large-v3.bin"),
            vad_model=tr.get("vad_model") or os.path.expanduser("~/.local/share/whisper/ggml-silero-v5.1.2.bin"),
            language=str(tr.get("language", "auto")),
            threads=int(tr.get("threads", 8)),
            openplod_inbox=op.get("inbox_dir", os.path.join(base_dir, "openplod-inbox")),
            denoise_enabled=bool(dn.get("enabled", False)),
            attenuation_db=str(dn.get("attenuation_db", "30")),
            max_denoise_attempts=int(dn.get("max_attempts", 3)),
            summary_enabled=bool(sm.get("enabled", False)),
            llm_base=str(sm.get("api_base", "http://127.0.0.1:1234")).rstrip("/"),
            llm_model=str(sm.get("model", "google/gemma-3-27b")),
            summary_language=str(sm.get("language", "en")),
            chunk_chars=int(sm.get("chunk_chars", 10_000)),
            max_summary_attempts=int(sm.get("max_attempts", 5)),
            autostart_lm_studio=bool(sm.get("autostart_lm_studio", False)),
            macos_error_notifications=bool(nt.get("macos_errors", True)),
            things_enabled=bool(th.get("enabled", False)),
            things_notify_since_utc=str(th.get("notify_since_utc", "")),
            things_max_attempts=int(th.get("max_attempts", 3)),
            things_web_url_prefix=str(th.get("web_url_prefix", "")),
            things_web_url_root=str(th.get("web_url_root", "")),
        )


def write_json(path: str, data: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def parse_duration(text: str | None) -> int | None:
    if not text:
        return None
    cleaned = text.strip()
    match = re.fullmatch(r"(?:(\d+):)?(\d+):(\d+)", cleaned)
    if match:
        return int(match.group(1) or 0) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
    parts = re.findall(r"(\d+)\s*([hms])", cleaned)
    if not parts:
        return None
    return sum(int(num) * {"h": 3600, "m": 60, "s": 1}[unit] for num, unit in parts)


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def copy_atomic(src: str, dst: str) -> None:
    part = dst + ".part"
    shutil.copyfile(src, part)
    with open(part, "rb") as f:
        os.fsync(f.fileno())
    os.replace(part, dst)


def split_chunks(text: str, max_chars: int) -> list[str]:
    """Splits text on line boundaries up to `max_chars`; hard-splits overlong lines."""
    chunks: list[str] = []
    current = ""
    for line in text.splitlines():
        while len(line) > max_chars:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:max_chars])
            line = line[max_chars:]
        if current and len(current) + 1 + len(line) > max_chars:
            chunks.append(current)
            current = line
        else:
            current = (current + "\n" + line) if current else line
    if current.strip():
        chunks.append(current)
    return chunks


def normalize_whisper_json(raw: dict[str, Any]) -> dict[str, Any]:
    """Converts whisper-cli (-ojf) output into a compact {text, segments, language} dict."""
    segments = []
    for entry in raw.get("transcription", []):
        text = entry.get("text", "").strip()
        if text:
            segments.append({
                "id": len(segments),
                "start": entry["offsets"]["from"] / 1000,
                "end": entry["offsets"]["to"] / 1000,
                "text": text,
            })
    return {
        "text": " ".join(s["text"] for s in segments),
        "segments": segments,
        "language": raw.get("result", {}).get("language"),
    }


def extract_short_summary(summary_path: str, max_len: int = 800, language: str = "en") -> str:
    try:
        with open(summary_path, encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return ""
    pattern = PROMPTS.get(language, PROMPTS["en"])["summary_heading"]
    match = re.search(pattern, text, re.M | re.S)
    section = (match.group(1) if match else "").strip()
    if len(section) <= max_len:
        return section
    return section[:max_len].rsplit(" ", 1)[0] + " ..."


class PlaudSync:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def log(self, msg: str) -> None:
        line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        os.makedirs(os.path.dirname(self.cfg.log_path), exist_ok=True)
        with open(self.cfg.log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def run_cmd(self, cmd: list[str], timeout: int) -> str:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self.cfg.env())
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()[-200:]
            raise RuntimeError(f"{os.path.basename(cmd[0])} failed: {detail}")
        return result.stdout

    def cli(self, *args: str) -> str:
        result = subprocess.run(
            [self.cfg.node_bin, self.cfg.cli_script, *args],
            capture_output=True,
            text=True,
            timeout=120,
            env=self.cfg.env(),
        )
        out = ANSI_RE.sub("", result.stdout)
        if result.returncode == 2:
            raise AuthError("Plaud login expired or missing. Run `plaud login` to re-authenticate.")
        if result.returncode != 0:
            err = ANSI_RE.sub("", result.stderr).strip()[-300:]
            raise RuntimeError(f"plaud {args[0]} exit {result.returncode}: {err}")
        return out

    def list_ids(self) -> list[str]:
        out = self.cli("files", "-s", "100")
        ids: list[str] = []
        for fid in re.findall(r"\bf_[0-9A-Za-z]{16,}\b", out):
            if fid not in ids:
                ids.append(fid)
        return ids

    def details(self, fid: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for line in self.cli("file", fid).splitlines():
            match = re.match(r"\s*([a-z_]+):\s+(.*\S)\s*$", line)
            if match:
                parsed[match.group(1)] = match.group(2)
        if parsed.get("id") != fid:
            raise RuntimeError(f"Could not parse metadata for {fid}")
        return parsed

    def probe_duration(self, path: str) -> float:
        out = self.run_cmd(
            [self.cfg.ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            timeout=60,
        )
        return float(out.strip())

    def download(self, fid: str, dst: str) -> None:
        out = self.cli("audio", fid)
        match = re.search(r"https://\S+", out)
        if not match:
            raise RuntimeError("No download URL returned by Plaud CLI")
        part = dst + ".part"
        with urllib.request.urlopen(match.group(0), timeout=120) as resp, open(part, "wb") as f:
            shutil.copyfileobj(resp, f, 1 << 20)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, dst)

    def target_available(self) -> bool:
        if self.cfg.require_mount and not os.path.ismount(self.cfg.require_mount):
            return False
        if self.cfg.require_sync_db_root and not glob.glob(os.path.join(self.cfg.require_sync_db_root, ".sync_*.db")):
            return False
        return True

    def target_folder(self, fid: str, info: dict[str, str]) -> str:
        utc = dt.datetime.fromisoformat(info["created_at"]).replace(tzinfo=dt.timezone.utc)
        local_dt = utc.astimezone()
        name = f"{local_dt:%Y-%m-%d_%H%M}"
        title = info.get("name", "")
        if title and not re.fullmatch(r"[\d\-: ]+", title):
            slug = re.sub(r"[^0-9A-Za-zÄÖÜäöüß]+", "-", title).strip("-")[:60]
            if slug:
                name += "_" + slug
        path = os.path.join(self.cfg.target_dir, f"{local_dt:%Y}", name)
        meta = os.path.join(path, "meta.json")
        if os.path.exists(path) and read_json(meta, {}).get("id") not in (None, fid):
            path += "_" + fid[-6:]
        return path

    def transcribe(self, qdir: str) -> None:
        wav = os.path.join(qdir, "audio.wav")
        raw_prefix = os.path.join(qdir, "whisper")
        try:
            self.run_cmd(
                [self.cfg.ffmpeg_bin, "-loglevel", "error", "-y", "-i", os.path.join(qdir, "audio.ogg"),
                 "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav],
                timeout=1800,
            )
            cmd = [
                self.cfg.whisper_cli_bin,
                "-m", self.cfg.whisper_model,
                "-f", wav,
                "-l", self.cfg.language,
                "-t", str(self.cfg.threads),
                "-mc", "0",
                "-osrt", "-ojf",
                "-of", raw_prefix,
                "--no-prints",
            ]
            if self.cfg.vad_model and os.path.isfile(self.cfg.vad_model):
                cmd.extend(["--vad", "-vm", self.cfg.vad_model])
            self.run_cmd(cmd, timeout=6 * 3600)
            with open(raw_prefix + ".json", encoding="utf-8") as f:
                normalized = normalize_whisper_json(json.load(f))
            write_json(os.path.join(qdir, "audio.json"), normalized)
            txt_tmp = os.path.join(qdir, "audio.txt.tmp")
            with open(txt_tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(s["text"] for s in normalized["segments"]) + "\n")
            os.replace(txt_tmp, os.path.join(qdir, "audio.txt"))
            os.replace(raw_prefix + ".srt", os.path.join(qdir, "audio.srt"))
        finally:
            for artifact in (wav, raw_prefix + ".json"):
                if os.path.exists(artifact):
                    os.remove(artifact)

    def denoise(self, qdir: str) -> str:
        src = os.path.join(qdir, "audio.ogg")
        if not os.path.exists(src):
            raise RuntimeError("audio.ogg missing in queue directory")
        wav = os.path.join(qdir, "clean-in.wav")
        out_dir = os.path.join(qdir, "clean")
        cleaned_wav = os.path.join(out_dir, "clean-in.wav")
        dst = os.path.join(qdir, "recording-clean.m4a")
        try:
            self.run_cmd(
                [self.cfg.ffmpeg_bin, "-loglevel", "error", "-y", "-i", src, "-ar", "48000", "-ac", "1", wav],
                timeout=1800,
            )
            os.makedirs(out_dir, exist_ok=True)
            self.run_cmd(
                [self.cfg.deep_filter_bin, "-D", "-a", self.cfg.attenuation_db, "-o", out_dir, wav],
                timeout=3 * 3600,
            )
            self.run_cmd(
                [self.cfg.ffmpeg_bin, "-loglevel", "error", "-y", "-i", cleaned_wav,
                 "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", dst],
                timeout=1800,
            )
        finally:
            for artifact in (wav, cleaned_wav):
                if os.path.exists(artifact):
                    os.remove(artifact)
        return dst

    def llm_reachable(self) -> bool:
        try:
            with urllib.request.urlopen(self.cfg.llm_base + "/v1/models", timeout=3) as resp:
                return resp.status == 200
        except Exception:
            return False

    def call_llm(self, system: str, user: str, max_tokens: int) -> str:
        body = {
            "model": self.cfg.llm_model,
            "temperature": 0.2,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        req = urllib.request.Request(
            self.cfg.llm_base + "/v1/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=1800) as resp:
                payload = json.load(resp)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"LLM HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:200]}")
        content = payload["choices"][0]["message"]["content"]
        content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
        if not content:
            raise RuntimeError("Empty response from local LLM")
        return content

    def summarize(self, text: str) -> str:
        if not self.llm_reachable():
            if not self.cfg.autostart_lm_studio:
                raise RuntimeError(f"Local LLM server not reachable at {self.cfg.llm_base}")
            subprocess.run([self.cfg.lms_bin, "server", "start"], capture_output=True, text=True, timeout=60, env=self.cfg.env())
            for _ in range(20):
                if self.llm_reachable():
                    break
                time.sleep(1)
            else:
                raise RuntimeError("LM Studio server did not start in time")

        prompts = PROMPTS.get(self.cfg.summary_language, PROMPTS["en"])
        chunk_count = 1
        if len(text) <= self.cfg.chunk_chars:
            content = self.call_llm(prompts["overall"], f"Transcript:\n\n{text}", 4000)
        else:
            chunks = split_chunks(text, self.cfg.chunk_chars)
            chunk_count = len(chunks)
            notes = [
                self.call_llm(prompts["chunk"], f"Part {idx} of {chunk_count}:\n\n{chunk}", 3000)
                for idx, chunk in enumerate(chunks, 1)
            ]
            while len("\n\n".join(notes)) > self.cfg.chunk_chars and len(notes) > 1:
                groups = split_chunks("\n\n".join(notes), self.cfg.chunk_chars)
                if len(groups) >= len(notes):
                    break
                notes = [self.call_llm(prompts["compress"], group, 3000) for group in groups]
            content = self.call_llm(
                prompts["overall"],
                "Notes from consecutive parts of the conversation:\n\n" + "\n\n".join(notes)[: self.cfg.chunk_chars],
                4000,
            )

        header = f"<!-- generated locally with {self.cfg.llm_model} on {dt.datetime.now():%Y-%m-%d %H:%M}"
        header += f" ({chunk_count} parts) -->\n\n" if chunk_count > 1 else " -->\n\n"
        return header + content + "\n"

    def acquire_lock(self) -> bool:
        try:
            os.mkdir(self.cfg.lock_dir)
        except FileExistsError:
            pid = read_json(os.path.join(self.cfg.lock_dir, "pid.json"), {}).get("pid")
            try:
                if pid:
                    os.kill(pid, 0)
                    return False
            except ProcessLookupError:
                pass
            if time.time() - os.path.getmtime(self.cfg.lock_dir) < 60 and not pid:
                return False
            shutil.rmtree(self.cfg.lock_dir, ignore_errors=True)
            os.mkdir(self.cfg.lock_dir)
        write_json(os.path.join(self.cfg.lock_dir, "pid.json"), {"pid": os.getpid()})
        return True

    def notify_error(self, message: str) -> None:
        if not self.cfg.macos_error_notifications or sys.platform != "darwin":
            return
        safe = message[:180].replace("\\", "").replace('"', "'")
        subprocess.run(
            ["/usr/bin/osascript", "-e", f'display notification "{safe}" with title "nt-plaud"'],
            capture_output=True,
            timeout=10,
        )

    def things_due(self, st: dict[str, Any]) -> bool:
        if not self.cfg.things_enabled or sys.platform != "darwin":
            return False
        if st.get("notified") or not st.get("archived"):
            return False
        if st.get("things_attempts", 0) >= self.cfg.things_max_attempts:
            return False
        created = (st.get("details") or {}).get("created_at", "")
        if self.cfg.things_notify_since_utc and created < self.cfg.things_notify_since_utc:
            return False
        return True

    def notify_things(self, fid: str, st: dict[str, Any]) -> None:
        if not self.things_due(st):
            return
        if self.cfg.summary_enabled and not st.get("summarized") and st.get("summary_attempts", 0) < 1:
            return
        st["things_attempts"] = st.get("things_attempts", 0) + 1
        target = st["target"]
        folder_name = os.path.basename(target)
        qdir = os.path.join(self.cfg.queue_dir, fid)
        minutes = round(st.get("duration_s", 0) / 60)
        lang = read_json(os.path.join(qdir, "audio.json"), {}).get("language") or "?"
        lines: list[str] = []
        if self.cfg.things_web_url_prefix and self.cfg.things_web_url_root:
            rel = "/" + os.path.relpath(target, self.cfg.things_web_url_root)
            lines.append(f"Web: {self.cfg.things_web_url_prefix}{urllib.parse.quote(rel)}")
        lines.append(f"Folder: file://{urllib.parse.quote(target)}")
        lines.append(f"Duration: {minutes} min, Language: {lang}")
        short = extract_short_summary(os.path.join(qdir, "summary.md"), language=self.cfg.summary_language)
        if short:
            lines.extend(["", short])
        url = "things:///add?" + urllib.parse.urlencode(
            {"title": f"Plaud: {folder_name}", "notes": "\n".join(lines)},
            quote_via=urllib.parse.quote,
        )
        self.run_cmd(["/usr/bin/open", "-g", url], timeout=30)
        st["notified"] = True
        st.pop("things_error", None)
        self.log(f"{fid}: created Things task")

    def process_recording(self, fid: str, st: dict[str, Any]) -> str:
        qdir = os.path.join(self.cfg.queue_dir, fid)
        os.makedirs(qdir, exist_ok=True)
        audio = os.path.join(qdir, "audio.ogg")

        if not st.get("downloaded"):
            info = self.details(fid)
            if info.get("audio") != "available":
                return "audio not available yet"
            self.download(fid, audio)
            duration = self.probe_duration(audio)
            expected = parse_duration(info.get("duration"))
            if duration <= 0 or (expected is not None and abs(duration - expected) > max(3, expected * 0.02)):
                os.replace(audio, audio + ".corrupt")
                raise RuntimeError(f"Duration mismatch (file {duration:.0f}s, Plaud {expected}s)")
            st.update(downloaded=True, details=info, duration_s=round(duration, 1), sha256=sha256_file(audio))
            self.log(f"{fid}: downloaded ({duration:.0f}s)")

        if self.cfg.transcription_enabled and not st.get("transcribed"):
            t0 = time.time()
            self.transcribe(qdir)
            st.update(transcribed=True, whisper_s=round(time.time() - t0))
            self.log(f"{fid}: transcribed in {st['whisper_s']}s")

        if not st.get("archived"):
            if not self.target_available():
                return "waiting for target volume"
            target = st.get("target") or self.target_folder(fid, st["details"])
            st["target"] = target
            os.makedirs(target, exist_ok=True)
            copy_atomic(audio, os.path.join(target, "recording.ogg"))
            if self.cfg.transcription_enabled:
                for src_name, dst_name in (
                    ("audio.txt", "transcript.txt"),
                    ("audio.srt", "transcript.srt"),
                    ("audio.json", "transcript.json"),
                ):
                    copy_atomic(os.path.join(qdir, src_name), os.path.join(target, dst_name))
            if sha256_file(os.path.join(target, "recording.ogg")) != st["sha256"]:
                raise RuntimeError("SHA-256 mismatch in target directory")
            info = st["details"]
            write_json(os.path.join(target, "meta.json"), {
                "id": fid,
                "name": info.get("name"),
                "created_at_utc": info.get("created_at"),
                "duration_s": st["duration_s"],
                "device_serial": info.get("serial_number"),
                "sha256": st["sha256"],
                "whisper_model": os.path.basename(self.cfg.whisper_model) if self.cfg.transcription_enabled else None,
                "vad_model": os.path.basename(self.cfg.vad_model) if (self.cfg.transcription_enabled and self.cfg.vad_model) else None,
                "language": read_json(os.path.join(qdir, "audio.json"), {}).get("language") or self.cfg.language,
                "processed_at": dt.datetime.now().isoformat(timespec="seconds"),
            })
            st["archived"] = True
            self.log(f"{fid}: archived to {target}")

        if self.cfg.openplod_inbox and not st.get("openplod"):
            os.makedirs(self.cfg.openplod_inbox, exist_ok=True)
            copy_dst = os.path.join(self.cfg.openplod_inbox, os.path.basename(st["target"]) + ".ogg")
            copy_atomic(audio, copy_dst)
            recorded_ts = dt.datetime.fromisoformat(st["details"]["created_at"]).replace(tzinfo=dt.timezone.utc).timestamp()
            # OpenPlod's folder watcher ignores renames from *.part; a delayed utime triggers import reliably.
            time.sleep(2)
            os.utime(copy_dst, (recorded_ts, recorded_ts))
            st["openplod"] = True
            self.log(f"{fid}: delivered copy to OpenPlod inbox")

        if (
            self.cfg.denoise_enabled
            and st.get("archived")
            and not st.get("denoised")
            and st.get("denoise_attempts", 0) < self.cfg.max_denoise_attempts
            and self.target_available()
        ):
            st["denoise_attempts"] = st.get("denoise_attempts", 0) + 1
            try:
                copy_atomic(self.denoise(qdir), os.path.join(st["target"], "recording-clean.m4a"))
                st["denoised"] = True
                st.pop("denoise_error", None)
                self.log(f"{fid}: saved denoised listening copy")
            except Exception as e:
                st["denoise_error"] = str(e)[:300]
                self.log(f"{fid}: denoise failed ({st['denoise_attempts']}): {e}")

        if (
            self.cfg.summary_enabled
            and self.cfg.transcription_enabled
            and not st.get("summarized")
            and st.get("summary_attempts", 0) < self.cfg.max_summary_attempts
        ):
            st["summary_attempts"] = st.get("summary_attempts", 0) + 1
            try:
                with open(os.path.join(qdir, "audio.txt"), encoding="utf-8") as f:
                    transcript = f.read().strip()
                if len(transcript) < 200:
                    st.update(summarized=True, summary_note="Transcript too short for summary")
                else:
                    local_summary = os.path.join(qdir, "summary.md")
                    with open(local_summary, "w", encoding="utf-8") as f:
                        f.write(self.summarize(transcript))
                    if not self.target_available():
                        return "summary waiting for target volume"
                    copy_atomic(local_summary, os.path.join(st["target"], "summary.md"))
                    st["summarized"] = True
                    self.log(f"{fid}: summarized locally")
                st.pop("summary_error", None)
            except Exception as e:
                st["summary_error"] = str(e)[:300]
                self.log(f"{fid}: summary failed ({st['summary_attempts']}): {e}")
                return "ok, summary pending"

        return "ok"

    def run(self) -> int:
        os.makedirs(self.cfg.queue_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.cfg.log_path), exist_ok=True)
        if not self.acquire_lock():
            print("already running")
            return 0
        state: dict[str, Any] = read_json(self.cfg.state_path, {})
        prev_status: dict[str, Any] = read_json(self.cfg.status_path, {})
        errors: list[str] = []
        pending: list[str] = []
        try:
            for fid in self.list_ids():
                st = state.setdefault(fid, {})
                already_done = (
                    st.get("archived")
                    and (st.get("openplod") or not self.cfg.openplod_inbox)
                    and (
                        st.get("summarized")
                        or not (self.cfg.summary_enabled and self.cfg.transcription_enabled)
                        or st.get("summary_attempts", 0) >= self.cfg.max_summary_attempts
                    )
                    and (
                        st.get("denoised")
                        or not self.cfg.denoise_enabled
                        or st.get("denoise_attempts", 0) >= self.cfg.max_denoise_attempts
                    )
                    and not self.things_due(st)
                )
                if already_done:
                    continue
                try:
                    outcome = self.process_recording(fid, st)
                    if outcome != "ok":
                        pending.append(f"{fid}: {outcome}")
                    try:
                        self.notify_things(fid, st)
                    except Exception as e:
                        st["things_error"] = str(e)[:300]
                        self.log(f"{fid}: Things notification failed ({st.get('things_attempts')}): {e}")
                except AuthError:
                    raise
                except Exception as e:
                    st["last_error"] = str(e)[:300]
                    errors.append(f"{fid}: {e}")
                    self.log(f"{fid}: ERROR {e}")
                finally:
                    write_json(self.cfg.state_path, state)
        except AuthError as e:
            errors.append(str(e))
            self.log(f"ERROR {e}")
        except Exception as e:
            errors.append(f"Run aborted: {e}")
            self.log(f"ERROR Run aborted: {e}")
        finally:
            for st in state.values():
                folder_label = os.path.basename(st.get("target", "?"))
                if (
                    self.cfg.summary_enabled
                    and self.cfg.transcription_enabled
                    and st.get("archived")
                    and not st.get("summarized")
                    and st.get("summary_attempts", 0) >= self.cfg.max_summary_attempts
                ):
                    errors.append(f"Summary missing: {folder_label} ({st.get('summary_error', 'unknown')[:120]})")
                if (
                    self.cfg.denoise_enabled
                    and st.get("archived")
                    and not st.get("denoised")
                    and st.get("denoise_attempts", 0) >= self.cfg.max_denoise_attempts
                ):
                    errors.append(f"Denoised copy missing: {folder_label} ({st.get('denoise_error', 'unknown')[:120]})")
                if (
                    self.cfg.things_enabled
                    and not st.get("notified")
                    and st.get("things_attempts", 0) >= self.cfg.things_max_attempts
                ):
                    errors.append(f"Things task missing: {folder_label} ({st.get('things_error', 'unknown')[:120]})")

            archived_total = sum(1 for s in state.values() if s.get("archived"))
            status = {
                "last_run": dt.datetime.now().isoformat(timespec="seconds"),
                "ok": not errors,
                "archived_total": archived_total,
                "pending_count": len(state) - archived_total,
                "pending": pending,
                "errors": errors,
                "target_available": self.target_available(),
            }
            write_json(self.cfg.status_path, status)
            if errors and errors != prev_status.get("errors"):
                self.notify_error(errors[0])
            shutil.rmtree(self.cfg.lock_dir, ignore_errors=True)
        return 1 if errors else 0


def main() -> int:
    config_path = sys.argv[1] if len(sys.argv) > 1 else None
    cfg = Config.load(config_path)
    return PlaudSync(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
