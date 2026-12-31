"""Hermes Murmur - a Hermes voice journal.

What happens on a fresh install, in order:

1. `register(ctx)` reads the plugin's settings (all optional; defaults come from
   the Hermes install), creates the device token and starts listening on 8766.
2. A device (TicListen, the ESP32 watch, or anything speaking the same contract)
   posts a WAV to /notes/v1. It is written to the inbox and answered 202.
3. A worker transcribes it with the speech-to-text Hermes is configured to use
   and files the transcript for that local day.
4. The journal ticker builds the day's entry (narrative + detailed sections) at
   `daily_time`, plus the weekly, monthly and yearly summaries as they close.

The server also starts on the first session, so a user who never runs a CLI
command still gets a working journal. Two Hermes processes never fight over the
port: the second one notices the bind failed and leaves the first to serve.
"""

from __future__ import annotations

import logging
from typing import Any

from . import cli as _cli
from . import config as _config
from . import journal as _journal
from . import server as _server
from . import store as _store

log = logging.getLogger("hermes-murmur")

STATE: dict[str, Any] = {"ctx": None, "settings": None, "server": None}


def _settings():
    if STATE["settings"] is None and STATE["ctx"] is not None:
        STATE["settings"] = _config.load(STATE["ctx"])
    return STATE["settings"]


def endpoint() -> _server.MurmurServer | None:
    """The live server, starting it if the plugin is enabled and it is not up yet."""
    if STATE["server"] is None and STATE["ctx"] is not None:
        s = _settings()
        STATE["server"] = _server.MurmurServer(
            ctx=STATE["ctx"], settings=s, token=_store.token()
        )
        STATE["server"].start()
    return STATE["server"]


def _tool_status() -> dict[str, Any]:
    """Is the endpoint listening, where does the journal go, what is waiting?"""
    s = _settings()
    srv = endpoint()
    counts = _journal.summary_counts(s) if s is not None else {}
    return {
        "listening": bool(srv and srv.status()["listening"]),
        "address": srv.status()["address"] if srv else "",
        "pending_transcription": len(_store.pending()),
        "transcribed_this_run": srv.transcribed if srv else 0,
        "last_error": srv.last_error if srv else "",
        "journal_folder": str(s.vault_dir),
        "speech_to_text": s.stt_model or s.hermes_defaults.get("stt_model") or "Hermes default",
        "journal_model": s.journal_model or s.hermes_defaults.get("model") or "Hermes active model",
        "timezone": s.timezone or "host local",
        "daily_time": s.daily_time,
        "weekly_close": f"{s.weekly_day} {s.weekly_time}",
        "notes": counts,
        "token_hint": "run `hermes murmur token` to print the device token",
    }


def _tool_journal(date: str | None = None) -> dict[str, Any]:
    """Show journal state, or regenerate one day (and the rollups that cover it)."""
    ctx = STATE["ctx"]
    s = _settings()
    if date:
        try:
            out = _journal.regenerate_date(ctx, s, date)
        except Exception as exc:  # noqa: BLE001 - report, do not crash the tool
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": not out["errors"], **out}
    state = _store.load_state()
    daily = sorted(state.get("daily", {}).items())[-10:]
    return {
        "journal_folder": str(s.vault_dir),
        "counts": _journal.summary_counts(s),
        "recent_daily": [{"date": d, "note": (i or {}).get("note", ""),
                          "one_line": (i or {}).get("one_line", "")} for d, i in daily],
    }


def _configure(**changes: Any) -> dict[str, Any]:
    """Persist the plugin's settings, then re-read them so the answer is the new truth."""
    ctx = STATE["ctx"]
    allowed = ("vault_dir", "stt_model", "stt_language", "journal_model", "timezone",
               "daily_time", "weekly_day", "weekly_time", "keep_audio_days", "port",
               "auto_summaries", "voice_tone", "host")
    changed = {}
    for key in allowed:
        value = changes.get(key)
        if value is None:
            continue
        try:
            ctx.set_config(key, value)
            changed[key] = value
        except Exception as exc:  # noqa: BLE001 - a read-only config is not a crash
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "changed": changed}
    STATE["settings"] = None
    return {"ok": True, "changed": changed, "now": _tool_status(),
            "note": "Restart the gateway or session if the endpoint is already listening."}


def _on_session_start(**_kw: Any) -> None:
    """Start the endpoint with the first real session, unless the user said not to."""
    try:
        s = _settings()
        if s is not None and s.auto_start:
            endpoint()
    except Exception as exc:  # noqa: BLE001 - never let this break a session
        log.debug("murmur endpoint not started: %s", exc)


def register(ctx: Any) -> None:
    STATE["ctx"] = ctx
    STATE["settings"] = _config.load(ctx)

    ctx.register_tool(
        name="murmur_status",
        toolset="murmur",
        description=("Status of the Hermes Murmur voice journal: whether the upload endpoint "
                     "is listening, its address, pending clips, where journal notes are "
                     "written, and which speech-to-text and journal models are in use."),
        schema={"type": "object", "properties": {}},
        handler=lambda **_a: _tool_status(),
    )
    ctx.register_tool(
        name="murmur_token",
        toolset="murmur",
        description=("The device token a watch or voice-note device must send as "
                     "X-Gadget-Token, and where to enter it. Use when the user asks how "
                     "to connect a device."),
        schema={"type": "object", "properties": {}},
        handler=lambda **_a: {"token": _store.token(),
                              "endpoint": f"http://<this-host>:{(_settings()).port}/notes/v1",
                              "header": "X-Gadget-Token"},
    )
    ctx.register_tool(
        name="murmur_journal",
        toolset="murmur",
        description=("Show the voice journal state, or regenerate one local date (and the "
                     "weekly/monthly/yearly rollups that cover it) with the user's model."),
        schema={
            "type": "object",
            "properties": {
                "date": {"type": "string",
                         "description": "Local date YYYY-MM-DD to regenerate; omit to show state."},
            },
        },
        handler=lambda date=None, **_a: _tool_journal(date),
    )
    ctx.register_tool(
        name="murmur_configure",
        toolset="murmur",
        description=("Change where the voice journal is written or how it is generated. Only "
                     "pass the fields the user asked to change. Empty string resets a field "
                     "to the default."),
        schema={
            "type": "object",
            "properties": {
                "vault_dir": {"type": "string", "description": "Journal root folder"},
                "stt_model": {"type": "string", "description": "Speech-to-text model, '' = Hermes default"},
                "journal_model": {"type": "string", "description": "Journal model, '' = active model"},
                "timezone": {"type": "string", "description": "IANA timezone, '' = host local"},
                "daily_time": {"type": "string", "description": "When the day closes, HH:MM local"},
                "weekly_day": {"type": "string", "enum": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]},
                "weekly_time": {"type": "string", "description": "When the week closes, HH:MM local"},
                "keep_audio_days": {"type": "integer", "description": "Days to keep WAVs (transcripts stay)"},
                "port": {"type": "integer", "description": "Port devices upload to"},
                "auto_summaries": {"type": "boolean", "description": "Write weekly/monthly/yearly rollups"},
                "voice_tone": {"type": "string", "description": "Optional style sample for the journal voice"},
            },
        },
        handler=_configure,
    )

    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_cli_command(
        name="murmur",
        help="Hermes Murmur voice journal: setup, token, serve, journal, rebuild",
        setup_fn=_cli.setup_parser,
        handler_fn=_cli.handle,
    )

    # Start now too: a gateway that is already running never fires on_session_start
    # for this plugin, and the endpoint is the whole point of it.
    s = STATE["settings"]
    if s is not None and s.auto_start:
        try:
            endpoint()
        except Exception as exc:  # noqa: BLE001
            log.warning("murmur endpoint did not start: %s", exc)
