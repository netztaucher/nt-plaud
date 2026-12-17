#!/usr/bin/env python3
"""Offline unit tests for nt-plaud (no network, no Plaud account, no external tools required)."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

import plaud_sync as ps


class HelpersTest(unittest.TestCase):
    def test_parse_duration_formats(self):
        self.assertEqual(ps.parse_duration("01:02:03"), 3723)
        self.assertEqual(ps.parse_duration("12:34"), 754)
        self.assertEqual(ps.parse_duration("1h 2m 5s"), 3725)
        self.assertEqual(ps.parse_duration("45s"), 45)
        self.assertIsNone(ps.parse_duration(""))
        self.assertIsNone(ps.parse_duration("unknown"))

    def test_split_chunks_preserves_lines_and_splits_overlong(self):
        text = "line1\nline2\nline3\n" + ("x" * 25)
        chunks = ps.split_chunks(text, 12)
        self.assertTrue(all(len(c) <= 12 for c in chunks))
        self.assertIn("line1\nline2", chunks)
        self.assertEqual("".join(chunks).count("x"), 25)

    def test_normalize_whisper_json(self):
        raw = {
            "result": {"language": "de"},
            "transcription": [
                {"offsets": {"from": 0, "to": 2500}, "text": " Hallo Welt "},
                {"offsets": {"from": 2500, "to": 3000}, "text": "   "},
                {"offsets": {"from": 3000, "to": 6500}, "text": "Zweiter Satz."},
            ],
        }
        out = ps.normalize_whisper_json(raw)
        self.assertEqual(out["language"], "de")
        self.assertEqual(out["text"], "Hallo Welt Zweiter Satz.")
        self.assertEqual(len(out["segments"]), 2)
        self.assertEqual(out["segments"][1]["start"], 3.0)
        self.assertEqual(out["segments"][1]["end"], 6.5)

    def test_extract_short_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "summary.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write("# Notes\n\n## Summary\nKey decision made today.\n\n## Topics\n- Budget\n")
            self.assertEqual(ps.extract_short_summary(path), "Key decision made today.")


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "app")
        self.target = os.path.join(self.tmp.name, "archive")
        self.inbox = os.path.join(self.tmp.name, "openplod-inbox")
        self.cfg = ps.Config(
            base_dir=self.base,
            target_dir=self.target,
            openplod_inbox=self.inbox,
            transcription_enabled=True,
            denoise_enabled=False,
            summary_enabled=True,
            summary_language="en",
            chunk_chars=250,
            macos_error_notifications=False,
            things_enabled=False,
        )
        self.sync = ps.PlaudSync(self.cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_config_load_from_json(self):
        cfg_file = os.path.join(self.tmp.name, "config.json")
        with open(cfg_file, "w", encoding="utf-8") as f:
            json.dump({
                "base_dir": self.base,
                "target_dir": self.target,
                "summary": {"enabled": True, "language": "de", "chunk_chars": 5000},
                "openplod": {"inbox_dir": self.inbox},
            }, f)
        loaded = ps.Config.load(cfg_file)
        self.assertTrue(loaded.summary_enabled)
        self.assertEqual(loaded.summary_language, "de")
        self.assertEqual(loaded.chunk_chars, 5000)
        self.assertEqual(loaded.openplod_inbox, self.inbox)

    def test_end_to_end_pipeline_is_idempotent(self):
        fid = "f_1234567890abcdef"
        fake_details = {
            "id": fid,
            "name": "Quarterly Review",
            "created_at": "2026-12-17T10:00:00",
            "duration": "00:01:00",
            "audio": "available",
            "serial_number": "TESTSERIAL",
        }
        calls = {"download": 0, "transcribe": 0, "llm": 0}

        def fake_download(_fid, dst):
            calls["download"] += 1
            with open(dst, "wb") as f:
                f.write(b"OggS-fake-audio-payload")

        def fake_transcribe(qdir):
            calls["transcribe"] += 1
            transcript = ("Sentence about project milestones and next steps. " * 10).strip()
            with open(os.path.join(qdir, "audio.txt"), "w", encoding="utf-8") as f:
                f.write(transcript + "\n")
            with open(os.path.join(qdir, "audio.srt"), "w", encoding="utf-8") as f:
                f.write("1\n00:00:00,000 --> 00:00:05,000\nHello\n")
            ps.write_json(os.path.join(qdir, "audio.json"), {"text": transcript, "segments": [], "language": "en"})

        def fake_llm(_system, _user, _max_tokens):
            calls["llm"] += 1
            return "## Summary\nAll milestones on track."

        with (
            patch.object(self.sync, "list_ids", return_value=[fid]),
            patch.object(self.sync, "details", return_value=fake_details),
            patch.object(self.sync, "download", side_effect=fake_download),
            patch.object(self.sync, "probe_duration", return_value=60.0),
            patch.object(self.sync, "transcribe", side_effect=fake_transcribe),
            patch.object(self.sync, "llm_reachable", return_value=True),
            patch.object(self.sync, "call_llm", side_effect=fake_llm),
            patch("plaud_sync.time.sleep", return_value=None),
        ):
            self.assertEqual(self.sync.run(), 0)
            # Second run must be a complete no-op.
            self.assertEqual(self.sync.run(), 0)

        self.assertEqual(calls["download"], 1)
        self.assertEqual(calls["transcribe"], 1)
        self.assertGreaterEqual(calls["llm"], 2)  # chunked (>250 chars) + final synthesis

        status = ps.read_json(self.cfg.status_path, {})
        self.assertTrue(status["ok"])
        self.assertEqual(status["archived_total"], 1)

        state = ps.read_json(self.cfg.state_path, {})
        target = state[fid]["target"]
        for expected_file in ("recording.ogg", "transcript.txt", "transcript.srt", "transcript.json", "meta.json", "summary.md"):
            self.assertTrue(os.path.isfile(os.path.join(target, expected_file)), f"Missing {expected_file}")
        inbox_files = os.listdir(self.inbox)
        self.assertEqual(len(inbox_files), 1)
        self.assertTrue(inbox_files[0].endswith(".ogg"))

    def test_auth_error_records_failure_in_status(self):
        with patch.object(self.sync, "list_ids", side_effect=ps.AuthError("expired")):
            self.assertEqual(self.sync.run(), 1)
        status = ps.read_json(self.cfg.status_path, {})
        self.assertFalse(status["ok"])
        self.assertIn("expired", status["errors"][0])

    def test_stale_lock_is_recovered(self):
        os.makedirs(self.cfg.lock_dir, exist_ok=True)
        ps.write_json(os.path.join(self.cfg.lock_dir, "pid.json"), {"pid": 999999})
        self.assertTrue(self.sync.acquire_lock())
        self.assertFalse(self.sync.acquire_lock())


if __name__ == "__main__":
    unittest.main()
