"""End-to-end tests for Hermes Murmur, with speech-to-text and the model stubbed.

No network, no API keys, no audio hardware. Proves:

  * settings resolve with no config and default to <vault>/Voice Journal
  * the HTTP endpoint enforces the device token and the WAV check
  * an accepted clip is written to the inbox, transcribed and filed for its local date
  * a daily entry is written in the journal format (narrative + three detail sections)
  * invalid model output is retried once, then surfaced as an error without writing
  * weekly, monthly and yearly rollups are written as plain prose
  * catch-up writes due entries, repeat runs do not duplicate, new clips regenerate
  * audio retention prunes WAVs but keeps transcripts

Run:  python3 -m unittest discover -s tests -v   (or pytest tests/)
"""

from __future__ import annotations

import importlib.util
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date as date_cls, datetime, timezone
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "hermes_murmur", PKG / "__init__.py", submodule_search_locations=[str(PKG)])
_pkg = importlib.util.module_from_spec(_spec)
sys.modules["hermes_murmur"] = _pkg
_spec.loader.exec_module(_pkg)

from hermes_murmur import config as cfg        # noqa: E402
from hermes_murmur import generate            # noqa: E402
from hermes_murmur import journal             # noqa: E402
from hermes_murmur import pipeline             # noqa: E402
from hermes_murmur import server as srv        # noqa: E402
from hermes_murmur import store                # noqa: E402
from hermes_murmur import transcribe as tr     # noqa: E402


# --------------------------------------------------------------------------- fixtures
def sine_wav(seconds: float = 0.4, rate: int = 16000) -> bytes:
    n = int(seconds * rate)
    frames = b"".join(struct.pack("<h", 0) for _ in range(n))
    hdr = b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt "
    hdr += struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    hdr += b"data" + struct.pack("<I", len(frames))
    return hdr + frames


VALID_DAILY_BODY = (
    "Tuesday started slow at the desk and turned into a long afternoon on the porch. "
    "The wind picked up around lunch and never really dropped.\n\n"
    "Most of the day went into the shed project. A few trips to the hardware store, "
    "two cuts that did not line up, and then it finally squared. Good feeling.\n\n"
    "## Conversations and context\n\n- Talked with Sam about the fence.\n\n"
    "## People and topics\n\n- Sam: fence, shed\n\n"
    "## Follow-ups and commitments\n\n- Measure the back gate before Friday.\n"
)

VALID_ROLLUP_BODY = (
    "A steady week of small jobs around the house and a long conversation about the "
    "fence. Nothing dramatic, but the shed is finally squared away and the plans for "
    "the weekend feel settled. [[" + "Daily Notes" + "]]\n\n"
    "Next week needs one hardware run and a quiet evening."
)

INVALID_DAILY_BODY = "Just a paragraph and no sections at all."


class FakeLlm:
    """Stands in for ctx.llm. Picks the response shape from the system prompt."""

    def __init__(self, script=None):
        self.calls = []
        self.script = list(script or [])

    def complete(self, messages, **kw):
        self.calls.append((messages, kw))
        if self.script:
            text = self.script.pop(0)
        else:
            sysmsg = messages[0]["content"].lower()
            if "weekly summary" in sysmsg:
                text = json.dumps({"one_line": "Fence week", "body": VALID_ROLLUP_BODY})
            elif "monthly summary" in sysmsg:
                text = json.dumps({"one_line": "A January of projects", "body": VALID_ROLLUP_BODY})
            elif "yearly summary" in sysmsg:
                text = json.dumps({"one_line": "The year of the shed", "body": VALID_ROLLUP_BODY})
            else:
                text = json.dumps({"one_line": "Shed work and the fence talk",
                                   "body": VALID_DAILY_BODY})

        class R:
            pass

        r = R()
        r.text = text
        return r


class FakeCtx:
    def __init__(self, overrides=None, llm=None):
        self.llm = llm or FakeLlm()
        self.overrides = overrides or {}
        self.set_calls = {}
        self.tools = {}
        self.cli = {}

    def get_config(self, key, default=None):
        return self.overrides.get(key, default)

    def set_config(self, key, value):
        self.set_calls[key] = value

    def register_tool(self, **kw):
        self.tools[kw.get("name")] = kw

    def register_hook(self, *_a, **_kw):
        pass

    def register_cli_command(self, **kw):
        self.cli[kw.get("name")] = kw


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post_wav(port: int, token: str, wav: bytes, filename: str = "sniff-20261230-120000.wav",
             fields: dict | None = None):
    boundary = "----testboundary"
    parts = []
    for name, value in (fields or {"device_id": "test-watch",
                                   "recorded_at": "2026-12-30T12:00:00Z",
                                   "duration_seconds": "20", "kind": "background"}).items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="audio"; '
                  f'filename="{filename}"\r\nContent-Type: audio/wav\r\n\r\n').encode()
                 + wav + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/notes/v1", data=body, method="POST")
    req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    if token is not None:
        req.add_header("X-Gadget-Token", token)
    return urllib.request.urlopen(req, timeout=5)


class MurmurCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="murmur-test-"))
        self._old_data = os.environ.get("MURMUR_DATA_DIR")
        os.environ["MURMUR_DATA_DIR"] = str(self.tmp / "data")
        self._fake_transcribe = tr.transcribe
        tr.transcribe = lambda path, **kw: tr.Transcript("we talked about the fence", "fake", "fake-stt")

    def tearDown(self):
        tr.transcribe = self._fake_transcribe
        if self._old_data is None:
            os.environ.pop("MURMUR_DATA_DIR", None)
        else:
            os.environ["MURMUR_DATA_DIR"] = self._old_data
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def settings(self, ctx=None, llm=None, **over):
        base = {"vault_dir": str(self.tmp / "Voice Journal"), "timezone": "UTC",
                "port": free_port(), "host": "127.0.0.1"}
        base.update(over)
        ctx = ctx or FakeCtx(base, llm=llm)
        ctx.overrides = base
        return ctx, cfg.load(ctx)

    def seed_clip(self, date: str, hhmmss: str = "090000", text: str = "talking about the fence",
                  idx: int = 1):
        cap = datetime.fromisoformat(f"{date}T{hhmmss[:2]}:{hhmmss[2:4]}:{hhmmss[4:6]}+00:00")
        store.append_transcript({
            "id": f"{date}-{idx}",
            "date": date,
            "captured_at": cap.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "captured_local": cap.isoformat(timespec="seconds"),
            "duration_seconds": 12,
            "device_id": "test",
            "transcript": text,
            "stt_provider": "fake",
            "stt_model": "fake-stt",
        })

    # ------------------------------------------------------------------ tests
    def test_settings_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            os.environ["MURMUR_DATA_DIR"] = td
            ctx = FakeCtx()
            s = cfg.load(ctx)
            self.assertEqual(s.port, 8766)
            self.assertEqual(s.host, "0.0.0.0")
            self.assertTrue(str(s.vault_dir).endswith("Voice Journal"))
            self.assertEqual(s.keep_audio_days, 3)
            self.assertEqual(s.daily_time, "23:30")
            self.assertEqual(s.weekly_day, "sun")

    def test_endpoint_auth_upload_and_transcribe(self):
        ctx, s = self.settings()
        token = store.token()
        app = srv.MurmurServer(ctx=ctx, settings=s, token=token)
        self.assertTrue(app.start())
        try:
            # wrong token -> 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                post_wav(s.port, "nope", sine_wav())
            self.assertEqual(cm.exception.code, 401)
            # not a wav -> 415
            with self.assertRaises(urllib.error.HTTPError) as cm:
                post_wav(s.port, token, b"not a wav at all")
            self.assertEqual(cm.exception.code, 415)
            # good upload -> 202 and the clip gets transcribed into the store
            with post_wav(s.port, token, sine_wav()) as r:
                self.assertEqual(r.status, 202)
                body = json.loads(r.read())
            self.assertIn("id", body)
            for _ in range(50):
                if store.transcripts_for("2026-12-30"):
                    break
                import time

                time.sleep(0.05)
            entries = store.transcripts_for("2026-12-30")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["transcript"], "we talked about the fence")
            self.assertEqual(entries[0]["device_id"], "test-watch")
            self.assertEqual(entries[0]["duration_seconds"], 20)
            self.assertEqual(len(store.pending()), 0)
        finally:
            app.stop()

    def test_daily_journal_format_and_rollups(self):
        ctx, s = self.settings(auto_summaries=True, daily_time="23:30")
        self.seed_clip("2026-01-05", "090000", "first clip about the shed")
        self.seed_clip("2026-01-06", "100000", "second clip about the fence")
        # mid-January: the two days are due; the week (Jan 5-11) is complete
        now = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)
        out = journal.run_due(ctx, s, now=now)
        self.assertEqual(out["errors"], [])
        self.assertEqual(sorted(out["daily"]), ["2026-01-05", "2026-01-06"])
        isoyear, week = journal.iso_week(date_cls(2026, 1, 5))
        self.assertIn(f"{isoyear}-W{week:02d}", out["weekly"])

        daily_dir = s.vault_dir / "Daily Notes" / "2026" / "01"
        files = sorted(daily_dir.glob("2026-01-05 *.md"))
        self.assertEqual(len(files), 1)
        text = files[0].read_text()
        self.assertIn("# 2026-01-05 - Shed work and the fence talk", text)
        self.assertIn("## Conversations and context", text)
        self.assertIn("## People and topics", text)
        self.assertIn("## Follow-ups and commitments", text)
        # narrative comes before the first section heading
        body = text.split("---\n", 2)[2]
        heading_at = body.index("## Conversations and context")
        self.assertGreater(len(body[:heading_at].strip()), 40)
        self.assertIn("tags: [journal, daily]", text)

        weekly = s.vault_dir / "Weekly Summary" / "2026" / f"{isoyear}-W{week:02d}.md"
        self.assertTrue(weekly.exists())
        wtext = weekly.read_text()
        self.assertIn("type: weekly", wtext)
        self.assertNotIn("\n## ", wtext.split("---\n", 2)[2])

        # February: January closes -> monthly; next year: yearly from monthly notes
        out2 = journal.run_due(ctx, s, now=datetime(2026, 2, 2, 12, 0, tzinfo=timezone.utc))
        self.assertIn("2026-01", out2["monthly"])
        monthly = s.vault_dir / "Monthly Summary" / "2026" / "2026-01.md"
        self.assertTrue(monthly.exists())
        out3 = journal.run_due(ctx, s, now=datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc))
        self.assertIn("2026", out3["yearly"])
        yearly = s.vault_dir / "Yearly Summary" / "2026.md"
        self.assertTrue(yearly.exists())
        self.assertIn("type: yearly", yearly.read_text())

    def test_extensions_can_enrich_input_and_render_notes(self):
        ext_dir = Path(os.environ["MURMUR_DATA_DIR"]) / "extensions"
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / "custom.py").write_text(
            "def murmur_daily(payload):\n"
            "    return {\n"
            "        'input': 'CUSTOM INPUT\\n' + payload['default_input'],\n"
            "        'rules': payload['default_rules'] + '\\nCUSTOM RULE',\n"
            "        'frontmatter': {'explicit_notes': 0, 'location': 'Example; 3 km'},\n"
            "        'append_body': '## Extra section\\n\\nMore detail.',\n"
            "        'digest': 'custom-v1',\n"
            "    }\n"
            "def murmur_rollup(payload):\n"
            "    return {'rules': payload['default_rules'] + '\\nROLLUP RULE'}\n"
            "def murmur_render(payload):\n"
            "    if payload['kind'] != 'daily':\n"
            "        return None\n"
            "    f = payload['fields']\n"
            "    return (\"---\\ndate: \\\"%s\\\"\\ntype: \\\"daily\\\"\\n\"\n"
            "            \"explicit_notes: %s\\nlocation: \\\"%s\\\"\\n---\\n\\n\"\n"
            "            \"# %s - %s\\n\\n%s\\n\" % (\n"
            "                f['date'], f.get('explicit_notes', 0), f.get('location', ''),\n"
            "                payload['key'], f['one_line'], payload['body']))\n"
            "def murmur_broken(payload):\n"
            "    pass\n"
        )
        ctx, s = self.settings()
        self.seed_clip("2026-01-07", "090000", "first clip about a custom journal")
        self.assertEqual(s.extensions, [])
        result = journal.generate_daily(ctx, s, store.load_state(), "2026-01-07")
        self.assertEqual(result, "written")
        notes = list((s.vault_dir / "Daily Notes" / "2026" / "01").glob("2026-01-07 *.md"))
        self.assertEqual(len(notes), 1)
        text = notes[0].read_text()
        self.assertIn('date: "2026-01-07"', text)
        self.assertIn("explicit_notes: 0", text)
        self.assertIn('location: "Example; 3 km"', text)
        self.assertIn("## Extra section", text)
        # extension rules and input reached the model
        sys_prompt = ctx.llm.calls[-1][0][0]["content"]
        user_msg = ctx.llm.calls[-1][0][1]["content"]
        self.assertIn("CUSTOM RULE", sys_prompt)
        self.assertIn("CUSTOM INPUT", user_msg)

    def test_transcript_extension_enriches_stored_entry(self):
        ext_dir = Path(os.environ["MURMUR_DATA_DIR"]) / "extensions"
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / "speaker.py").write_text(
            "from pathlib import Path\n"
            "def murmur_transcript(payload):\n"
            "    e = payload['entry']\n"
            "    return {'speaker': 'Sam', 'speaker_confidence': 0.91,\n"
            "            'attributed_transcript': '[Sam] ' + e['transcript'],\n"
            "            'audio_name': Path(payload['audio_path']).name}\n"
        )
        ctx, s = self.settings()
        token = store.token()
        app = srv.MurmurServer(ctx=ctx, settings=s, token=token)
        self.assertTrue(app.start())
        try:
            with post_wav(s.port, token, sine_wav()) as r:
                self.assertEqual(r.status, 202)
            import time
            for _ in range(50):
                if store.transcripts_for("2026-12-30"):
                    break
                time.sleep(0.05)
            row = store.transcripts_for("2026-12-30")[0]
            self.assertEqual(row["speaker"], "Sam")
            self.assertEqual(row["speaker_confidence"], 0.91)
            self.assertEqual(row["attributed_transcript"], "[Sam] we talked about the fence")
            self.assertEqual(row["audio_name"], "recording.wav")
        finally:
            app.stop()

    def test_transcript_extension_can_skip_clip(self):
        ext_dir = Path(os.environ["MURMUR_DATA_DIR"]) / "extensions"
        ext_dir.mkdir(parents=True, exist_ok=True)
        (ext_dir / "gate.py").write_text(
            "def murmur_transcript(payload):\n"
            "    return {'skip': True, 'reason': 'no speech', 'peak': -54.2}\n"
        )
        ctx, s = self.settings()
        token = store.token()
        app = srv.MurmurServer(ctx=ctx, settings=s, token=token)
        self.assertTrue(app.start())
        try:
            with post_wav(s.port, token, sine_wav()) as r:
                body = json.loads(r.read())
                self.assertEqual(r.status, 202)
            import time
            memo = store.inbox_dir() / body["id"]
            for _ in range(50):
                pj = memo / "processed.json"
                if pj.exists() and "skipped" in pj.read_text():
                    break
                time.sleep(0.05)
            self.assertEqual(store.transcripts_for("2026-12-30"), [])
            meta = json.loads((memo / "processed.json").read_text())
            self.assertEqual(meta["skipped"], "no speech")
            self.assertEqual(meta["peak"], -54.2)
        finally:
            app.stop()

    def test_invalid_daily_is_retried_then_reported(self):
        bad = json.dumps({"one_line": "Nope", "body": INVALID_DAILY_BODY})
        llm = FakeLlm([bad, bad])
        ctx, s = self.settings(llm=llm)
        self.seed_clip("2026-01-05")
        result = journal.generate_daily(ctx, s, store.load_state(), "2026-01-05")
        self.assertTrue(result.startswith("error:"))
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(list((s.vault_dir / "Daily Notes").rglob("*.md")), [])
        # retry with one bad then one good succeeds
        llm2 = FakeLlm([bad, json.dumps({"one_line": "Good day", "body": VALID_DAILY_BODY})])
        ctx2, s2 = self.settings(llm=llm2)
        result = journal.generate_daily(ctx2, s2, store.load_state(), "2026-01-05", force=True)
        self.assertEqual(result, "written")
        self.assertEqual(len(llm2.calls), 2)

    def test_rollup_rejects_headings_and_bullets(self):
        bad = json.dumps({"one_line": "Bad week", "body": "## Heading\n\n- a bullet"})
        good_daily = json.dumps({"one_line": "Day", "body": VALID_DAILY_BODY})
        llm = FakeLlm([good_daily, bad, bad])
        ctx, s = self.settings(llm=llm)
        self.seed_clip("2026-01-05")
        state = store.load_state()
        self.assertEqual(journal.generate_daily(ctx, s, state, "2026-01-05"), "written")
        out = journal.generate_week(ctx, s, state, 2026, 2)
        self.assertTrue(out.startswith("error:"))
        self.assertIn("plain prose", out)  # the validation message is surfaced
        llm.script = [json.dumps({"one_line": "Good week", "body": VALID_ROLLUP_BODY})]
        out = journal.generate_week(ctx, s, state, 2026, 2, force=True)
        self.assertEqual(out, "written")

    def test_catch_up_skips_unchanged_and_rewrites_on_new_clip(self):
        ctx, s = self.settings()
        self.seed_clip("2026-01-05", "090000", "first")
        now = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)
        first = journal.run_due(ctx, s, now=now)
        self.assertEqual(first["daily"], ["2026-01-05"])
        calls = len(ctx.llm.calls)
        second = journal.run_due(ctx, s, now=now)
        self.assertEqual(second["daily"], [])
        self.assertEqual(len(ctx.llm.calls), calls)   # nothing regenerated
        self.seed_clip("2026-01-05", "150000", "another clip", idx=2)
        third = journal.run_due(ctx, s, now=now)
        self.assertEqual(third["daily"], ["2026-01-05"])

    def test_today_only_when_daily_time_passed(self):
        ctx, s = self.settings(daily_time="23:30")
        self.seed_clip("2026-01-20", "090000")
        early = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(journal.run_due(ctx, s, now=early)["daily"], [])
        late = datetime(2026, 1, 20, 23, 45, tzinfo=timezone.utc)
        self.assertEqual(journal.run_due(ctx, s, now=late)["daily"], ["2026-01-20"])

    def test_regenerate_date(self):
        ctx, s = self.settings()
        self.seed_clip("2026-01-05")
        now = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)
        journal.run_due(ctx, s, now=now)
        out = journal.regenerate_date(ctx, s, "2026-01-05")
        self.assertEqual(out["errors"], [])
        self.assertEqual(out["daily"], ["2026-01-05"])
        self.assertIn("2026-W02", out["weekly"])
        self.assertIn("2026-01", out["monthly"])

    def test_retention_prunes_audio_keeps_transcripts(self):
        ctx, s = self.settings()
        store.append_transcript({"id": "old", "date": "2026-01-05", "captured_at": "2026-01-05T09:00:00Z",
                                 "transcript": "kept forever"})
        old_dir = store.store_recording(sine_wav(), {"device_id": "x"}, "a.wav")
        meta = store.dump_meta(old_dir)
        meta["received_at"] = "2026-01-01T00:00:00Z"
        (old_dir / "meta.json").write_text(json.dumps(meta))
        new_dir = store.store_recording(sine_wav(), {"device_id": "x"}, "b.wav")
        removed = store.prune_audio(3, now=datetime(2026, 1, 10, tzinfo=timezone.utc))
        self.assertEqual(removed, 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue(new_dir.exists())
        self.assertEqual(store.transcripts_for("2026-01-05")[0]["transcript"], "kept forever")

    def test_transcript_date_is_local(self):
        ctx, s = self.settings(timezone="America/New_York")
        tz = journal.local_tz(s)
        entry = {"captured_at": "2026-01-06T04:30:00Z"}   # 23:30 Jan 5 in New York
        self.assertEqual(journal.local_date_of(entry, tz), "2026-01-05")

    def test_register_exposes_tools_and_cli(self):
        from hermes_murmur import STATE

        STATE.update({"ctx": None, "settings": None, "server": None})
        ctx = FakeCtx({"vault_dir": str(self.tmp / "Voice Journal"), "timezone": "UTC",
                       "auto_start": False, "port": free_port()})
        try:
            _pkg.register(ctx)
            self.assertEqual(set(ctx.tools),
                             {"murmur_status", "murmur_token", "murmur_journal", "murmur_configure"})
            self.assertIn("murmur", ctx.cli)
            token = ctx.tools["murmur_token"]["handler"]()
            self.assertTrue(token["token"])
            self.assertEqual(token["header"], "X-Gadget-Token")
            conf = ctx.tools["murmur_configure"]["handler"](daily_time="22:15")
            self.assertTrue(conf["ok"])
            self.assertEqual(ctx.set_calls["daily_time"], "22:15")
        finally:
            STATE.update({"ctx": None, "settings": None, "server": None})


if __name__ == "__main__":
    unittest.main(verbosity=2)
