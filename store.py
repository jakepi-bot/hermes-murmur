"""On-disk state: the device token, the inbox, the transcripts and journal state.

Layout under the plugin data directory:

    token                                  shared secret sent as X-Gadget-Token
    inbox/<id>/recording.wav
    inbox/<id>/meta.json                   what the device said about the recording
    inbox/<id>/transcript.txt              plain transcript
    inbox/<id>/processed.json | failed.json
    transcripts/YYYY-MM-DD.jsonl           durable, one line per transcribed clip
    journal-state.json                     notes written, source hashes, day state

Transcripts survive audio retention: the inbox WAV is deleted after
``keep_audio_days`` but the transcript line stays, so a journal can be rebuilt.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Names the devices give their clips: rec-YYYYMMDD-HHMMSS.wav (note),
# sniff-YYYYMMDD-HHMMSS.wav / amb-... (always-listening segments). Timestamps
# are UTC on the firmware side.
_NAME_STAMP = re.compile(r"(\d{8})-(\d{6})")


def data_dir() -> Path:
    """Plugin data directory that survives updates; falls back to ~/.hermes.

    MURMUR_DATA_DIR overrides everything (tests, or a user who wants the state
    somewhere specific).
    """
    override = os.environ.get("MURMUR_DATA_DIR", "")
    if override:
        base = Path(os.path.expanduser(override))
    else:
        try:
            from plugins.plugin_storage import plugin_data_dir  # type: ignore

            base = Path(plugin_data_dir("hermes-murmur"))
        except Exception:  # noqa: BLE001 - older Hermes, or a named agent
            base = Path(os.path.expanduser("~/.hermes")) / "murmur"
    base.mkdir(parents=True, exist_ok=True)
    return base


def token_path() -> Path:
    return data_dir() / "token"


def inbox_dir() -> Path:
    d = data_dir() / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def transcript_dir() -> Path:
    d = data_dir() / "transcripts"
    d.mkdir(parents=True, exist_ok=True)
    return d


def token() -> str:
    """The device token, generated once on first use."""
    p = token_path()
    try:
        t = p.read_text().strip()
        if t:
            return t
    except OSError:
        pass
    t = secrets.token_urlsafe(24)
    p.write_text(t + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return t


def rotate_token() -> str:
    p = token_path()
    t = secrets.token_urlsafe(24)
    p.write_text(t + "\n")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass
    return t


def new_memo_id() -> str:
    now = datetime.now(timezone.utc)
    return f"{now:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}"


def captured_at_from_name(source_name: str) -> str:
    """ISO UTC time from a device filename; "" when the name carries none."""
    m = _NAME_STAMP.search(source_name or "")
    if not m:
        return ""
    try:
        stamp = datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
        return stamp.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, OverflowError):
        return ""


def store_recording(audio: bytes, fields: dict[str, str], source_name: str = "") -> Path:
    """Write a recording durably and return its directory.

    Atomic-ish: the meta file lands last, and a directory without meta.json is
    treated as incomplete.
    """
    rid = new_memo_id()
    d = inbox_dir() / rid
    d.mkdir(parents=True, exist_ok=False)
    wav = d / "recording.wav"
    with open(wav, "wb") as f:
        f.write(audio)
        f.flush()
        os.fsync(f.fileno())
    received = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "id": rid,
        "device_id": fields.get("device_id", ""),
        "recorded_at": fields.get("recorded_at", ""),
        "captured_at": captured_at_from_name(source_name) or fields.get("captured_at", "") or received,
        "source_name": source_name,
        "declared_seconds": fields.get("duration_seconds", ""),
        "received_at": received,
        "bytes": len(audio),
        "sha256": hashlib.sha256(audio).hexdigest(),
    }
    tmp = d / ".meta.json.tmp"
    tmp.write_text(json.dumps(meta, indent=1))
    os.replace(tmp, d / "meta.json")
    return d


def pending() -> list[Path]:
    """Inbox directories that have audio and no verdict yet, oldest first."""
    out = []
    for d in sorted(inbox_dir().iterdir()):
        if not d.is_dir():
            continue
        if (d / "processed.json").exists() or (d / "failed.json").exists():
            continue
        if (d / "recording.wav").exists() and (d / "meta.json").exists():
            out.append(d)
    return out


def mark(d: Path, name: str, payload: dict) -> None:
    tmp = d / f".{name}.tmp"
    tmp.write_text(json.dumps(payload, indent=1))
    os.replace(tmp, d / name)


def dump_meta(memo_dir: Path) -> dict:
    try:
        return json.loads((memo_dir / "meta.json").read_text())
    except (OSError, ValueError):
        return {}


# -- durable transcript store -------------------------------------------------

def append_transcript(entry: dict[str, Any]) -> None:
    """Append one clip's transcript for a local date, replacing any same-id line."""
    date = str(entry.get("date") or "")
    if not date:
        raise ValueError("transcript entry needs a local date")
    path = transcript_dir() / f"{date}.jsonl"
    rows: list[dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("id") != entry.get("id"):
                rows.append(row)
    rows.append(entry)
    rows.sort(key=lambda r: str(r.get("captured_at") or ""))
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    os.replace(tmp, path)


def transcripts_for(date: str) -> list[dict[str, Any]]:
    """All transcript entries for a local date (YYYY-MM-DD), chronological."""
    path = transcript_dir() / f"{date}.jsonl"
    if not path.exists():
        return []
    by_id: dict[str, dict[str, Any]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("id"):
            by_id[str(row["id"])] = row
    return sorted(by_id.values(), key=lambda r: str(r.get("captured_at") or ""))


def transcript_dates() -> list[str]:
    """Every local date that has at least one transcript, oldest first."""
    out = []
    for p in sorted(transcript_dir().glob("*.jsonl")):
        if p.stem:
            out.append(p.stem)
    return out


# -- audio retention ----------------------------------------------------------

def prune_audio(keep_days: int, now: datetime | None = None) -> int:
    """Delete inbox directories whose recording is older than keep_days.

    Transcript lines and journal state are untouched. Returns how many
    recording directories were removed.
    """
    if keep_days is None or keep_days < 1:
        return 0
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=keep_days)
    removed = 0
    for d in list(inbox_dir().iterdir()):
        if not d.is_dir():
            continue
        meta = dump_meta(d)
        raw = str(meta.get("received_at") or "")
        try:
            when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            try:
                when = datetime.fromtimestamp(d.stat().st_mtime, tz=timezone.utc)
            except OSError:
                continue
        if when < cutoff:
            shutil_rmtree(d)
            removed += 1
    return removed


def shutil_rmtree(d: Path) -> None:
    import shutil

    try:
        shutil.rmtree(d, ignore_errors=True)
    except OSError:
        pass


# -- journal state ------------------------------------------------------------

def state_path() -> Path:
    return data_dir() / "journal-state.json"


def load_state() -> dict[str, Any]:
    try:
        obj = json.loads(state_path().read_text())
        if isinstance(obj, dict):
            obj.setdefault("daily", {})
            obj.setdefault("weekly", {})
            obj.setdefault("monthly", {})
            obj.setdefault("yearly", {})
            return obj
    except (OSError, ValueError):
        pass
    return {"daily": {}, "weekly": {}, "monthly": {}, "yearly": {}}


def save_state(state: dict[str, Any]) -> None:
    p = state_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, p)


def slug(text: str, limit: int = 60) -> str:
    s = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE).strip()
    s = re.sub(r"[\s_-]+", " ", s).strip()
    return s[:limit].strip() or "journal"


def sanitize_title(s: str) -> str:
    """Filename-safe one-line title (no path separators or Obsidian link chars)."""
    s = re.sub(r"[\\/:*?\"<>|#^\[\]]+", "", s)
    s = re.sub(r"\s+", " ", s).strip().strip(". ")
    return s[:80] or "Journal"
