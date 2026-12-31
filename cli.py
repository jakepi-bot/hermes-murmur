"""`hermes murmur ...` - the commands a user actually needs.

    hermes murmur setup       answer the questions, done
    hermes murmur status      is it listening, where does the journal go
    hermes murmur token       the token to type into the device
    hermes murmur serve       run in the foreground (systemd, launchd, Task Scheduler)
    hermes murmur process     transcribe anything waiting in the inbox
    hermes murmur journal     build what is due now (or --date YYYY-MM-DD / --rebuild)
    hermes murmur test FILE   push a wav through transcription only
    hermes murmur service     print a service unit for this Hermes install
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any


def _state():
    from . import STATE

    return STATE


def setup_parser(subparser: argparse.ArgumentParser) -> None:
    subs = subparser.add_subparsers(dest="murmur_command")
    subs.add_parser("status", help="Is the endpoint listening, and where does the journal go")
    subs.add_parser("token", help="Print the device token (type it into the device once)")
    subs.add_parser("setup", help="Choose the journal folder, models and schedule, interactively")
    subs.add_parser("rotate-token", help="Make a new device token; devices must be updated")

    p_serve = subs.add_parser("serve", help="Run the endpoint in the foreground")
    p_serve.add_argument("--host", default="", help="Bind address (default from config)")
    p_serve.add_argument("--port", type=int, default=0, help="Port (default from config)")

    subs.add_parser("process", help="Transcribe clips waiting in the inbox")

    p_j = subs.add_parser("journal", help="Build whatever journal entries are due now")
    p_j.add_argument("--date", default="", help="Regenerate one local date (YYYY-MM-DD)")
    p_j.add_argument("--rebuild", action="store_true",
                     help="Regenerate all dailies from transcripts, then every rollup")
    p_j.add_argument("--daily-only", action="store_true",
                     help="With --date, rebuild only that day (no rollups)")

    p_test = subs.add_parser("test", help="Run one wav file through transcription")
    p_test.add_argument("file", help="Path to a .wav recording")

    p_svc = subs.add_parser("service", help="Print a service file for this Hermes install")
    p_svc.add_argument("kind", nargs="?", default="systemd",
                       choices=["systemd", "launchd", "windows"], help="Which one to print")
    subparser.set_defaults(func=handle)


def _settings():
    from . import _settings as get

    return get()


def _fmt_status() -> str:
    from . import config, endpoint, journal, store

    s = _settings()
    srv = endpoint()
    st = srv.status() if srv else {"listening": False, "address": f"{s.host}:{s.port}",
                                   "pending": 0, "transcribed": 0, "last_error": ""}
    counts = journal.summary_counts(s)
    state = "listening" if st["listening"] else "not listening"
    lines = [
        f"endpoint      : {st['address']} ({state})",
        f"clips waiting : {len(store.pending())}",
        f"transcribed   : {st.get('transcribed', 0)} this run",
        f"journal       : {counts['daily']} daily, {counts['weekly']} weekly, "
        f"{counts['monthly']} monthly, {counts['yearly']} yearly",
    ]
    if st.get("last_error"):
        lines.append(f"last error    : {st['last_error']}")
    lines.append("")
    lines.append(config.describe(s).rstrip())
    return "\n".join(lines)


def cmd_status(_a: argparse.Namespace) -> int:
    print(_fmt_status())
    return 0


def cmd_token(_a: argparse.Namespace) -> int:
    from . import store

    print(store.token())
    print("\nEnter this on the device as its gadget token (TicListen setup screen, "
          "or the ESP32 watch: Settings > Hermes notes).", file=sys.stderr)
    return 0


def cmd_rotate(_a: argparse.Namespace) -> int:
    from . import store

    print(store.rotate_token())
    print("\nNew token generated. Update it on the device, or uploads will be refused.",
          file=sys.stderr)
    return 0


def cmd_setup(_a: argparse.Namespace) -> int:
    """Interactive; sensible defaults on every question."""
    ctx = _state()["ctx"]
    s = _settings()
    print("Hermes Murmur setup. Press Enter to accept each default.\n")

    def ask(prompt: str, current: str) -> str:
        print(f"{prompt}\n  [{current}]")
        try:
            got = input("> ").strip()
        except EOFError:
            got = ""
        return got or current

    vault = ask("Where should the journal be written? (a folder in your Obsidian vault)",
                str(s.vault_dir))
    stt = ask("Speech-to-text model (blank = use this Hermes install's setting)",
              s.stt_model or s.hermes_defaults.get("stt_model") or "")
    model = ask("Journal model (blank = the model this Hermes is using)",
                s.journal_model or s.hermes_defaults.get("model") or "")
    tz = ask("Timezone (IANA name, blank = host local)", s.timezone or "")
    daily = ask("Time the day closes, HH:MM local", s.daily_time)
    wday = ask("Day the week closes (mon..sun)", s.weekly_day)

    if ctx is not None:
        ctx.set_config("vault_dir", vault)
        ctx.set_config("stt_model", stt)
        ctx.set_config("journal_model", model)
        ctx.set_config("timezone", tz)
        ctx.set_config("daily_time", daily)
        ctx.set_config("weekly_day", wday)
    print("\nSaved. `hermes murmur status` shows the result.")
    print("Restart the gateway (or your session) if it was already running.")
    return 0


def cmd_serve(a: argparse.Namespace) -> int:
    from . import _settings as get, endpoint, store

    s = get()
    if a.host:
        s.host = a.host
    if a.port:
        s.port = a.port
    srv = _state()["server"]
    if srv is None:
        from . import STATE

        STATE["server"] = srv = endpoint()
    if srv is None or not srv.status()["listening"]:
        print(f"Could not listen on {s.host}:{s.port}: "
              f"{srv.last_error if srv else 'plugin not registered'}", file=sys.stderr)
        return 1
    print(f"Listening on {s.host}:{s.port}. Journal goes to {s.vault_dir}.")
    print(f"Device token: {store.token()}")
    print("Ctrl-C to stop.")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        print("\nStopped.")
        srv.stop()
    return 0


def cmd_process(_a: argparse.Namespace) -> int:
    from . import pipeline

    results = pipeline.drain_pending(_state()["ctx"], _settings())
    if not results:
        print("Nothing waiting.")
        return 0
    for r in results:
        mark = "ok  " if r.ok else "fail"
        print(f"{mark} {r.memo_dir.name}: {r.date or '; '.join(r.problems)}")
    return 0 if all(r.ok for r in results) else 1


def cmd_journal(a: argparse.Namespace) -> int:
    from . import journal

    if a.rebuild:
        out = journal.rebuild(_state()["ctx"], _settings())
    elif a.date:
        out = journal.regenerate_date(_state()["ctx"], _settings(), a.date,
                                      daily_only=bool(getattr(a, "daily_only", False)))
    else:
        out = journal.run_due(_state()["ctx"], _settings())
    print(json.dumps(out, indent=2))
    return 0 if not out.get("errors") else 1


def cmd_test(a: argparse.Namespace) -> int:
    from . import pipeline, store

    path = Path(a.file).expanduser()
    if not path.exists():
        print(f"No such file: {path}", file=sys.stderr)
        return 1
    if path.read_bytes()[:4] != b"RIFF":
        print("That is not a WAV file.", file=sys.stderr)
        return 1
    memo_dir = store.store_recording(path.read_bytes(), {
        "device_id": "cli-test", "recorded_at": "", "duration_seconds": "",
    }, source_name=path.name)
    out = pipeline.process(_state()["ctx"], _settings(), memo_dir)
    print(json.dumps(out.as_dict(), indent=2))
    return 0 if out.ok else 1


def cmd_service(a: argparse.Namespace) -> int:
    from . import store

    data = store.data_dir()
    if a.kind == "systemd":
        print(f"""[Unit]
Description=Hermes Murmur voice-journal endpoint
After=network-online.target

[Service]
Type=simple
ExecStart=hermes murmur serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target""")
    elif a.kind == "launchd":
        print("""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.hermes.murmur</string>
  <key>ProgramArguments</key>
  <array><string>/usr/local/bin/hermes</string><string>murmur</string><string>serve</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>""")
    else:
        print(f"""REM Save as %APPDATA%\\Hermes\\murmur-endpoint.cmd, then in Task Scheduler
REM create a task: run at logon, "hermes murmur serve", restart on failure.
hermes murmur serve
REM state lives in: {data}""")
    return 0


def handle(args: argparse.Namespace) -> int:
    cmd = getattr(args, "murmur_command", None)
    if cmd == "setup":
        return cmd_setup(args)
    if cmd == "token":
        return cmd_token(args)
    if cmd == "rotate-token":
        return cmd_rotate(args)
    if cmd == "serve":
        return cmd_serve(args)
    if cmd == "process":
        return cmd_process(args)
    if cmd == "journal":
        return cmd_journal(args)
    if cmd == "test":
        return cmd_test(args)
    if cmd == "service":
        return cmd_service(args)
    print(_fmt_status())
    return 0
