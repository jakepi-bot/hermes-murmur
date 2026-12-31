"""Optional user extensions for Hermes Murmur.

The core journal stays intentionally small: a daily note has a narrative and
three detail sections, and rollups are plain prose. Users who need more (extra
context, different note fields, speaker attribution, their own prompts or
models) can drop a Python file into ``<plugin data dir>/extensions/`` or list
module/file paths under ``plugins.hermes-murmur.extensions``.

An extension module may define any of these plain functions:

``murmur_daily(payload) -> dict | None``
    Called before a daily note is generated.  Returned keys (all optional):
    ``input`` (replace the prompt input), ``rules`` (replace the kind rules
    appended to the built-in JSON instructions), ``frontmatter`` (extra fields),
    ``append_body`` (sections appended after the generated body) and ``digest``
    (extra text folded into ``sources_hash``).

``murmur_rollup(payload) -> dict | None``
    Same keys, called for weekly/monthly/yearly notes.

``murmur_transcript(payload) -> dict | None``
    Called right after speech-to-text, before the transcript entry is saved.
    Returned keys are merged into the stored transcript entry (e.g. speaker,
    attributed_transcript); reserved keys (id, date, captured_at, captured_local)
    are ignored. Return ``{"skip": True, "reason": "..."}`` (plus any processed
    metadata to record) to drop a clip before it enters the transcript store.
    ``audio_path`` is the original WAV, ``transcript`` is in
    ``payload["entry"]``.

``murmur_render(payload) -> str | None``
    Called with the final ``fields`` and ``body`` just before the file is
    written.  Returning a string replaces the whole file text (for custom
    frontmatter quoting or headings); ``None``/empty keeps the default.

Hooks are fail-soft: an exception is logged and treated as if the extension
was not present.  Extensions are local code and run with full process rights,
so only install ones you trust.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("hermes-murmur.extensions")

_HOOKS = {"daily": "murmur_daily", "rollup": "murmur_rollup", "transcript": "murmur_transcript"}


def _extension_specs(settings: Any, data_dir: Path) -> list[tuple[str, Any]]:
    """Files and module names to load, configured first then auto-dir sorted."""
    out: list[tuple[str, Any]] = []
    seen: set[str] = set()
    for item in list(getattr(settings, "extensions", []) or []):
        raw = str(item).strip()
        if not raw:
            continue
        p = Path(raw).expanduser()
        if p.is_file() or p.suffix == ".py" and not raw.startswith(("http:", "https:")):
            key = str(p)
            if key not in seen:
                seen.add(key)
                out.append(("file", p))
        else:
            if raw not in seen:
                seen.add(raw)
                out.append(("module", raw))
    ext_dir = Path(data_dir) / "extensions"
    if ext_dir.is_dir():
        for p in sorted(ext_dir.glob("*.py")):
            if p.name.startswith("_"):
                continue
            key = str(p)
            if key not in seen:
                seen.add(key)
                out.append(("file", p))
    return out


def _load_modules(settings: Any, data_dir: Path) -> list[Any]:
    """Import each extension, skipping broken ones with a log line."""
    mods: list[Any] = []
    for kind, obj in _extension_specs(settings, data_dir):
        try:
            if kind == "module":
                mods.append(importlib.import_module(str(obj)))
                continue
            path = Path(obj)
            if not path.is_file():
                continue
            name = "_murmur_ext_" + "".join(c if c.isalnum() else "_" for c in str(path))
            spec = importlib.util.spec_from_file_location(name, path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules[name] = mod
            spec.loader.exec_module(mod)
            mods.append(mod)
        except Exception as exc:  # noqa: BLE001 - never break the journal over an extension
            log.warning("extension %r failed to load: %s", obj, exc)
    return mods


def _merge(merged: dict[str, Any], result: dict[str, Any]) -> None:
    for key, value in result.items():
        if key == "frontmatter" and isinstance(value, dict):
            current = merged.get("frontmatter")
            if not isinstance(current, dict):
                current = {}
            current.update(value)
            merged["frontmatter"] = current
        elif key == "digest":
            merged["digest"] = str(merged.get("digest") or "") + str(value or "")
        elif value not in (None, "", {}):
            merged[key] = value


def run(event: str, payload: dict[str, Any], settings: Any, data_dir: Path) -> dict[str, Any]:
    """Call one hook across all loaded extensions and merge their dict results."""
    func = _HOOKS.get(event)
    merged: dict[str, Any] = {}
    if not func:
        return merged
    for mod in _load_modules(settings, data_dir):
        fn = getattr(mod, func, None)
        if not callable(fn):
            continue
        try:
            result = fn(dict(payload))
        except Exception as exc:  # noqa: BLE001 - fail soft
            log.warning("extension %s.%s failed: %s", getattr(mod, "__name__", "?"), func, exc)
            continue
        if isinstance(result, dict):
            _merge(merged, result)
    return merged


def render(payload: dict[str, Any], settings: Any, data_dir: Path) -> str | None:
    """First extension's custom note text, or None for the built-in format."""
    for mod in _load_modules(settings, data_dir):
        fn = getattr(mod, "murmur_render", None)
        if not callable(fn):
            continue
        try:
            out = fn(dict(payload))
        except Exception as exc:  # noqa: BLE001 - fail soft
            log.warning("extension %s.murmur_render failed: %s",
                        getattr(mod, "__name__", "?"), exc)
            continue
        if isinstance(out, str) and out.strip():
            return out
    return None
