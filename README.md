# Hermes Murmur

A voice journal for [Hermes](https://github.com/NousResearch/hermes-agent).
Wearables and voice-note devices upload short WAV clips to a small local
endpoint; Murmur transcribes them with the speech-to-text your Hermes already
uses and writes an Obsidian journal:

- a **daily entry** in narrative form, followed by detailed sections
  (`## Conversations and context`, `## People and topics`,
  `## Follow-ups and commitments`)
- a **weekly** summary when the week closes
- a **monthly** summary when the month closes
- a **yearly** summary when the year closes

The weekly, monthly and yearly notes are plain prose paragraphs, written from
the notes below them. Everything runs locally against your own models: audio,
transcripts and journal notes stay on your machine.

## Install

```bash
hermes plugins install jakepi-bot/hermes-murmur --enable
hermes murmur status
hermes murmur token
```

Restart the gateway if it was already running (`hermes gateway restart`). The
plugin starts its endpoint on boot (port 8766, all interfaces) and generates a
device token on first start. Type the token into your device's setup screen.

Mutual TLS, accounts and cloud services are not involved. The endpoint requires
the `X-Gadget-Token` header on every upload and refuses anything that is not a
WAV.

## Devices that work with it

Anything that speaks the upload contract (see below). Known implementations:

- **TicListen** — always-listening Wear OS app: `github.com/jakepi-bot/ticlisten`
- **ESP32-S3 watch** — `github.com/jakepi-bot/esp32-s3-watch-os` (settings:
  *Settings → Hermes notes*, URL `http://<your-computer>:8766/notes/v1`)

## Setup

Every setting has a default derived from your Hermes install; the interactive
setup is the easiest path:

```bash
hermes murmur setup
```

Or set keys one by one under `plugins.hermes-murmur.`:

| Key | Default | What it does |
|---|---|---|
| `vault_dir` | your Obsidian vault + `Voice Journal`, else `~/Voice Journal` | Journal root folder |
| `stt_model` | *(Hermes default)* | Speech-to-text model; empty means whatever Hermes is configured to use |
| `journal_model` | *(active model)* | Model that writes journal entries; empty uses the active model |
| `timezone` | host local | IANA timezone for day/week/month boundaries |
| `daily_time` | `23:30` | When the day closes (HH:MM local) |
| `weekly_day` | `sun` | Day the week closes (`mon`..`sun`) |
| `weekly_time` | `23:45` | Time the week closes (HH:MM local) |
| `auto_summaries` | `true` | Write weekly/monthly/yearly rollups |
| `keep_audio_days` | `3` | Days to keep WAV files (transcripts are always kept) |
| `voice_tone` | empty | Optional style sample for the first-person voice |
| `port` | `8766` | Upload port |
| `host` | `0.0.0.0` | Bind address |
| `stt_language` | empty | Optional language hint for speech-to-text |
| `extensions` | `[]` | Module names or `.py` paths to load as extensions (plus `<data dir>/extensions/*.py` automatically) |

## Extensions

The core journal is deliberately plain: narrative plus three detail sections,
and prose rollups. If you want more - extra context from your own services,
different note fields, speaker labels, or your own prompts - add an extension
instead of forking the plugin.

Drop a Python file in `<plugin-data>/hermes-murmur/extensions/*.py` (loaded
automatically, sorted by filename), or list module names/file paths under
`plugins.hermes-murmur.extensions`. Each module may define:

- `murmur_daily(payload) -> dict` - called before a daily note is generated.
- `murmur_rollup(payload) -> dict` - called before a weekly/monthly/yearly note.
- `murmur_transcript(payload) -> dict` - called after speech-to-text, before the
  transcript entry is stored; returned fields are merged into the entry (for
  speaker diarization, voiceprint labels, `attributed_transcript`, etc.). Return
  `{"skip": True, "reason": "..."}` to drop a clip (e.g. no speech) before it
  enters the transcript store; other returned keys are saved in `processed.json`.
- `murmur_render(payload) -> str` - return the whole note text to override the
  built-in frontmatter/heading rendering.

The input hooks can return any of: `input` (replace the prompt input),
`rules` (replace the per-kind rules after the built-in JSON instructions),
`frontmatter` (extra YAML fields), `append_body` (sections appended to the
generated body), and `digest` (extra text folded into `sources_hash`). The
payload contains `kind`, `key`, `settings`, `vault_dir`, `data_dir`,
`default_input`, `default_rules`, and (daily) `entries`/`state`, or (rollup)
`files`/`dates`/`state`. Hooks are fail-soft: an exception is logged and
ignored. Extensions are local trusted code and run with the plugin's rights.

`extensions.py` has a worked example of the hook signatures; notes written by
an extension can use any frontmatter/body format because `murmur_render` owns
the final file text.

## Commands

```text
hermes murmur status              endpoint, pending clips, journal counts, settings
hermes murmur token               print the device token
hermes murmur rotate-token        new token (update your devices afterwards)
hermes murmur setup               interactive setup
hermes murmur serve               run the endpoint in the foreground
hermes murmur process             transcribe clips waiting in the inbox
hermes murmur journal             build whatever is due now
hermes murmur journal --date D    regenerate one local date and its rollups
hermes murmur journal --rebuild   regenerate all dailies from transcripts, then rollups
hermes murmur test FILE.wav       push one WAV through transcription
hermes murmur service systemd     print a service unit (also launchd, windows)
```

The agent can also use the tools `murmur_status`, `murmur_token`,
`murmur_journal` and `murmur_configure`.

## Upload contract

```http
POST /notes/v1
Content-Type: multipart/form-data
X-Gadget-Token: <token>

audio             recording.wav (16 kHz mono RIFF/WAVE, up to 16 MB)
device_id         e.g. ticlisten or watch-a1b2c3
recorded_at       ISO-8601, device clock
duration_seconds  integer seconds
kind              optional, ignored (every clip feeds the journal)
```

Responses: `202 {"status":"accepted","id":"..."}`, `401` bad token, `415` not a
WAV, `413` too large. `GET /health` returns `{"status":"ok","pending":N,...}`.

Device filenames of the form `sniff-YYYYMMDD-HHMMSS.wav` or
`rec-YYYYMMDD-HHMMSS.wav` (UTC) are used to date the clip when present.

## Where the journal goes

Under `vault_dir`:

```text
Daily Notes/YYYY/MM/YYYY-MM-DD <one_line>.md
Weekly Summary/YYYY/YYYY-Www.md
Monthly Summary/YYYY/YYYY-MM.md
Yearly Summary/YYYY.md
```

A daily note looks like:

```markdown
---
date: 2026-12-30
type: daily
one_line: Slow morning and the fence talk
clips: 14
sources_hash: ...
tags: [journal, daily]
---

# 2026-12-30 - Slow morning and the fence talk

A narrative opening paragraph, then four to six short paragraphs of the day in
the first person. No bullets, no subheadings.

## Conversations and context
...
## People and topics
...
## Follow-ups and commitments
...
```

Schedules are local-time. Missed runs catch up on the next tick, and a day is
regenerated when new clips for it arrive. Invalid model output is rejected
(narrative block missing, detail sections missing, or a rollup that is not
plain prose), retried once, then reported in `hermes murmur status`.

Audio older than `keep_audio_days` is pruned from the inbox; transcripts stay in
the plugin data directory so `--rebuild` can regenerate the journal.

## Privacy and security

- Everything is local: the endpoint listens on your machine; transcription goes
  through the speech-to-text provider you configured in Hermes; the journal is
  written by the model you configured. Nothing is sent anywhere else.
- The upload endpoint is guarded by a shared token (`X-Gadget-Token`) generated
  per install. Use a trusted network or put it behind a reverse proxy/TLS if you
  expose it beyond your LAN.
- The token lives in the plugin data directory with mode `0600`; it is never
  written to config files or committed.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

No network, no API keys, no audio hardware: speech-to-text and the model are
stubbed.

## License

MIT. See [LICENSE](LICENSE). Not affiliated with Nous Research.
