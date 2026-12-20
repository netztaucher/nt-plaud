#!/usr/bin/env python3
# Test:     ja - test_plaud_archive.py (offline, laeuft in CI); Probelauf --dry-run am echten Bestand 2026-12-20 · Verweis folgt mit dem PR
# Rueckweg: nein - --undo ist nur im Test gelaufen, noch nicht am echten Bestand · Verweis folgt mit dem PR
"""nt-plaud archive: mirror OpenPlod's collections into the archive folder.

OpenPlod is where recordings are sorted into (nested) collections. This script keeps
the archive folder (for example a Nextcloud sync folder) in the same shape:

    <target>/<Collection>/<Subcollection>/<recording folder>/   recordings in a collection
    <target>/<YYYY>/<recording folder>/                         recordings in no collection

Every recording folder holds all files of that recording plus one machine-readable
descriptor that says what the folder is and what each file in it is.

Core guarantees:
- Never changes OpenPlod's data: GET requests only, plus (optional, `export_documents`) one POST that
  asks OpenPlod to run its own Markdown export for documents.
- Never deletes or overwrites a file it did not write itself. Derived files (descriptor,
  OpenPlod summary and transcript) are rewritten only when their content changes.
- Every folder move is written to a local journal, so a run can be undone (--undo).
- Atomic writes (*.part + fsync + os.replace), same as plaud_sync.py.
- Shares plaud_sync.py's lock, and keeps its state.json pointing at moved folders.
- Zero third-party Python dependencies (pure standard library, Python 3.10+).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

SCHEMA = "nt-plaud/recording/1"
MARKER = ".nt-plaud-collection.json"
JOURNAL = "archive-journal.jsonl"

# Files written by plaud_sync.py (English and German builds) and what they are.
KNOWN_ROLES = {
    "audio.ogg": "audio", "aufnahme.ogg": "audio",
    "audio-clear.m4a": "audio-denoised", "aufnahme-klar.m4a": "audio-denoised",
    "transcript.json": "transcript-segments", "transkript.json": "transcript-segments",
    "transcript.srt": "transcript-subtitles", "transkript.srt": "transcript-subtitles",
    "transcript.txt": "transcript-text", "transkript.txt": "transcript-text",
    "summary.md": "summary", "zusammenfassung.md": "summary",
    "meta.json": "plaud-meta",
}
AUDIO_ROLES = ("audio",)
AUDIO_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".opus", ".webm", ".aac", ".flac", ".audio")


def default_base_dir() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/nt-plaud")
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(xdg, "nt-plaud")


def _expand(path: str) -> str:
    return os.path.expanduser(path) if path else ""


@dataclass
class ArchiveConfig:
    base_dir: str = field(default_factory=default_base_dir)
    target_dir: str = ""
    require_mount: str = ""
    api_base: str = "http://127.0.0.1:3487"
    token_file: str = "~/Library/Application Support/com.openplod.vault/pairing-token"
    descriptor_name: str = "recording.json"
    summary_name: str = "openplod-summary.md"
    transcript_name: str = "openplod-transcript.md"
    audio_stem: str = "audio"
    copy_audio: bool = True
    plaud_sync_state: str = ""
    export_documents: bool = False

    def __post_init__(self) -> None:
        for name in ("base_dir", "target_dir", "require_mount", "token_file", "plaud_sync_state"):
            setattr(self, name, _expand(getattr(self, name)))

    @property
    def lock_dir(self) -> str:
        return os.path.join(self.base_dir, "lock")

    @property
    def journal_file(self) -> str:
        return os.path.join(self.base_dir, JOURNAL)

    @property
    def status_file(self) -> str:
        return os.path.join(self.base_dir, "archive-status.json")

    @classmethod
    def load(cls, path: str) -> "ArchiveConfig":
        raw = read_json(path, None)
        if not isinstance(raw, dict):
            raise SystemExit(f"Config not found or not valid JSON: {path}")
        block = raw.get("archive") or {}
        files = block.get("files") or {}
        openplod = block.get("openplod") or {}
        base = raw.get("base_dir") or default_base_dir()
        return cls(
            base_dir=base,
            target_dir=block.get("target_dir") or raw.get("target_dir") or "",
            require_mount=block.get("require_mount") or raw.get("require_mount") or "",
            api_base=(openplod.get("api_base") or "http://127.0.0.1:3487").rstrip("/"),
            token_file=openplod.get("token_file") or cls.token_file,
            descriptor_name=files.get("descriptor") or cls.descriptor_name,
            summary_name=files.get("summary") or cls.summary_name,
            transcript_name=files.get("transcript") or cls.transcript_name,
            audio_stem=files.get("audio_stem") or cls.audio_stem,
            copy_audio=bool(block.get("copy_audio", True)),
            plaud_sync_state=block.get("plaud_sync_state") or "",
            export_documents=bool(openplod.get("export_documents", False)),
        )


def read_json(path: str, default: Any) -> Any:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_atomic(path: str, data: bytes) -> None:
    part = path + ".part"
    with open(part, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(part, path)


def json_bytes(data: Any) -> bytes:
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


RESERVED = re.compile(r"^(con|prn|aux|nul|com\d|lpt\d)$", re.I)


def safe_segment(value: str, fallback: str = "Untitled") -> str:
    """A portable folder name: no separators, control or Windows-reserved characters."""
    name = re.sub(r'[\x00-\x1f\x7f<>:"/\\|?*]', "-", value or "")
    name = re.sub(r"\s+", " ", name).strip().rstrip(". ")
    name = name[:120].strip()
    if not name or name in (".", "..") or RESERVED.match(name):
        name = f"{name}_" if name and name not in (".", "..") else fallback
    return "_" + name if name.startswith(".") else name


def recording_folder_name(recorded_at: str | None, title: str | None) -> str:
    """`YYYY-MM-DD_HHMM[_slug]` in local time, the naming plaud_sync.py uses."""
    try:
        moment = dt.datetime.fromisoformat((recorded_at or "").replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.timezone.utc)
        moment = moment.astimezone()
    except ValueError:
        moment = dt.datetime.now().astimezone()
    name = f"{moment:%Y-%m-%d_%H%M}"
    stem = os.path.splitext(title or "")[0]
    if stem and not re.fullmatch(r"[\d\-_: ]+", stem):
        slug = re.sub(r"[^0-9A-Za-zÄÖÜäöüß]+", "-", stem).strip("-")[:60]
        if slug:
            name += "_" + slug
    return name


def year_of(recorded_at: str | None) -> str:
    try:
        moment = dt.datetime.fromisoformat((recorded_at or "").replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.timezone.utc)
        return f"{moment.astimezone():%Y}"
    except ValueError:
        return f"{dt.datetime.now():%Y}"


def collection_paths(collections: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Collection id -> folder segments from the root. Cycles and unknown parents end the walk."""
    by_id = {c["id"]: c for c in collections}
    paths: dict[str, list[str]] = {}
    for cid in by_id:
        segments, seen, current = [], set(), cid
        while current in by_id and current not in seen:
            seen.add(current)
            segments.append(safe_segment(by_id[current].get("name", ""), "Collection"))
            current = by_id[current].get("parentId")
        paths[cid] = list(reversed(segments))
    return paths


def summary_markdown(title: str, recording: dict[str, Any], transcript: dict[str, Any]) -> str:
    summary = transcript.get("summary") or {}
    lines = [f"# {title}", ""]
    if recording.get("recordedAt"):
        lines += [f"- Recorded: {recording['recordedAt']}"]
    if transcript.get("analyzedAt"):
        lines += [f"- Analyzed: {transcript['analyzedAt']}"]
    lines += ["", summary.get("overview", "").strip(), ""]
    for heading, key in (("Key points", "keyPoints"), ("Participants", "participants"), ("Topics", "topics")):
        items = [str(item).strip() for item in summary.get(key) or [] if str(item).strip()]
        if items:
            lines += [f"## {heading}", "", *[f"- {item}" for item in items], ""]
    tasks = transcript.get("extractedTasks") or []
    if tasks:
        lines += ["## Tasks", ""]
        for task in tasks:
            extras = [f"{label}: {task[key]}" for label, key in (("assignee", "assignee"), ("priority", "priority"), ("due", "dueDate")) if task.get(key)]
            lines += [f"- **{task.get('title', '').strip()}**" + (f" ({', '.join(extras)})" if extras else "")]
            if task.get("description"):
                lines += [f"  - {task['description'].strip()}"]
            if task.get("context"):
                lines += [f"  - Evidence: \"{task['context'].strip()}\""]
        lines += [""]
    return "\n".join(lines).rstrip("\n") + "\n"


def transcript_markdown(title: str, transcript: dict[str, Any]) -> str:
    text = (transcript.get("fullText") or "").strip()
    return f"# {title}\n\n{text}\n"


class OpenPlod:
    """Read-only client for the local OpenPlod API."""

    def __init__(self, cfg: ArchiveConfig, opener: Callable[..., Any] = urllib.request.urlopen) -> None:
        self.cfg, self.opener = cfg, opener

    def _token(self) -> str:
        with open(self.cfg.token_file, encoding="utf-8") as f:
            return f.read().strip()

    def _request(self, path: str) -> Any:
        request = urllib.request.Request(self.cfg.api_base + path, headers={"X-OpenPlod-Token": self._token()})
        return self.opener(request, timeout=120)

    def get(self, path: str) -> Any:
        with self._request(path) as response:
            body = json.loads(response.read().decode("utf-8"))
        if not body.get("success"):
            raise RuntimeError(f"OpenPlod answered an error for {path.split('?')[0]}")
        return body

    def collections(self) -> list[dict[str, Any]]:
        return self.get("/api/v1/collections")["data"]

    def recordings(self) -> list[dict[str, Any]]:
        rows, offset = [], 0
        while True:
            page = self.get(f"/api/recordings?limit=100&offset={offset}")
            rows += page["data"]
            if not page.get("pagination", {}).get("hasMore"):
                return rows
            offset += 100

    def recording(self, rid: str) -> dict[str, Any]:
        return self.get(f"/api/recordings/{urllib.parse.quote(rid)}")["data"]

    def export_documents(self, dry_run: bool = False) -> dict[str, int]:
        """Ask OpenPlod to run its own managed Markdown export (documents and their folders)."""
        data = json.dumps({"dryRun": True} if dry_run else {"confirm": True}).encode("utf-8")
        request = urllib.request.Request(self.cfg.api_base + "/api/v1/exports/markdown", data=data, method="POST",
                                         headers={"X-OpenPlod-Token": self._token(), "Content-Type": "application/json"})
        with self.opener(request, timeout=300) as response:
            body = json.loads(response.read().decode("utf-8"))
        if not body.get("success"):
            raise RuntimeError("OpenPlod could not run its Markdown export")
        return {key: int(value) for key, value in (body.get("data", {}).get("counts") or {}).items()}

    def download_audio(self, rid: str, destination: str) -> None:
        part = destination + ".part"
        with self._request(f"/api/recordings/{urllib.parse.quote(rid)}/audio") as response, open(part, "wb") as f:
            shutil.copyfileobj(response, f, 1 << 20)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part, destination)


@dataclass
class Report:
    actions: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def add(self, op: str, **details: Any) -> None:
        self.actions.append({"op": op, **details})
        self.counts[op] = self.counts.get(op, 0) + 1


class Archive:
    def __init__(self, cfg: ArchiveConfig, api: OpenPlod, dry_run: bool = False, log: Callable[[str], None] = print) -> None:
        self.cfg, self.api, self.dry_run, self.log = cfg, api, dry_run, log
        self.root = cfg.target_dir
        self.run_id = f"{time.strftime('%Y%m%dT%H%M%S')}-{os.getpid()}"
        self.report = Report()
        self.state_moves: dict[str, str] = {}
        self.leftovers: list[str] = []

    # ---- helpers -------------------------------------------------------------------------
    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.root).replace(os.sep, "/")

    def journal(self, entry: dict[str, Any]) -> None:
        if self.dry_run:
            return
        line = json.dumps({"run": self.run_id, "at": dt.datetime.now(dt.timezone.utc).isoformat(), **entry}, ensure_ascii=False)
        with open(self.cfg.journal_file, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
            os.fsync(f.fileno())

    def ensure_dir(self, path: str) -> None:
        if os.path.isdir(path):
            return
        missing, current = [], path
        while current != self.root and not os.path.isdir(current):
            missing.append(current)
            current = os.path.dirname(current)
        for directory in reversed(missing):
            self.report.add("mkdir", path=self.rel(directory))
            if not self.dry_run:
                self.journal({"op": "mkdir", "path": self.rel(directory)})
                os.mkdir(directory)

    def move(self, source: str, destination: str, what: str, ident: str) -> str:
        """Move a folder. Never onto an existing path: a taken name gets a short id suffix."""
        if os.path.exists(destination):
            destination = f"{destination}_{ident[:6]}"
        if os.path.exists(destination):
            self.report.problems.append(f"destination taken, left in place: {self.rel(source)}")
            return source
        self.report.add(f"move-{what}", source=self.rel(source), destination=self.rel(destination))
        if self.dry_run:
            return destination
        self.ensure_dir(os.path.dirname(destination))
        self.journal({"op": "move", "from": self.rel(source), "to": self.rel(destination), "id": ident})
        os.rename(source, destination)
        self.state_moves[source] = destination
        return destination

    def write_if_changed(self, path: str, data: bytes, role: str) -> None:
        try:
            with open(path, "rb") as f:
                if f.read() == data:
                    return
            op = "update-" + role
        except FileNotFoundError:
            op = "write-" + role
        self.report.add(op, path=self.rel(path))
        if not self.dry_run:
            write_atomic(path, data)

    # ---- scanning ------------------------------------------------------------------------
    def scan(self) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
        """Index the archive: recording folders by OpenPlod id and by audio sha256, collection folders by id."""
        by_id: dict[str, str] = {}
        by_sha: dict[str, str] = {}
        markers: dict[str, str] = {}
        for directory, subdirs, files in os.walk(self.root):
            subdirs[:] = [name for name in subdirs if not name.startswith(".")]
            if MARKER in files:
                cid = read_json(os.path.join(directory, MARKER), {}).get("collectionId")
                if cid:
                    markers[cid] = directory
            descriptor = read_json(os.path.join(directory, self.cfg.descriptor_name), None) if self.cfg.descriptor_name in files else None
            meta = read_json(os.path.join(directory, "meta.json"), None) if "meta.json" in files else None
            if isinstance(descriptor, dict) and descriptor.get("schema") == SCHEMA:
                rid = (descriptor.get("recording") or {}).get("openplodId")
                if rid:
                    by_id[rid] = directory
                    subdirs[:] = []
            if isinstance(meta, dict) and meta.get("sha256"):
                by_sha.setdefault(meta["sha256"], directory)
                subdirs[:] = []
        return by_id, by_sha, markers

    # ---- collections ---------------------------------------------------------------------
    def sync_collections(self, collections: list[dict[str, Any]], markers: dict[str, str]) -> dict[str, list[str]]:
        paths = collection_paths(collections)
        names = {c["id"]: c.get("name", "") for c in collections}
        # Parents first, so a renamed parent carries its children along.
        for cid in sorted(paths, key=lambda key: len(paths[key])):
            wanted = os.path.join(self.root, *paths[cid])
            current = markers.get(cid)
            if current and os.path.isdir(current) and os.path.normpath(current) != os.path.normpath(wanted) and not os.path.exists(wanted):
                moved = self.move(current, wanted, "collection", cid)
                for other, path in list(markers.items()):
                    if path == current or path.startswith(current + os.sep):
                        markers[other] = moved + path[len(current):]
            elif current and os.path.isdir(current) and os.path.normpath(current) != os.path.normpath(wanted):
                # The wanted name is taken: recordings move one by one, the old folder is cleared afterwards.
                self.leftovers.append(current)
            self.ensure_dir(wanted)
            self.write_if_changed(os.path.join(wanted, MARKER), json_bytes({"collectionId": cid, "name": names[cid]}), "collection-marker")
            markers[cid] = wanted
        return paths

    def retire_collections(self, live: set[str], markers: dict[str, str]) -> None:
        """A collection deleted in OpenPlod: drop its marker; remove the folder only if nothing else is in it."""
        stale = [(cid, directory) for cid, directory in markers.items() if cid not in live] + [("", directory) for directory in self.leftovers]
        for cid, directory in sorted(stale, key=lambda item: -len(item[1])):
            if not os.path.isdir(directory) or not os.path.exists(os.path.join(directory, MARKER)):
                continue
            rest = [name for name in os.listdir(directory) if name not in (MARKER, ".DS_Store")]
            self.report.add("retire-collection", path=self.rel(directory), emptied=not rest)
            if self.dry_run:
                continue
            self.journal({"op": "retire-collection", "path": self.rel(directory), "id": cid})
            os.remove(os.path.join(directory, MARKER))
            if not rest:
                shutil.rmtree(directory)

    # ---- recordings ----------------------------------------------------------------------
    def describe_files(self, folder: str, generated: dict[str, str], listing: list[str] | None = None) -> list[dict[str, Any]]:
        names = listing if listing is not None else sorted(os.listdir(folder)) if os.path.isdir(folder) else []
        entries = []
        for name in sorted(set(names) | set(generated)):
            if name.startswith(".") or name.endswith(".part") or name == self.cfg.descriptor_name:
                continue
            path = os.path.join(folder, name)
            role = generated.get(name) or KNOWN_ROLES.get(name) or "other"
            entry: dict[str, Any] = {"name": name, "role": role, "source": "openplod" if name in generated else "plaud-sync" if name in KNOWN_ROLES else "unknown",
                                     "mediaType": mimetypes.guess_type(name)[0] or "application/octet-stream"}
            if os.path.isfile(path):
                # No modification time here: sync clients touch it, and the descriptor must not change on every run.
                entry["bytes"] = os.path.getsize(path)
            entries.append(entry)
        return entries

    def sync_recording(self, row: dict[str, Any], paths: dict[str, list[str]], by_id: dict[str, str], by_sha: dict[str, str]) -> None:
        rid = row["id"]
        memberships = sorted((paths[cid] for cid in row.get("collectionIds") or [] if cid in paths), key=lambda segments: "/".join(segments))
        parent = os.path.join(self.root, *memberships[0]) if memberships else os.path.join(self.root, year_of(row.get("recordedAt")))
        current = by_id.get(rid) or by_sha.get(row.get("fingerprint") or "")
        existed = bool(current and os.path.isdir(current))
        if existed and not memberships:
            # Already filed under a year: stay there, whatever the recording's own date says.
            holder = os.path.dirname(current)
            if re.fullmatch(r"\d{4}", os.path.basename(holder)) and os.path.normpath(os.path.dirname(holder)) == os.path.normpath(self.root):
                parent = holder
        if existed:
            folder = current
            if os.path.normpath(os.path.dirname(current)) != os.path.normpath(parent):
                folder = self.move(current, os.path.join(parent, os.path.basename(current)), "recording", rid)
        else:
            folder = os.path.join(parent, recording_folder_name(row.get("recordedAt"), row.get("originalFilename")))
            if os.path.exists(folder):
                folder += "_" + rid[:6]
            self.ensure_dir(folder)
            self.report.add("new-recording-folder", path=self.rel(folder))

        detail = self.api.recording(rid)
        transcript = detail.get("transcript") or {}
        title = os.path.splitext(row.get("originalFilename") or rid)[0]
        generated: dict[str, str] = {}
        # In a dry run a planned move has not happened, so the folder's files are still at the old place.
        on_disk = folder if os.path.isdir(folder) else current if existed else folder
        listing = sorted(os.listdir(on_disk)) if os.path.isdir(on_disk) else []

        # An audio file this script copied earlier: `<stem>.<audio extension>`, never the descriptor.
        copied = [name for name in listing if name != self.cfg.descriptor_name and name.startswith(self.cfg.audio_stem + ".")
                  and os.path.splitext(name)[1].lower() in AUDIO_EXTENSIONS and KNOWN_ROLES.get(name) not in AUDIO_ROLES]
        has_audio = bool(copied) or any(KNOWN_ROLES.get(name) in AUDIO_ROLES for name in listing)
        if not has_audio and self.cfg.copy_audio:
            extension = os.path.splitext(row.get("originalFilename") or row.get("filePath") or "")[1].lower() or ".audio"
            audio_name = self.cfg.audio_stem + extension
            generated[audio_name] = "audio"
            self.report.add("copy-audio", path=self.rel(os.path.join(folder, audio_name)), bytes=row.get("fileSizeBytes"))
            if not self.dry_run:
                self.api.download_audio(rid, os.path.join(folder, audio_name))
                if row.get("fingerprint") and sha256_file(os.path.join(folder, audio_name)) != row["fingerprint"]:
                    self.report.problems.append(f"audio checksum differs from OpenPlod: {self.rel(folder)}")
        for name in copied:
            generated[name] = "audio"

        if (transcript.get("fullText") or "").strip():
            generated[self.cfg.transcript_name] = "openplod-transcript"
            self.write_if_changed(os.path.join(folder, self.cfg.transcript_name), transcript_markdown(title, transcript).encode("utf-8"), "transcript")
        if transcript.get("summary"):
            generated[self.cfg.summary_name] = "openplod-summary"
            self.write_if_changed(os.path.join(folder, self.cfg.summary_name), summary_markdown(title, row, transcript).encode("utf-8"), "summary")

        descriptor = {
            "schema": SCHEMA,
            "recording": {
                "openplodId": rid, "title": title, "recordedAt": row.get("recordedAt"), "durationSeconds": row.get("durationSeconds"),
                "type": row.get("recordingType"), "tags": row.get("tags") or [], "audioSha256": row.get("fingerprint"),
                "source": {"provider": row.get("sourceProvider"), "transport": row.get("sourceTransport"), "recordingId": row.get("sourceRecordingId")},
            },
            "collections": [{"id": cid, "path": paths[cid]} for cid in row.get("collectionIds") or [] if cid in paths],
            "location": self.rel(folder),
            "transcript": {"versionId": transcript.get("currentVersionId"), "origin": transcript.get("origin"), "wordCount": transcript.get("wordCount"),
                           "speakerCount": transcript.get("speakerCount")} if transcript else None,
            "analysis": {"analyzedAt": transcript.get("analyzedAt"), "summary": transcript.get("summary"), "tasks": transcript.get("extractedTasks") or []}
            if transcript.get("summary") else None,
            "files": self.describe_files(on_disk if self.dry_run else folder, generated, listing if self.dry_run else None),
        }
        self.write_if_changed(os.path.join(folder, self.cfg.descriptor_name), json_bytes(descriptor), "descriptor")

    # ---- plaud_sync state ----------------------------------------------------------------
    def update_sync_state(self) -> None:
        """plaud_sync.py remembers each recording's folder; keep that pointing at the new place."""
        if not self.cfg.plaud_sync_state or not self.state_moves or self.dry_run:
            return
        state = read_json(self.cfg.plaud_sync_state, None)
        if not isinstance(state, dict):
            return
        changed = 0
        for entry in state.values():
            if not isinstance(entry, dict):
                continue
            for key in ("target", "ziel"):
                path = entry.get(key)
                for source, destination in self.state_moves.items():
                    if isinstance(path, str) and (path == source or path.startswith(source + os.sep)):
                        entry[key] = destination + path[len(source):]
                        changed += 1
        if changed:
            shutil.copy2(self.cfg.plaud_sync_state, f"{self.cfg.plaud_sync_state}.bak-archive-{self.run_id}")
            write_atomic(self.cfg.plaud_sync_state, json_bytes(state))
            self.report.add("update-sync-state", entries=changed)

    # ---- documents -----------------------------------------------------------------------
    def export_documents(self) -> None:
        """Documents live in their own folders in OpenPlod; its managed Markdown export mirrors them."""
        if not self.cfg.export_documents:
            return
        try:
            counts = self.api.export_documents(self.dry_run)
        except (OSError, RuntimeError, urllib.error.URLError, ValueError) as error:
            self.report.problems.append(f"document export failed: {type(error).__name__}")
            return
        for action in ("created", "updated", "moved", "orphaned"):
            if counts.get(action):
                self.report.counts[f"documents-{action}"] = counts[action]
        if counts.get("conflict"):
            self.report.problems.append(f"{counts['conflict']} exported document(s) were changed outside OpenPlod and were left alone")

    # ---- run -----------------------------------------------------------------------------
    def run(self) -> Report:
        by_id, by_sha, markers = self.scan()
        collections = self.api.collections()
        paths = self.sync_collections(collections, markers)
        rows = [row for row in self.api.recordings() if row.get("retentionState", "active") == "active" and row.get("status") == "complete"]
        if not self.dry_run:
            by_id, by_sha, markers = self.scan()
        for row in sorted(rows, key=lambda item: item.get("recordedAt") or ""):
            try:
                self.sync_recording(row, paths, by_id, by_sha)
            except (OSError, RuntimeError, urllib.error.URLError, ValueError) as error:
                self.report.problems.append(f"recording {row['id'][:8]}: {type(error).__name__}")
        self.retire_collections({c["id"] for c in collections}, markers)
        self.update_sync_state()
        self.export_documents()
        self.report.counts["recordings"] = len(rows)
        self.report.counts["collections"] = len(collections)
        return self.report


def undo(cfg: ArchiveConfig, run_id: str | None, log: Callable[[str], None] = print) -> int:
    """Reverse the folder moves of one run (default: the last one), newest first. Written files stay."""
    journal = cfg.journal_file
    entries = []
    try:
        with open(journal, encoding="utf-8") as f:
            entries = [json.loads(line) for line in f if line.strip()]
    except OSError:
        log("No journal found; nothing to undo.")
        return 1
    runs = [entry["run"] for entry in entries if entry.get("op") == "move"]
    if not runs:
        log("The journal holds no moves.")
        return 1
    run_id = run_id or runs[-1]
    moves = [entry for entry in entries if entry.get("run") == run_id and entry.get("op") == "move"]
    failed, state_moves = 0, {}
    for entry in reversed(moves):
        source, destination = os.path.join(cfg.target_dir, entry["to"]), os.path.join(cfg.target_dir, entry["from"])
        if not os.path.isdir(source) or os.path.exists(destination):
            log(f"skipped (moved again or name taken): {entry['to']}")
            failed += 1
            continue
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        os.rename(source, destination)
        state_moves[source] = destination
        with open(journal, "a", encoding="utf-8") as f:
            f.write(json.dumps({"run": f"undo-{run_id}", "at": dt.datetime.now(dt.timezone.utc).isoformat(), "op": "undo-move", "from": entry["to"], "to": entry["from"]}, ensure_ascii=False) + "\n")
    helper = Archive(cfg, OpenPlod(cfg), log=log)
    helper.run_id, helper.state_moves = f"undo-{run_id}", state_moves
    helper.update_sync_state()
    log(f"Undid {len(moves) - failed} of {len(moves)} moves of run {run_id}.")
    return 1 if failed else 0


def acquire_lock(lock_dir: str) -> bool:
    """The same lock plaud_sync.py takes, so the two never touch the archive at once."""
    try:
        os.mkdir(lock_dir)
    except FileExistsError:
        pid = read_json(os.path.join(lock_dir, "pid.json"), {}).get("pid")
        try:
            if pid:
                os.kill(pid, 0)
                return False
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
        if time.time() - os.path.getmtime(lock_dir) < 60 and not pid:
            return False
        shutil.rmtree(lock_dir, ignore_errors=True)
        os.mkdir(lock_dir)
    write_atomic(os.path.join(lock_dir, "pid.json"), json_bytes({"pid": os.getpid()}))
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mirror OpenPlod's collections into the archive folder.")
    parser.add_argument("--config", default=os.path.join(default_base_dir(), "config.json"))
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    parser.add_argument("--undo", nargs="?", const="", metavar="RUN", help="reverse the folder moves of a run (default: the last one)")
    parser.add_argument("--verbose", action="store_true", help="list every action, not only the counts")
    args = parser.parse_args(argv)
    cfg = ArchiveConfig.load(args.config)
    if not cfg.target_dir or not os.path.isdir(cfg.target_dir):
        print(f"Archive folder missing: {cfg.target_dir or '(not configured)'}")
        return 2
    if cfg.require_mount and not os.path.ismount(cfg.require_mount):
        print(f"Required volume is not mounted: {cfg.require_mount}")
        return 2
    os.makedirs(cfg.base_dir, exist_ok=True)
    locked = args.dry_run or acquire_lock(cfg.lock_dir)
    if not locked:
        print("plaud_sync or another archive run is active; trying again next time.")
        return 0
    try:
        if args.undo is not None:
            return undo(cfg, args.undo or None)
        report = Archive(cfg, OpenPlod(cfg), dry_run=args.dry_run).run()
        if args.verbose or args.dry_run:
            for action in report.actions:
                details = " ".join(f"{key}={value}" for key, value in action.items() if key != "op")
                print(f"{action['op']}: {details}")
        print(("DRY RUN, nothing written. " if args.dry_run else "") + "Counts: " + json.dumps(report.counts, ensure_ascii=False, sort_keys=True))
        for problem in report.problems:
            print("PROBLEM: " + problem)
        if not args.dry_run:
            write_atomic(cfg.status_file, json_bytes({"finishedAt": dt.datetime.now(dt.timezone.utc).isoformat(), "counts": report.counts, "problems": report.problems}))
        return 1 if report.problems else 0
    finally:
        if not args.dry_run:
            shutil.rmtree(cfg.lock_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
