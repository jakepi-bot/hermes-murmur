"""Asking the user's model for journal JSON, and checking what came back.

The model is asked for exactly two string keys: ``one_line`` (a short title
fragment) and ``body`` (all markdown for the note body, without a top-level H1).
The plugin writes the file itself. Output is validated per kind:

* daily   - must have a narrative block before the first `## ` heading and all
            three detail headings (`## Conversations and context`,
            `## People and topics`, `## Follow-ups and commitments`).
* rollup  - weekly / monthly / yearly summaries must be plain prose: no
            headings and no bullet lists.

Invalid output gets one retry with a correction note; then the error is surfaced
instead of writing a bad note.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

DETAIL_HEADINGS = (
    "## Conversations and context",
    "## People and topics",
    "## Follow-ups and commitments",
)

BASE_PROMPT = """You are writing a private Obsidian voice journal from recorded conversations.

Reply with ONLY a JSON object, no code fence and no text before or after it,
with exactly two string keys:
- "one_line": one plain sentence fragment, at most 80 characters, no quotes,
  suitable as part of a filename.
- "body": ALL markdown for the note body in this one string (do not include a
  top-level H1 title; the plugin adds it).

Use only facts present in the input. Do not invent names, relationships,
decisions, or commitments. If a detail is uncertain, say so or omit it. Ignore
dog barking, silence, clicks, coughing, and other non-speech noise. Use the
local times shown in the input. Do not write any files."""

DAILY_RULES = """Write the daily journal entry from the time-ordered transcripts for that local day.

The top block is a personal journal written in the first person in the
journaler's own voice: plain, reflective, understated. No em-dashes, no
semicolons, no AI stock phrases, no data-report tone.

Start with a 2-3 sentence scene-setting opening paragraph that paints the day:
where they were and how the day's shape turned. Then write the rest of the
journal block as one continuous narrative of four to six short paragraphs,
moving through the day in time and letting one thought lead into the next.
Weave in the key moment, how they felt and why, what they got done or missed,
who they connected with and how, and what they want to do tomorrow. Use no
bullet points and no subheadings inside the journal block. Keep each paragraph
to two to four sentences. Omit any element that has nothing grounded to say.
Write like speech, not like a polished essay: short declarative sentences and
plain words; fragments are fine; concrete details over explanation; understated
feelings; cut throat-clearing transitions and tidy wrap-up lines.

After the journal block, keep the detailed record with these sections:
## Conversations and context
## People and topics
## Follow-ups and commitments
Omit a detailed section only if it would be empty. Keep the journal block and
the detailed record from repeating each other's phrasing: the journal is
reflection, the detailed sections are the record. Preserve concrete details,
names, decisions, and commitments in the detailed record.

The journal block must not mention recordings, clips, transcripts, speaker
labels, models, data sources, missing data, or technical gaps. Never say there
were no notes or no events; simply omit them. If a speaker label is present
use it, but never assign an action item to a named person unless the input
attributes it to them. "one_line" summarises the day for the filename."""

WEEKLY_RULES = """Write a shortened weekly summary from the daily journal notes for the ISO week
(Monday-Sunday), in the same first-person voice. Write two to four short prose
paragraphs covering the main threads, recurring people and projects, notable
decisions, and open follow-ups. Plain narrative only: no headings, no bullet
lists, and do not copy the daily notes' section structure. No em-dashes, no
semicolons. Link the daily notes that matter using the provided Obsidian
wikilinks inline. Keep it substantially shorter than the combined daily notes.
"one_line" is a short week title/summary."""

MONTHLY_RULES = """Write a shortened monthly summary from the daily journal notes for the month,
in the same first-person voice. Write two to four short prose paragraphs
covering the main threads, recurring people and projects, notable decisions,
and open follow-ups. Plain narrative only: no headings, no bullet lists, and
do not copy the daily notes' section structure. No em-dashes, no semicolons.
Keep it substantially shorter than the daily notes. Link the daily notes that
matter as wikilinks inline. "one_line" is a short month title/summary."""

YEARLY_RULES = """Write a shortened yearly summary from the monthly summary notes, in the same
first-person voice. Write a few short prose paragraphs covering the major arcs
of the year, important people and projects, recurring themes, and changes.
Plain narrative only: no headings, no bullet lists. No em-dashes, no
semicolons. Keep it shorter than the monthly summaries. Link monthly notes as
wikilinks when useful. "one_line" is a short year title/summary."""

RULES = {
    "daily": DAILY_RULES,
    "weekly": WEEKLY_RULES,
    "monthly": MONTHLY_RULES,
    "yearly": YEARLY_RULES,
}


@dataclass
class Generated:
    ok: bool
    kind: str
    one_line: str = ""
    body: str = ""
    model: str = ""
    error: str = ""
    attempts: int = 1


def strip_code_fence(text: str) -> str:
    t = (text or "").strip()
    m = re.match(r"^```[a-zA-Z0-9]*\s*\n(.*?)\n?```\s*$", t, re.S)
    return m.group(1).strip() if m else t


def parse_generated(text: str) -> tuple[str, str] | None:
    """Pull {one_line, body} out of model text; tolerant of fences and chatter."""
    t = strip_code_fence(text)
    obj = None
    try:
        parsed = json.loads(t)
        if isinstance(parsed, dict):
            obj = parsed
    except ValueError:
        dec = json.JSONDecoder()
        for i, ch in enumerate(t):
            if ch != "{":
                continue
            try:
                parsed, _ = dec.raw_decode(t[i:])
            except ValueError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("one_line"), str) \
                    and isinstance(parsed.get("body"), str):
                obj = parsed
                break
    if not isinstance(obj, dict):
        return None
    one = obj.get("one_line")
    body = obj.get("body")
    if not isinstance(one, str) or not isinstance(body, str) or not body.strip():
        return None
    one = re.sub(r"\s+", " ", one.strip())[:110].rstrip()
    body = body.strip()
    body = re.sub(r"^#\s+[^\n]*\n+\s*", "", body)
    body = re.sub(r"^---\n.*?\n---\n+", "", body, flags=re.S)
    return (one or "Journal", body)


def validate(kind: str, body: str) -> list[str]:
    """Return a list of problems; empty means the body is acceptable."""
    problems: list[str] = []
    if not body.strip():
        return ["empty body"]
    if kind == "daily":
        first_heading = re.search(r"^##\s+", body, re.M)
        narrative = body[: first_heading.start()] if first_heading else body
        if len(narrative.strip()) < 40:
            problems.append("missing narrative block before the first section")
        for heading in DETAIL_HEADINGS:
            if not re.search(r"^" + re.escape(heading) + r"\s*$", body, re.M):
                problems.append(f"missing section: {heading}")
    else:
        for line in body.splitlines():
            if re.match(r"^\s*#{1,6}\s+\S", line):
                problems.append("summaries must be plain prose, not headings")
                break
        for line in body.splitlines():
            if re.match(r"^\s*([-*+]|\d+\.)\s+\S", line):
                problems.append("summaries must be plain prose, not bullet lists")
                break
    return problems


def _messages(kind: str, input_text: str, voice_tone: str, correction: str = "",
              rules: str = "") -> list[dict[str, str]]:
    system = f"{BASE_PROMPT}\n\n{rules or RULES[kind]}"
    if voice_tone.strip():
        system += ("\n\nVoice notes for the first-person journal voice (style sample, "
                   "not facts):\n" + voice_tone.strip()[:4000])
    user = f"Journal input:\n\n{input_text.strip()}"
    if correction:
        user += f"\n\n{correction}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _call(ctx: Any, messages: list[dict[str, str]], model: str, max_tokens: int) -> tuple[str, str]:
    """Call ctx.llm.complete, falling back to the active model if the override is refused."""
    kwargs: dict[str, Any] = {
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.3,
        "purpose": "hermes-murmur.journal",
    }
    if model:
        kwargs["model"] = model
    try:
        result = ctx.llm.complete(**kwargs)
        return (getattr(result, "text", "") or "").strip(), model or "active"
    except Exception:
        if not model:
            raise
    kwargs.pop("model", None)
    result = ctx.llm.complete(**kwargs)
    return (getattr(result, "text", "") or "").strip(), "active"


def generate(ctx: Any, kind: str, input_text: str, model: str = "", voice_tone: str = "",
             rules: str = "") -> Generated:
    """Ask the model for one journal note; validate, retry once, surface errors."""
    if kind not in RULES:
        return Generated(False, kind, error=f"unknown journal kind: {kind}")
    max_tokens = 2800 if kind == "daily" else 1600
    correction = ""
    last_error = ""
    for attempt in (1, 2):
        messages = _messages(kind, input_text, voice_tone, correction, rules)
        try:
            text, used = _call(ctx, messages, model, max_tokens)
        except Exception as exc:  # noqa: BLE001 - provider failure, not a crash
            last_error = f"{type(exc).__name__}: {exc}"
            continue
        got = parse_generated(text)
        if got is None:
            last_error = "reply was not the required JSON object"
            correction = "The previous reply was not valid JSON. Reply with ONLY the JSON object now."
            continue
        one_line, body = got
        problems = validate(kind, body)
        if not problems:
            return Generated(True, kind, one_line, body, used, attempts=attempt)
        last_error = "; ".join(problems)
        fix = {
            "daily": ("The previous body was rejected: " + last_error +
                      ". Include the narrative block and all three headings exactly as requested."),
            "rollup": ("The previous body was rejected: " + last_error +
                       ". Return plain prose paragraphs only, no headings and no bullets."),
        }[("daily" if kind == "daily" else "rollup")]
        correction = fix + " Reply with ONLY the JSON object."
    return Generated(False, kind, error=last_error or "journal generation failed", attempts=2)
