"""One upload, start to finish: audio in, transcript stored, journal knows about it.

Kept separate from the HTTP server so it can be run three ways with identical
behaviour: the background worker, `hermes murmur test <file.wav>`, and
`hermes murmur process`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import extensions, journal, store, transcribe

log = logging.getLogger("hermes-murmur")


@dataclass
class Outcome:
    ok: bool
    memo_dir: Path
    transcript: str = ""
    provider: str = ""
    model: str = ""
    date: str = ""
    problems: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "clip": str(self.memo_dir),
            "date": self.date,
            "transcript_chars": len(self.transcript),
            "stt_provider": self.provider,
            "stt_model": self.model,
            "problems": self.problems,
        }


def _seconds(meta: dict) -> int:
    raw = str(meta.get("declared_seconds") or "").strip()
    try:
        return max(0, int(float(raw)))
    except ValueError:
        return 0


def process(ctx: Any, settings, memo_dir: Path) -> Outcome:
    """Transcribe one inbox clip and file the transcript. Never raises."""
    meta = store.dump_meta(memo_dir)
    wav = memo_dir / "recording.wav"
    out = Outcome(ok=False, memo_dir=memo_dir)

    if not wav.exists():
        out.problems.append("no recording.wav")
        store.mark(memo_dir, "failed.json", {"error": out.problems})
        return out

    t = transcribe.transcribe(
        wav,
        model=settings.stt_model,
        language=settings.stt_language,
        fallback_url=transcribe.fallback_url(),
    )
    out.transcript, out.provider, out.model = t.text, t.provider, t.model

    if not t.ok:
        # An empty transcript with no error is silence: mark it skipped, not
        # failed, so it is not retried forever.
        if not t.error:
            store.mark(memo_dir, "processed.json", {"skipped": "empty transcript",
                                                    "stt_provider": t.provider})
            out.ok = True
            return out
        out.problems.append(f"speech-to-text: {t.error}")
        store.mark(memo_dir, "failed.json", {"error": out.problems})
        return out

    tz = journal.local_tz(settings)
    captured = (journal.parse_dt(str(meta.get("captured_at") or ""))
                or journal.parse_dt(str(meta.get("recorded_at") or ""))
                or datetime.now(timezone.utc))
    local = captured.astimezone(tz)
    date = local.strftime("%Y-%m-%d")
    entry = {
        "id": str(meta.get("id") or memo_dir.name),
        "date": date,
        "captured_at": captured.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "captured_local": local.isoformat(timespec="seconds"),
        "duration_seconds": _seconds(meta),
        "device_id": str(meta.get("device_id") or ""),
        "source_name": str(meta.get("source_name") or ""),
        "transcript": t.text,
        "stt_provider": t.provider,
        "stt_model": t.model,
    }
    (memo_dir / "transcript.txt").write_text(t.text, encoding="utf-8")
    ext = extensions.run("transcript", {
        "kind": "transcript", "entry": dict(entry), "meta": meta,
        "memo_dir": str(memo_dir), "audio_path": str(wav),
        "settings": settings, "vault_dir": str(settings.vault_dir),
        "data_dir": str(store.data_dir()),
    }, settings, store.data_dir())
    if ext.get("skip"):
        reason = str(ext.get("reason") or "skipped by extension")
        extra = {k: v for k, v in ext.items()
                 if k not in ("kind", "skip", "reason", "id", "date",
                              "captured_at", "captured_local", "transcript")}
        store.mark(memo_dir, "processed.json", {"skipped": reason, **extra})
        log.info("transcript %s skipped by extension: %s", memo_dir.name, reason)
        out.ok = True
        return out
    for key, value in ext.items():
        if key not in ("kind", "id", "date", "captured_at", "captured_local"):
            entry[key] = value
    store.append_transcript(entry)
    store.mark(memo_dir, "processed.json", {
        "date": date,
        "transcript_chars": len(t.text),
        "stt_provider": t.provider,
        "stt_model": t.model,
    })
    out.ok, out.date = True, date
    log.info("transcribed %s -> %s", memo_dir.name, date)
    return out


def drain_pending(ctx: Any, settings) -> list[Outcome]:
    """Process everything waiting in the inbox (catch-up after a restart)."""
    return [process(ctx, settings, d) for d in store.pending()]


def reprocess(ctx: Any, settings, only_failed: bool = True) -> list[Outcome]:
    """Retry clips that failed transcription (after fixing a model, key or URL)."""
    results: list[Outcome] = []
    for d in sorted(store.inbox_dir().iterdir()):
        if not d.is_dir():
            continue
        failed = (d / "failed.json").exists()
        done = (d / "processed.json").exists()
        if only_failed and not failed:
            continue
        if done and not failed:
            continue
        if (d / "recording.wav").exists():
            results.append(process(ctx, settings, d))
    return results
