# AGENTS.md — hermes-murmur

A Hermes plugin that turns wearable voice clips into an Obsidian voice journal:
a small HTTP endpoint accepts `POST /notes/v1` WAV uploads, transcribes each
clip with the speech-to-text this Hermes install already uses, and writes a
daily narrative entry plus weekly, monthly and yearly rollups.

**Repo class: Public** — code and releases go to GitHub. Pure Python 3 standard
library (no third-party dependencies); requires Hermes `>=0.21.6`.

## Commands

```bash
# Tests (stdlib unittest, fully offline, ~1 s) — must pass before committing
python3 -m unittest discover -s tests

# Syntax check
python3 -m py_compile *.py

# CLI surface (once installed with: hermes plugins install <repo> --enable)
hermes murmur status        # endpoint, pending clips, journal folder
hermes murmur token         # print the device token (type into a device)
hermes murmur setup         # interactive: journal folder, models, schedules
hermes murmur serve         # foreground endpoint (systemd/launchd/Task Scheduler)
hermes murmur process       # transcribe clips waiting in the inbox
hermes murmur journal       # build whatever is due now
hermes murmur journal --date YYYY-MM-DD | --rebuild
hermes murmur test FILE.wav # push one WAV through transcription
hermes murmur service systemd|launchd|windows
```

Use temp dirs (or `MURMUR_DATA_DIR`) in any manual test — never point a test
run at a real vault or data directory.

## Project structure

- `plugin.yaml` — plugin manifest (name, version `0.3.1`, tools, hooks)
- `__init__.py` — plugin registration, tools `murmur_*`, session hook
- `cli.py` — `hermes murmur` subcommands
- `config.py` — settings; defaults derived from the Hermes install
- `server.py` — HTTP endpoint: `POST /notes/v1`, `GET /health` (port 8766)
- `store.py` — data dir, token, inbox/transcripts/journal state on disk
- `pipeline.py` — inbox → transcribe → generate → journal
- `transcribe.py` — WAV → text via Hermes STT
- `generate.py` — daily narrative via LLM (JSON `{one_line, body}` + retry)
- `extensions.py` — optional local hooks (`murmur_transcript`, `murmur_daily`, `murmur_rollup`, `murmur_render`) from `<data dir>/extensions/*.py` or the `extensions` setting
- `journal.py` — daily/weekly/monthly/yearly paths, schedules and catch-up
- `tests/test_plugin.py` — the whole test suite (14 tests, incl. extensions)

## Testing

- `python3 -m unittest discover -s tests` — 14 tests, offline, no network or
  real Hermes needed. They cover the endpoint contract, token/state handling,
  inbox processing, generation validation and journal scheduling.
- When touching the HTTP contract, verify status codes explicitly: `202`
  accepted, `401` bad/missing `X-Gadget-Token`, `413` over 16 MB, `415` non-WAV.

## Conventions

- **Stdlib only** — do not add pip dependencies (`python_dependencies: []`).
- **Keep the upload contract stable**: `POST /notes/v1`, multipart `audio`
  WAV, fields `device_id`/`recorded_at`/`duration_seconds`, header
  `X-Gadget-Token`, responses `202`/`401`/`413`/`415`, `GET /health` →
  `{"status":"ok","pending":N,...}`. Existing devices depend on it.
- **Journal paths** (under `vault_dir`): `Daily Notes/YYYY/MM/YYYY-MM-DD <title>.md`,
  `Weekly Summary/YYYY/YYYY-Www.md`, `Monthly Summary/YYYY/YYYY-MM.md`,
  `Yearly Summary/YYYY.md`. Daily notes have a narrative block then
  `## Conversations and context`, `## People and topics`,
  `## Follow-ups and commitments`.
- **Fail soft**: a bad clip/LLM reply logs and marks `failed.json`, never breaks
  plugin registration or the server loop.
- **Secrets/state**: token file is `0600`; never log token values or transcript
  contents; audio is deleted after `keep_audio_days` (transcripts are kept).
- Style example (from `store.py`) — small functions, explicit types, no
  third-party helpers:

```python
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
```

## Git workflow

- `main` is the source of truth; run `git status --short` and
  `git log @{u}..HEAD` before finishing; push so the work is not left local.
- Never rewrite/force-push `main` on a published repo.
- Commit identity for releases: `jakepi-bot <jakepi-bot@users.noreply.github.com>`.
- Releases: bump `version` in `plugin.yaml`, commit, tag `vX.Y.Z`, publish a
  GitHub release with notes (no binary artifact).

## Boundaries

- ✅ **Always:** keep tests offline and passing; preserve the HTTP contract and
  on-disk inbox/meta format; update README when CLI output/behaviour changes.
- ⚠️ **Ask first:** changing the upload API or field names, journal folder
  layout/frontmatter, schedule semantics, adding dependencies, version bumps.
- 🚫 **Never:** commit tokens, real vault paths, personal hostnames/IPs, SSIDs,
  e-mail addresses or private endpoints; commit `__pycache__/`/`.venv/`; send
  audio anywhere other than the user's configured Hermes STT provider.

## Gotchas

- Default upload port is 8766; only one process can bind it — remove/disable any
  older voice endpoint on that port before starting the server.
- Schedules are local-time with catch-up on restart; `journal --date` rebuilds a
  day and its rollups.
- `stt_model`/`journal_model` default to whatever the local Hermes install uses;
  tests stub both, so a green test run does not prove your STT/LLM keys work.
- The private data dir is resolved by `store.data_dir()`: `MURMUR_DATA_DIR`
  wins, else Hermes plugin storage, else `~/.hermes/murmur`.
