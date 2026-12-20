#!/usr/bin/env python3
"""Offline unit tests for the nt-plaud archive (no network, no OpenPlod, temp folders only)."""

import json
import os
import tempfile
import unittest

import plaud_archive as pa

SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64


class FakeApi:
    """Stands in for the OpenPlod client; counts audio downloads."""

    def __init__(self, collections, recordings):
        self.collections_data, self.rows, self.downloads = collections, recordings, []
        self.exports, self.export_result = [], {"created": 0, "updated": 0, "moved": 0, "unchanged": 3, "conflict": 0, "orphaned": 0}

    def collections(self):
        return self.collections_data

    def recordings(self):
        return self.rows

    def recording(self, rid):
        row = next(item for item in self.rows if item["id"] == rid)
        return {**row, "transcript": row.get("_transcript")}

    def export_documents(self, dry_run=False):
        self.exports.append(dry_run)
        if isinstance(self.export_result, Exception):
            raise self.export_result
        return self.export_result

    def download_audio(self, rid, destination):
        self.downloads.append(rid)
        with open(destination, "wb") as f:
            f.write(b"audio-bytes")


def recording(rid, sha, filename, collections=(), recorded="2026-11-26T08:04:00.000Z", summary=True):
    transcript = {"fullText": "Hallo zusammen.", "currentVersionId": "v1", "origin": "generated", "wordCount": 2, "speakerCount": None,
                  "summary": {"overview": "Kurzer Überblick.", "keyPoints": ["Punkt eins"], "participants": [], "topics": ["Thema"]} if summary else None,
                  "extractedTasks": [{"title": "Angebot schicken", "context": "Hallo zusammen."}] if summary else None,
                  "analyzedAt": "2026-12-19T12:00:00.000Z" if summary else None}
    return {"id": rid, "originalFilename": filename, "recordedAt": recorded, "durationSeconds": 60, "fileSizeBytes": 11, "recordingType": "meeting",
            "status": "complete", "retentionState": "active", "fingerprint": sha, "sourceProvider": "plaud", "sourceTransport": "folder",
            "sourceRecordingId": None, "tags": [], "collectionIds": list(collections), "_transcript": transcript}


def tree(root):
    found = {}
    for directory, _subdirs, files in os.walk(root):
        for name in files:
            path = os.path.join(directory, name)
            with open(path, "rb") as f:
                found[os.path.relpath(path, root)] = f.read()
    return found


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.join(self.tmp.name, "base")
        self.root = os.path.join(self.tmp.name, "Plaud")
        os.makedirs(self.base)
        os.makedirs(self.root)
        self.state = os.path.join(self.base, "state.json")
        self.cfg = pa.ArchiveConfig(base_dir=self.base, target_dir=self.root, descriptor_name="aufnahme.json", summary_name="openplod-zusammenfassung.md",
                                    transcript_name="openplod-transkript.md", audio_stem="aufnahme", plaud_sync_state=self.state)
        self.collections = [{"id": "c-kunden", "name": "Kunden", "parentId": None}, {"id": "c-kunde", "name": "Beispiel: GmbH", "parentId": "c-kunden"}]

    def sync_folder(self, name, sha, year="2026", extra=()):
        """A folder the way plaud_sync.py leaves it."""
        folder = os.path.join(self.root, year, name)
        os.makedirs(folder)
        for filename, text in (("aufnahme.ogg", "ogg"), ("transkript.txt", "txt"), ("zusammenfassung.md", "md"), *extra):
            with open(os.path.join(folder, filename), "w", encoding="utf-8") as f:
                f.write(text)
        with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"id": "f_" + sha[:6], "sha256": sha}, f)
        return folder

    def run_archive(self, rows, collections=None, dry_run=False):
        api = FakeApi(self.collections if collections is None else collections, rows)
        archive = pa.Archive(self.cfg, api, dry_run=dry_run, log=lambda _text: None)
        return archive.run(), api


class HelpersTest(unittest.TestCase):
    def test_safe_segment_makes_portable_names(self):
        self.assertEqual(pa.safe_segment("Beispiel: GmbH / Büro"), "Beispiel- GmbH - Büro")
        self.assertEqual(pa.safe_segment("  Kunden.  "), "Kunden")
        self.assertEqual(pa.safe_segment(""), "Untitled")
        self.assertEqual(pa.safe_segment(".."), "Untitled")
        self.assertEqual(pa.safe_segment("con"), "con_")
        self.assertEqual(pa.safe_segment(".versteckt"), "_.versteckt")

    def test_collection_paths_follow_parents_and_survive_cycles(self):
        paths = pa.collection_paths([{"id": "a", "name": "A", "parentId": None}, {"id": "b", "name": "B", "parentId": "a"},
                                     {"id": "x", "name": "X", "parentId": "y"}, {"id": "y", "name": "Y", "parentId": "x"}])
        self.assertEqual(paths["b"], ["A", "B"])
        self.assertEqual(paths["x"], ["Y", "X"])

    def test_recording_folder_name_matches_plaud_sync(self):
        name = pa.recording_folder_name("2026-12-15T09:57:40.000Z", "Team Runde 15-12.mp3")
        self.assertRegex(name, r"^2026-12-15_\d{4}_Team-Runde-15-12$")
        self.assertRegex(pa.recording_folder_name("2026-12-15T09:57:40.000Z", "2026-12-15_1057.ogg"), r"^2026-12-15_\d{4}$")


class ArchiveRunTest(Sandbox):
    def test_recording_in_a_nested_collection_moves_and_gets_all_files_described(self):
        old = self.sync_folder("2026-11-26_0904_Termin", SHA_A, extra=(("auswertung.md", "eigene Notiz"),))
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"f_1": {"ziel": old, "abgelegt": True}, "f_2": {"ziel": "/elsewhere"}}, f)
        report, _api = self.run_archive([recording("r-1", SHA_A, "2026-11-26_0904_Termin.ogg", ["c-kunde"])])
        new = os.path.join(self.root, "Kunden", "Beispiel- GmbH", "2026-11-26_0904_Termin")
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.isdir(new))
        self.assertEqual(report.problems, [])
        with open(os.path.join(new, "auswertung.md"), encoding="utf-8") as f:
            self.assertEqual(f.read(), "eigene Notiz")
        descriptor = pa.read_json(os.path.join(new, "aufnahme.json"), {})
        self.assertEqual(descriptor["schema"], "nt-plaud/recording/1")
        self.assertEqual(descriptor["recording"]["openplodId"], "r-1")
        self.assertEqual(descriptor["location"], "Kunden/Beispiel- GmbH/2026-11-26_0904_Termin")
        self.assertEqual(descriptor["collections"], [{"id": "c-kunde", "path": ["Kunden", "Beispiel- GmbH"]}])
        self.assertEqual(descriptor["analysis"]["tasks"][0]["title"], "Angebot schicken")
        roles = {entry["name"]: (entry["role"], entry["source"]) for entry in descriptor["files"]}
        self.assertEqual(roles["aufnahme.ogg"], ("audio", "plaud-sync"))
        self.assertEqual(roles["openplod-zusammenfassung.md"], ("openplod-summary", "openplod"))
        self.assertEqual(roles["openplod-transkript.md"], ("openplod-transcript", "openplod"))
        self.assertEqual(roles["auswertung.md"], ("other", "unknown"))
        self.assertNotIn("aufnahme.json", roles)
        self.assertEqual(pa.read_json(os.path.join(self.root, "Kunden", "Beispiel- GmbH", pa.MARKER), {})["collectionId"], "c-kunde")
        state = pa.read_json(self.state, {})
        self.assertEqual(state["f_1"]["ziel"], new)
        self.assertEqual(state["f_2"]["ziel"], "/elsewhere")
        with open(self.cfg.journal_file, encoding="utf-8") as f:
            journal = [json.loads(line) for line in f]
        self.assertIn({"op": "move", "from": "2026/2026-11-26_0904_Termin", "to": "Kunden/Beispiel- GmbH/2026-11-26_0904_Termin", "id": "r-1"},
                      [{key: entry[key] for key in ("op", "from", "to", "id") if key in entry} for entry in journal])

    def test_recording_without_collection_stays_in_its_year_folder(self):
        folder = self.sync_folder("2026-11-26_0904", SHA_A)
        self.run_archive([recording("r-1", SHA_A, "2026-11-26_0904.ogg", recorded=None)])
        self.assertTrue(os.path.isfile(os.path.join(folder, "aufnahme.json")))
        self.assertEqual(pa.read_json(os.path.join(folder, "aufnahme.json"), {})["collections"], [])

    def test_upload_without_a_folder_gets_one_with_audio_from_openplod(self):
        report, api = self.run_archive([recording("r-up", SHA_C, "Team Runde.mp3", recorded="2026-12-15T09:57:40.000Z", summary=False)])
        year = os.path.join(self.root, "2026")
        folder = os.path.join(year, os.listdir(year)[0])
        self.assertEqual(api.downloads, ["r-up"])
        self.assertTrue(os.path.isfile(os.path.join(folder, "aufnahme.mp3")))
        descriptor = pa.read_json(os.path.join(folder, "aufnahme.json"), {})
        self.assertIsNone(descriptor["analysis"])
        self.assertEqual({entry["name"]: entry["role"] for entry in descriptor["files"]}["aufnahme.mp3"], "audio")
        self.assertFalse(os.path.exists(os.path.join(folder, "openplod-zusammenfassung.md")))
        self.assertIn("audio checksum differs from OpenPlod", " ".join(report.problems))

    def test_dry_run_writes_nothing_and_reports_the_plan(self):
        self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        before = tree(self.tmp.name)
        report, api = self.run_archive([recording("r-1", SHA_A, "x.ogg", ["c-kunde"]), recording("r-up", SHA_C, "Neu.mp3")], dry_run=True)
        self.assertEqual(tree(self.tmp.name), before)
        self.assertEqual(api.downloads, [])
        self.assertEqual(report.counts["move-recording"], 1)
        self.assertEqual(report.counts["copy-audio"], 1)
        self.assertGreaterEqual(report.counts["mkdir"], 2)

    def test_second_run_changes_nothing(self):
        self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        rows = [recording("r-1", SHA_A, "x.ogg", ["c-kunde"]), recording("r-up", SHA_C, "Neu.mp3")]
        self.run_archive(rows)
        before = tree(self.root)
        report, api = self.run_archive(rows)
        self.assertEqual(tree(self.root), before)
        self.assertEqual(api.downloads, [])
        self.assertEqual({key for key in report.counts if key not in ("recordings", "collections")}, set())

    def test_renamed_collection_renames_the_folder_and_deleted_collection_returns_recordings_to_the_year(self):
        self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        rows = [recording("r-1", SHA_A, "x.ogg", ["c-kunde"])]
        self.run_archive(rows)
        renamed = [{"id": "c-kunden", "name": "Mandanten", "parentId": None}, {"id": "c-kunde", "name": "Beispiel: GmbH", "parentId": "c-kunden"}]
        self.run_archive(rows, collections=renamed)
        self.assertFalse(os.path.exists(os.path.join(self.root, "Kunden")))
        moved = os.path.join(self.root, "Mandanten", "Beispiel- GmbH", "2026-11-26_0904_Termin")
        self.assertTrue(os.path.isdir(moved))
        self.assertEqual(pa.read_json(os.path.join(moved, "aufnahme.json"), {})["location"], "Mandanten/Beispiel- GmbH/2026-11-26_0904_Termin")
        # A foreign file keeps a retired collection folder alive.
        with open(os.path.join(self.root, "Mandanten", "notiz.txt"), "w", encoding="utf-8") as f:
            f.write("bleibt")
        rows[0]["collectionIds"] = []
        self.run_archive(rows, collections=[])
        self.assertTrue(os.path.isdir(os.path.join(self.root, "2026", "2026-11-26_0904_Termin")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Mandanten", "Beispiel- GmbH")))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "Mandanten", "notiz.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "Mandanten", pa.MARKER)))

    def test_taken_destination_gets_a_suffix_instead_of_being_overwritten(self):
        self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        taken = os.path.join(self.root, "Kunden", "Beispiel- GmbH", "2026-11-26_0904_Termin")
        os.makedirs(taken)
        with open(os.path.join(taken, "fremd.txt"), "w", encoding="utf-8") as f:
            f.write("fremd")
        self.run_archive([recording("r-1abc99", SHA_A, "x.ogg", ["c-kunde"])])
        self.assertTrue(os.path.isfile(os.path.join(taken, "fremd.txt")))
        self.assertFalse(os.path.exists(os.path.join(taken, "aufnahme.json")))
        self.assertTrue(os.path.isfile(os.path.join(taken + "_r-1abc", "aufnahme.json")))

    def test_trashed_and_unfinished_recordings_are_left_alone(self):
        folder = self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        rows = [recording("r-1", SHA_A, "x.ogg", ["c-kunde"]), recording("r-2", SHA_B, "y.ogg")]
        rows[0]["retentionState"], rows[1]["status"] = "trash", "transcribing"
        report, _api = self.run_archive(rows)
        self.assertTrue(os.path.isdir(folder))
        self.assertFalse(os.path.exists(os.path.join(folder, "aufnahme.json")))
        self.assertEqual(report.counts["recordings"], 0)

    def test_undo_moves_folders_back_and_restores_the_sync_state(self):
        old = self.sync_folder("2026-11-26_0904_Termin", SHA_A)
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump({"f_1": {"ziel": old}}, f)
        self.run_archive([recording("r-1", SHA_A, "x.ogg", ["c-kunde"])])
        self.assertFalse(os.path.exists(old))
        self.assertEqual(pa.undo(self.cfg, None, log=lambda _text: None), 0)
        self.assertTrue(os.path.isfile(os.path.join(old, "aufnahme.ogg")))
        self.assertEqual(pa.read_json(self.state, {})["f_1"]["ziel"], old)
        self.assertEqual(pa.undo(pa.ArchiveConfig(base_dir=os.path.join(self.tmp.name, "empty"), target_dir=self.root), None, log=lambda _text: None), 1)


class DocumentExportTest(Sandbox):
    def run_with(self, result, enabled=True, dry_run=False):
        self.cfg.export_documents = enabled
        api = FakeApi([], [])
        api.export_result = result
        return pa.Archive(self.cfg, api, dry_run=dry_run, log=lambda _text: None).run(), api

    def test_export_is_off_by_default_and_asked_for_when_enabled(self):
        report, api = self.run_with({"created": 2, "unchanged": 1}, enabled=False)
        self.assertEqual(api.exports, [])
        report, api = self.run_with({"created": 2, "updated": 1, "moved": 0, "unchanged": 5, "conflict": 0, "orphaned": 0})
        self.assertEqual(api.exports, [False])
        self.assertEqual((report.counts["documents-created"], report.counts["documents-updated"]), (2, 1))
        self.assertNotIn("documents-unchanged", report.counts)
        self.assertEqual(report.problems, [])

    def test_dry_run_asks_openplod_for_a_dry_run_and_conflicts_or_failures_are_reported(self):
        report, api = self.run_with({"created": 1}, dry_run=True)
        self.assertEqual(api.exports, [True])
        report, _api = self.run_with({"unchanged": 4, "conflict": 2})
        self.assertIn("2 exported document(s) were changed outside OpenPlod", report.problems[0])
        report, _api = self.run_with(RuntimeError("no export folder"))
        self.assertEqual(report.problems, ["document export failed: RuntimeError"])


class LockTest(unittest.TestCase):
    def test_lock_is_refused_while_its_owner_lives_and_taken_over_when_it_is_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock = os.path.join(tmp, "lock")
            self.assertTrue(pa.acquire_lock(lock))
            self.assertFalse(pa.acquire_lock(lock))
            with open(os.path.join(lock, "pid.json"), "w", encoding="utf-8") as f:
                json.dump({"pid": 2 ** 31 - 7}, f)
            self.assertTrue(pa.acquire_lock(lock))


class ConfigTest(unittest.TestCase):
    def test_archive_block_is_read_from_the_shared_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"base_dir": tmp, "target_dir": "/sync/Plaud", "archive": {"files": {"descriptor": "aufnahme.json"}, "copy_audio": False,
                                                                                         "openplod": {"api_base": "http://127.0.0.1:9999/"}}}, f)
            cfg = pa.ArchiveConfig.load(path)
            self.assertEqual((cfg.target_dir, cfg.descriptor_name, cfg.copy_audio, cfg.api_base), ("/sync/Plaud", "aufnahme.json", False, "http://127.0.0.1:9999"))
            self.assertEqual(cfg.summary_name, "openplod-summary.md")
            self.assertEqual(cfg.journal_file, os.path.join(tmp, "archive-journal.jsonl"))


if __name__ == "__main__":
    unittest.main()
