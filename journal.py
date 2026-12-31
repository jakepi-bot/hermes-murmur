"""Journal building: transcripts in, Obsidian voice journal out.

Layout under ``settings.vault_dir`` (default ``<vault>/Voice Journal``)::

    Daily Notes/YYYY/MM/YYYY-MM-DD <one_line>.md
    Weekly Summary/YYYY/YYYY-Www.md
    Monthly Summary/YYYY/YYYY-MM.md
    Yearly Summary/YYYY.md

Daily notes carry the journal format: one continuous first-person narrative
block followed by ``## Conversations and context``, ``## People and topics`` and
``## Follow-ups and commitments``. Weekly, monthly and yearly notes are plain
prose rollups.

Schedules are local-time: a day closes at ``daily_time``; the week closes on
``weekly_day`` at ``weekly_time``; months and years close at month/year end.
Missed runs catch up on the next tick. ``rebuild`` regenerates closed rollups.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import date as date_cls, datetime, time as time_cls, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from . import extensions, generate, store, transcribe

log = logging.getLogger("hermes-murmur")

PROMPT_VERSION = "1"
DATES = "%Y-%m-%d"

WEEKDAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


# -- time helpers -------------------------------------------------------------

def local_tz(settings) -> Any:
    if getattr(settings, "timezone", ""):
        try:
            return ZoneInfo(settings.timezone)
        except Exception:  # noqa: BLE001 - bad config falls back to host local
            pass
    return datetime.now().astimezone().tzinfo


def parse_dt(raw: str) -> datetime | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def local_date_of(entry: dict, tz: Any) -> str:
    """Local calendar date for a transcript entry (the wake-date rule lives here)."""
    local = parse_dt(str(entry.get("captured_at") or ""))
    if local is None:
        return str(entry.get("date") or "")
    return local.astimezone(tz).strftime(DATES)


def _parse_hhmm(raw: str, fallback: str) -> time_cls:
    for value in (raw, fallback):
        m = re.match(r"^(\d{1,2}):(\d{2})$", str(value or "").strip())
        if m:
            try:
                return time_cls(int(m.group(1)), int(m.group(2)))
            except ValueError:
                pass
    return time_cls(23, 30)


# -- note writing helpers -----------------------------------------------------

def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _yaml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, list):
        return "[" + ", ".join(_yaml_value(x) for x in v) + "]"
    s = str(v)
    if s == "" or re.search(r"[:#\[\]{},&*!?|>'\"%@`-]", s) or s != s.strip():
        return json.dumps(s)
    return s


def note_frontmatter(fields: dict[str, Any]) -> str:
    lines = ["---"]
    for key, value in fields.items():
        lines.append(f"{key}: {_yaml_value(value)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _hash(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


# -- input builders -----------------------------------------------------------

def build_daily_input(date: str, entries: list[dict], tz: Any) -> str:
    d = date_cls.fromisoformat(date)
    parts = [f"# Journal input for {date} ({d.strftime('%A')})", ""]
    parts += ["## Transcripts (chronological)", ""]
    if entries:
        for e in entries:
            local = parse_dt(str(e.get("captured_at") or ""))
            when = local.astimezone(tz).strftime("%H:%M:%S") if local else "unknown time"
            dur = e.get("duration_seconds", 0)
            parts += [f"### {when} ({dur}s) [{e.get('id', '')}]", ""]
            parts += [str(e.get("transcript") or "").strip() or "(no transcript)", ""]
    else:
        parts += ["None.", ""]
    return "\n".join(parts).rstrip() + "\n"


def build_rollup_input(title: str, files: list[Path]) -> str:
    parts = [f"# Journal input for {title}", ""]
    for p in files:
        try:
            text = p.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        parts += [f"## [[{p.stem}]]", "", text, ""]
    return "\n".join(parts).rstrip() + "\n"


# -- paths --------------------------------------------------------------------

def daily_path(vault: Path, d: date_cls, one_line: str) -> Path:
    return (vault / "Daily Notes" / d.strftime("%Y") / d.strftime("%m") /
            f"{d.strftime(DATES)} {store.sanitize_title(one_line)}.md")


def weekly_path(vault: Path, isoyear: int, week: int) -> Path:
    return vault / "Weekly Summary" / str(isoyear) / f"{isoyear}-W{week:02d}.md"


def monthly_path(vault: Path, month: str) -> Path:
    return vault / "Monthly Summary" / month[:4] / f"{month}.md"


def yearly_path(vault: Path, year: str) -> Path:
    return vault / "Yearly Summary" / f"{year}.md"


# -- writers ------------------------------------------------------------------

def write_daily(settings, state: dict, date: str, one_line: str, body: str,
                clips: int, digest: str, extra_frontmatter: dict | None = None,
                append_body: str = "") -> Path:
    d = date_cls.fromisoformat(date)
    path = daily_path(settings.vault_dir, d, one_line)
    fields: dict[str, Any] = {
        "date": date,
        "type": "daily",
        "one_line": one_line,
        "clips": clips,
        "sources_hash": digest,
        "tags": ["journal", "daily"],
    }
    if extra_frontmatter:
        fields.update(extra_frontmatter)
    full_body = body.strip()
    if append_body.strip():
        full_body += "\n\n" + append_body.strip()
    default_text = note_frontmatter(fields) + f"# {date} - {one_line}\n\n{full_body}\n"
    text = extensions.render({
        "kind": "daily", "key": date, "fields": fields, "body": full_body,
        "default_text": default_text, "settings": settings, "state": state,
    }, settings, store.data_dir()) or default_text
    old: list[Path] = []
    if path.parent.exists():
        old = [p for p in path.parent.glob(date + " *.md") if p != path]
    atomic_write(path, text)
    for p in old:
        try:
            p.unlink()
        except OSError:
            pass
    state.setdefault("daily", {})[date] = {
        "one_line": one_line, "note": str(path), "sources_hash": digest,
    }
    store.save_state(state)
    log.info("daily %s -> %s", date, path.name)
    return path


def write_rollup(settings, state: dict, kind: str, key: str, path: Path,
                 one_line: str, body: str, digest: str, extra: dict,
                 extra_frontmatter: dict | None = None, append_body: str = "") -> Path:
    extra_fields = dict(extra)
    fields = {
        **{k: extra_fields[k] for k in ("date", "week", "month", "year") if k in extra_fields},
        "type": kind,
        "one_line": one_line,
        "sources_hash": digest,
        "tags": ["journal", kind],
    }
    if extra_frontmatter:
        fields.update(extra_frontmatter)
    full_body = body.strip()
    if append_body.strip():
        full_body += "\n\n" + append_body.strip()
    default_text = note_frontmatter(fields) + f"# {key} - {one_line}\n\n{full_body}\n"
    text = extensions.render({
        "kind": kind, "key": key, "fields": fields, "body": full_body,
        "default_text": default_text, "settings": settings, "state": state,
    }, settings, store.data_dir()) or default_text
    atomic_write(path, text)
    state.setdefault(kind, {})[key] = {
        "one_line": one_line, "note": str(path), "sources_hash": digest,
    }
    store.save_state(state)
    log.info("%s %s -> %s", kind, key, path.name)
    return path


def _is_pinned(info: Any) -> bool:
    """Migrated notes are kept as written; only an explicit force/--date rewrites them."""
    return isinstance(info, dict) and bool(info.get("pinned"))


# -- failure bookkeeping ------------------------------------------------------

def _marked_recently(state: dict, group: str, key: str, minutes: int = 30) -> bool:
    info = state.get(group, {}).get(key, {})
    failed = parse_dt(str(info.get("failed_at") or "")) if isinstance(info, dict) else None
    return bool(failed and (datetime.now(timezone.utc) - failed) < timedelta(minutes=minutes))


def _mark_failed(state: dict, group: str, key: str, error: str) -> None:
    slot = state.setdefault(group, {}).setdefault(key, {})
    if isinstance(slot, dict):
        slot["error"] = error
        slot["failed_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    store.save_state(state)


def _clear_failed(state: dict, group: str, key: str) -> None:
    slot = state.get(group, {}).get(key)
    if isinstance(slot, dict):
        slot.pop("error", None)
        slot.pop("failed_at", None)


# -- daily --------------------------------------------------------------------

def generate_daily(ctx: Any, settings, state: dict, date: str, force: bool = False) -> str:
    """Generate one daily entry. Returns 'written' | 'skipped' | 'error: ...'."""
    entries = store.transcripts_for(date)
    if not entries and not force:
        return "skipped"
    tz = local_tz(settings)
    base_inp = build_daily_input(date, entries, tz)
    info = state.get("daily", {}).get(date, {})
    note = info.get("note") if isinstance(info, dict) else ""
    if not force and _is_pinned(info) and (not note or Path(note).exists()):
        return "skipped"
    ext = extensions.run("daily", {
        "kind": "daily", "key": date, "date": date, "entries": entries,
        "state": state, "settings": settings, "vault_dir": str(settings.vault_dir),
        "data_dir": str(store.data_dir()), "default_input": base_inp,
        "default_rules": generate.RULES["daily"],
    }, settings, store.data_dir())
    inp = str(ext.get("input") or base_inp)
    rules = str(ext.get("rules") or "")
    extra_fm = ext.get("frontmatter")
    extra_fm = dict(extra_fm) if isinstance(extra_fm, dict) else {}
    append_body = str(ext.get("append_body") or "")
    digest = _hash(PROMPT_VERSION, "daily", date, inp, rules,
                   json.dumps(extra_fm, sort_keys=True, default=str), str(ext.get("digest") or ""))
    if not force and info.get("sources_hash") == digest and note and Path(note).exists():
        return "skipped"
    if not force and _marked_recently(state, "daily", date):
        return "skipped"
    got = generate.generate(ctx, "daily", inp, model=settings.journal_model,
                            voice_tone=settings.voice_tone, rules=rules)
    if not got.ok:
        _mark_failed(state, "daily", date, got.error)
        return f"error: {got.error}"
    _clear_failed(state, "daily", date)
    write_daily(settings, state, date, got.one_line, got.body, len(entries), digest,
                extra_frontmatter=extra_fm, append_body=append_body)
    return "written"


# -- ISO weeks / months / years ----------------------------------------------

def iso_week(d: date_cls) -> tuple[int, int]:
    iso = d.isocalendar()
    return iso[0], iso[1]


def week_dates(isoyear: int, week: int) -> list[date_cls]:
    start = date_cls.fromisocalendar(isoyear, week, 1)
    return [start + timedelta(days=i) for i in range(7)]


def _daily_files_for(state: dict, dates: list[date_cls]) -> list[Path]:
    out = []
    for d in dates:
        info = state.get("daily", {}).get(d.strftime(DATES), {})
        note = info.get("note") if isinstance(info, dict) else ""
        if note and Path(note).exists():
            out.append(Path(note))
    return out


def generate_week(ctx: Any, settings, state: dict, isoyear: int, week: int,
                  force: bool = False) -> str:
    dates = week_dates(isoyear, week)
    files = _daily_files_for(state, dates)
    if not files:
        return "skipped"
    key = f"{isoyear}-W{week:02d}"
    info = state.get("weekly", {}).get(key, {})
    if not force and _is_pinned(info) and (not info.get("note") or Path(info["note"]).exists()):
        return "skipped"
    base_inp = build_rollup_input(f"week {key} ({dates[0].strftime(DATES)} to {dates[-1].strftime(DATES)})", files)
    ext = extensions.run("rollup", {
        "kind": "weekly", "key": key, "files": [str(p) for p in files],
        "dates": [d.strftime(DATES) for d in dates], "state": state, "settings": settings,
        "vault_dir": str(settings.vault_dir), "data_dir": str(store.data_dir()),
        "default_input": base_inp, "default_rules": generate.RULES["weekly"],
    }, settings, store.data_dir())
    inp = str(ext.get("input") or base_inp)
    rules = str(ext.get("rules") or "")
    extra_fm = ext.get("frontmatter")
    extra_fm = dict(extra_fm) if isinstance(extra_fm, dict) else {}
    append_body = str(ext.get("append_body") or "")
    digest = _hash(PROMPT_VERSION, "weekly", key, inp, rules,
                   json.dumps(extra_fm, sort_keys=True, default=str), str(ext.get("digest") or ""))
    if not force and info.get("sources_hash") == digest and info.get("note") and Path(info["note"]).exists():
        return "skipped"
    if not force and _marked_recently(state, "weekly", key):
        return "skipped"
    got = generate.generate(ctx, "weekly", inp, model=settings.journal_model,
                            voice_tone=settings.voice_tone, rules=rules)
    if not got.ok:
        _mark_failed(state, "weekly", key, got.error)
        return f"error: {got.error}"
    _clear_failed(state, "weekly", key)
    write_rollup(settings, state, "weekly", key, weekly_path(settings.vault_dir, isoyear, week),
                 got.one_line, got.body, digest,
                 {"week": key, "date": dates[-1].strftime(DATES), "heading": key},
                 extra_frontmatter=extra_fm, append_body=append_body)
    return "written"


def generate_month(ctx: Any, settings, state: dict, month: str, force: bool = False) -> str:
    dates = [date_cls.fromisoformat(d) for d in sorted(state.get("daily", {}))
             if d.startswith(month)]
    files = _daily_files_for(state, dates)
    if not files:
        return "skipped"
    info = state.get("monthly", {}).get(month, {})
    if not force and _is_pinned(info) and (not info.get("note") or Path(info["note"]).exists()):
        return "skipped"
    base_inp = build_rollup_input(f"month {month}", files)
    ext = extensions.run("rollup", {
        "kind": "monthly", "key": month, "files": [str(p) for p in files],
        "state": state, "settings": settings, "vault_dir": str(settings.vault_dir),
        "data_dir": str(store.data_dir()), "default_input": base_inp,
        "default_rules": generate.RULES["monthly"],
    }, settings, store.data_dir())
    inp = str(ext.get("input") or base_inp)
    rules = str(ext.get("rules") or "")
    extra_fm = ext.get("frontmatter")
    extra_fm = dict(extra_fm) if isinstance(extra_fm, dict) else {}
    append_body = str(ext.get("append_body") or "")
    digest = _hash(PROMPT_VERSION, "monthly", month, inp, rules,
                   json.dumps(extra_fm, sort_keys=True, default=str), str(ext.get("digest") or ""))
    if not force and info.get("sources_hash") == digest and info.get("note") and Path(info["note"]).exists():
        return "skipped"
    if not force and _marked_recently(state, "monthly", month):
        return "skipped"
    got = generate.generate(ctx, "monthly", inp, model=settings.journal_model,
                            voice_tone=settings.voice_tone, rules=rules)
    if not got.ok:
        _mark_failed(state, "monthly", month, got.error)
        return f"error: {got.error}"
    _clear_failed(state, "monthly", month)
    write_rollup(settings, state, "monthly", month, monthly_path(settings.vault_dir, month),
                 got.one_line, got.body, digest, {"month": month, "heading": month},
                 extra_frontmatter=extra_fm, append_body=append_body)
    return "written"


def generate_year(ctx: Any, settings, state: dict, year: str, force: bool = False) -> str:
    files = []
    for month, info in sorted(state.get("monthly", {}).items()):
        if not month.startswith(year) or not isinstance(info, dict):
            continue
        note = info.get("note") or ""
        if note and Path(note).exists():
            files.append(Path(note))
    if not files:
        return "skipped"
    info = state.get("yearly", {}).get(year, {})
    if not force and _is_pinned(info) and (not info.get("note") or Path(info["note"]).exists()):
        return "skipped"
    base_inp = build_rollup_input(f"year {year}", files)
    ext = extensions.run("rollup", {
        "kind": "yearly", "key": year, "files": [str(p) for p in files],
        "state": state, "settings": settings, "vault_dir": str(settings.vault_dir),
        "data_dir": str(store.data_dir()), "default_input": base_inp,
        "default_rules": generate.RULES["yearly"],
    }, settings, store.data_dir())
    inp = str(ext.get("input") or base_inp)
    rules = str(ext.get("rules") or "")
    extra_fm = ext.get("frontmatter")
    extra_fm = dict(extra_fm) if isinstance(extra_fm, dict) else {}
    append_body = str(ext.get("append_body") or "")
    digest = _hash(PROMPT_VERSION, "yearly", year, inp, rules,
                   json.dumps(extra_fm, sort_keys=True, default=str), str(ext.get("digest") or ""))
    if not force and info.get("sources_hash") == digest and info.get("note") and Path(info["note"]).exists():
        return "skipped"
    if not force and _marked_recently(state, "yearly", year):
        return "skipped"
    got = generate.generate(ctx, "yearly", inp, model=settings.journal_model,
                            voice_tone=settings.voice_tone, rules=rules)
    if not got.ok:
        _mark_failed(state, "yearly", year, got.error)
        return f"error: {got.error}"
    _clear_failed(state, "yearly", year)
    write_rollup(settings, state, "yearly", year, yearly_path(settings.vault_dir, year),
                 got.one_line, got.body, digest, {"year": year, "heading": year},
                 extra_frontmatter=extra_fm, append_body=append_body)
    return "written"


# -- scheduling ---------------------------------------------------------------

def run_due(ctx: Any, settings, now: datetime | None = None) -> dict[str, Any]:
    """Generate everything that is due at ``now`` (local time). Catches up."""
    tz = local_tz(settings)
    now_local = (now or datetime.now(tz)).astimezone(tz)
    today = now_local.date()
    today_s = today.strftime(DATES)
    daily_at = _parse_hhmm(settings.daily_time, "23:30")
    weekly_at = _parse_hhmm(settings.weekly_time, "23:45")
    weekly_day = WEEKDAYS.get(str(settings.weekly_day or "sun")[:3].lower(), 6)

    result: dict[str, Any] = {"daily": [], "weekly": [], "monthly": [], "yearly": [], "errors": []}
    state = store.load_state()

    pruned = store.prune_audio(int(settings.keep_audio_days or 3))
    if pruned:
        result["audio_pruned"] = pruned

    # daily ---------------------------------------------------------------
    for date in store.transcript_dates():
        try:
            d = date_cls.fromisoformat(date)
        except ValueError:
            continue
        if date > today_s:
            continue
        if date == today_s and now_local.time() < daily_at:
            continue
        try:
            outcome = generate_daily(ctx, settings, state, date)
        except Exception as exc:  # noqa: BLE001 - one bad day must not stop the rest
            outcome = f"error: {type(exc).__name__}: {exc}"
            _mark_failed(state, "daily", date, outcome)
        if outcome.startswith("error"):
            result["errors"].append(f"daily {date}: {outcome[7:]}")
        elif outcome == "written":
            result["daily"].append(date)

    if not settings.auto_summaries:
        return result

    # weekly --------------------------------------------------------------
    weekly_keys: set[tuple[int, int]] = set()
    for d in (date_cls.fromisoformat(x) for x in state.get("daily", {}) if _is_date(x)):
        iso = iso_week(d)
        end = week_dates(*iso)[-1]
        if end < today:
            weekly_keys.add(iso)
    if now_local.weekday() == weekly_day and now_local.time() >= weekly_at:
        # roll the week that contains yesterday (on Sunday: this week, now ended)
        weekly_keys.add(iso_week(today - timedelta(days=1)))
    for isoyear, week in sorted(weekly_keys):
        try:
            outcome = generate_week(ctx, settings, state, isoyear, week)
        except Exception as exc:  # noqa: BLE001
            outcome = f"error: {type(exc).__name__}: {exc}"
            _mark_failed(state, "weekly", f"{isoyear}-W{week:02d}", outcome)
        key = f"{isoyear}-W{week:02d}"
        if outcome.startswith("error"):
            result["errors"].append(f"weekly {key}: {outcome[7:]}")
        elif outcome == "written":
            result["weekly"].append(key)

    # monthly -------------------------------------------------------------
    months = {d[:7] for d in state.get("daily", {}) if _is_date(d)}
    for month in sorted(months):
        y, m = int(month[:4]), int(month[5:7])
        next_month = date_cls(y + (1 if m == 12 else 0), 1 if m == 12 else m + 1, 1)
        if next_month <= today:  # month fully over
            try:
                outcome = generate_month(ctx, settings, state, month)
            except Exception as exc:  # noqa: BLE001
                outcome = f"error: {type(exc).__name__}: {exc}"
                _mark_failed(state, "monthly", month, outcome)
            if outcome.startswith("error"):
                result["errors"].append(f"monthly {month}: {outcome[7:]}")
            elif outcome == "written":
                result["monthly"].append(month)

    # yearly --------------------------------------------------------------
    years = {m[:4] for m in state.get("monthly", {})}
    for year in sorted(years):
        if int(year) < today.year:
            try:
                outcome = generate_year(ctx, settings, state, year)
            except Exception as exc:  # noqa: BLE001
                outcome = f"error: {type(exc).__name__}: {exc}"
                _mark_failed(state, "yearly", year, outcome)
            if outcome.startswith("error"):
                result["errors"].append(f"yearly {year}: {outcome[7:]}")
            elif outcome == "written":
                result["yearly"].append(year)

    return result


def _is_date(s: str) -> bool:
    try:
        date_cls.fromisoformat(s)
        return True
    except (ValueError, TypeError):
        return False


def regenerate_date(ctx: Any, settings, date: str, daily_only: bool = False) -> dict[str, Any]:
    """Regenerate one day and (unless daily_only) the rollups that cover it."""
    state = store.load_state()
    out: dict[str, Any] = {"daily": [date], "weekly": [], "monthly": [], "yearly": [], "errors": []}
    outcome = generate_daily(ctx, settings, state, date, force=True)
    if outcome.startswith("error"):
        out["errors"].append(f"daily {date}: {outcome[7:]}")
        return out
    if daily_only:
        return out
    d = date_cls.fromisoformat(date)
    isoyear, week = iso_week(d)
    key = f"{isoyear}-W{week:02d}"
    outcome = generate_week(ctx, settings, state, isoyear, week, force=True)
    if outcome == "written":
        out["weekly"].append(key)
    elif outcome.startswith("error"):
        out["errors"].append(f"weekly {key}: {outcome[7:]}")
    month = date[:7]
    outcome = generate_month(ctx, settings, state, month, force=True)
    if outcome == "written":
        out["monthly"].append(month)
    elif outcome.startswith("error"):
        out["errors"].append(f"monthly {month}: {outcome[7:]}")
    if settings.auto_summaries:
        year = date[:4]
        outcome = generate_year(ctx, settings, state, year, force=True)
        if outcome == "written":
            out["yearly"].append(year)
        elif outcome.startswith("error"):
            out["errors"].append(f"yearly {year}: {outcome[7:]}")
    return out


def rebuild(ctx: Any, settings) -> dict[str, Any]:
    """Regenerate all dailies from transcripts, then every rollup."""
    state = store.load_state()
    out: dict[str, Any] = {"daily": [], "weekly": [], "monthly": [], "yearly": [], "errors": []}
    for date in store.transcript_dates():
        outcome = generate_daily(ctx, settings, state, date, force=True)
        if outcome.startswith("error"):
            out["errors"].append(f"daily {date}: {outcome[7:]}")
        elif outcome == "written":
            out["daily"].append(date)
    weeks: set[tuple[int, int]] = set()
    months: set[str] = set()
    for date in state.get("daily", {}):
        if not _is_date(date):
            continue
        weeks.add(iso_week(date_cls.fromisoformat(date)))
        months.add(date[:7])
    for isoyear, week in sorted(weeks):
        outcome = generate_week(ctx, settings, state, isoyear, week, force=True)
        key = f"{isoyear}-W{week:02d}"
        if outcome == "written":
            out["weekly"].append(key)
        elif outcome.startswith("error"):
            out["errors"].append(f"weekly {key}: {outcome[7:]}")
    for month in sorted(months):
        outcome = generate_month(ctx, settings, state, month, force=True)
        if outcome == "written":
            out["monthly"].append(month)
        elif outcome.startswith("error"):
            out["errors"].append(f"monthly {month}: {outcome[7:]}")
    if settings.auto_summaries:
        for year in sorted({m[:4] for m in state.get("monthly", {})}):
            outcome = generate_year(ctx, settings, state, year, force=True)
            if outcome == "written":
                out["yearly"].append(year)
            elif outcome.startswith("error"):
                out["errors"].append(f"yearly {year}: {outcome[7:]}")
    return out


def summary_counts(settings) -> dict[str, Any]:
    """What exists in the vault right now (for status output)."""
    state = store.load_state()
    return {
        "daily": len(state.get("daily", {})),
        "weekly": len(state.get("weekly", {})),
        "monthly": len(state.get("monthly", {})),
        "yearly": len(state.get("yearly", {})),
        "transcript_days": len(store.transcript_dates()),
    }
