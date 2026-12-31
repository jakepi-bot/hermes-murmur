"""Settings for the Hermes Murmur voice-journal plugin.

Every value can be set by the user; every value has a default derived from the
Hermes install it lives in, so a fresh install works without editing anything.

    hermes murmur setup            # asks the questions, writes plugins.hermes-murmur.*
    hermes config set plugins.hermes-murmur.vault_dir ~/obsidian/Voice Journal

Nothing secret lives here. The device token is generated on first start and kept
in the plugin's data directory (see store.token_path()).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PLUGIN_NAME = "hermes-murmur"

#: Candidate Obsidian vault locations, most common first. A vault is only accepted
#: if it looks like one (a .obsidian directory), so a plain ~/obsidian folder works too.
VAULT_HINTS = ("~/obsidian", "~/Obsidian", "~/Documents/Obsidian", "~/Documents/obsidian")

DEFAULT_PORT = 8766
DEFAULT_SUBFOLDER = "Voice Journal"
DEFAULT_DAILY_TIME = "23:30"
DEFAULT_WEEKLY_DAY = "sun"
DEFAULT_WEEKLY_TIME = "23:45"


@dataclass
class Settings:
    vault_dir: Path                       # journal root (default: <vault>/Voice Journal)
    stt_model: str = ""                   # "" -> whatever Hermes is configured to use
    stt_language: str = ""
    journal_model: str = ""               # "" -> the model this Hermes is currently using
    host: str = "0.0.0.0"
    port: int = DEFAULT_PORT
    timezone: str = ""                    # "" -> the host's local timezone
    daily_time: str = DEFAULT_DAILY_TIME  # HH:MM local
    weekly_day: str = DEFAULT_WEEKLY_DAY  # mon..sun, when the closing week is summarised
    weekly_time: str = DEFAULT_WEEKLY_TIME
    auto_summaries: bool = True           # weekly / monthly / yearly rollups
    keep_audio_days: int = 3              # audio retention; transcripts are kept
    auto_start: bool = True
    voice_tone: str = ""                  # optional style sample for the journal voice
    extensions: list[str] = field(default_factory=list)  # module names or .py paths
    hermes_defaults: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = {k: v for k, v in self.__dict__.items() if k != "hermes_defaults"}
        d["vault_dir"] = str(self.vault_dir)
        d["hermes_defaults"] = self.hermes_defaults
        return d


def _looks_like_vault(path: Path) -> bool:
    return (path / ".obsidian").is_dir()


def default_vault_dir() -> Path:
    """Where the journal goes when the user has not said.

    Prefers a real Obsidian vault, then a plain folder called obsidian, then the
    user's home. Never invents a path outside the home directory.
    """
    for hint in VAULT_HINTS:
        p = Path(os.path.expanduser(hint))
        if p.is_dir():
            return p / DEFAULT_SUBFOLDER
    return Path.home() / DEFAULT_SUBFOLDER


def hermes_defaults() -> dict[str, Any]:
    """What this Hermes install is already configured to use (read-only, best effort)."""
    out: dict[str, Any] = {}

    def dig(cfg: Any, *path: str) -> str:
        cur = cfg
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                return ""
            cur = cur[key]
        return cur if isinstance(cur, str) else ""

    try:
        from hermes_cli.config_effective import load_root_config  # type: ignore

        cfg = load_root_config()
        model = cfg.get("model") if isinstance(cfg, dict) else None
        out["model"] = dig(cfg, "model", "default") or (model if isinstance(model, str) else "")
        out["stt_provider"] = dig(cfg, "stt", "provider")
        out["stt_model"] = (dig(cfg, "stt", "local", "model")
                            or dig(cfg, "stt", "model")
                            or dig(cfg, "voice", "speech_server", "transcription_model"))
        out["profile"] = os.environ.get("HERMES_PROFILE", "") or ""
    except Exception as exc:  # noqa: BLE001 - never break registration over a default
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out


def load(ctx: Any) -> Settings:
    """Build Settings from ctx.get_config(), filling gaps with install defaults."""
    defaults = hermes_defaults()

    def get(key: str, fallback: Any = "") -> Any:
        try:
            return ctx.get_config(key, default=fallback)
        except Exception:  # noqa: BLE001 - a missing key must not fail the plugin
            return fallback

    raw_ext = get("extensions", [])
    if isinstance(raw_ext, str):
        extensions = [x.strip() for x in raw_ext.replace("\n", ",").split(",") if x.strip()]
    elif isinstance(raw_ext, (list, tuple)):
        extensions = [str(x).strip() for x in raw_ext if str(x).strip()]
    else:
        extensions = []

    vault = get("vault_dir", "") or os.environ.get("MURMUR_VAULT_DIR", "")
    vault_dir = Path(os.path.expanduser(str(vault))) if vault else default_vault_dir()

    return Settings(
        vault_dir=vault_dir,
        stt_model=str(get("stt_model", "") or ""),
        stt_language=str(get("stt_language", "") or ""),
        journal_model=str(get("journal_model", "") or ""),
        host=str(get("host", "0.0.0.0") or "0.0.0.0"),
        port=int(get("port", DEFAULT_PORT) or DEFAULT_PORT),
        timezone=str(get("timezone", "") or ""),
        daily_time=str(get("daily_time", DEFAULT_DAILY_TIME) or DEFAULT_DAILY_TIME),
        weekly_day=str(get("weekly_day", DEFAULT_WEEKLY_DAY) or DEFAULT_WEEKLY_DAY).lower(),
        weekly_time=str(get("weekly_time", DEFAULT_WEEKLY_TIME) or DEFAULT_WEEKLY_TIME),
        auto_summaries=bool(get("auto_summaries", True)),
        keep_audio_days=int(get("keep_audio_days", 3) or 3),
        auto_start=bool(get("auto_start", True)),
        voice_tone=str(get("voice_tone", "") or ""),
        extensions=extensions,
        hermes_defaults=defaults,
    )


def describe(s: Settings) -> str:
    """Human-readable summary for `hermes murmur status` and the murmur_status tool."""
    stt = s.stt_model or s.hermes_defaults.get("stt_model") or "Hermes default"
    model = s.journal_model or s.hermes_defaults.get("model") or "Hermes active model"
    known = "vault" if _looks_like_vault(s.vault_dir.parent) or _looks_like_vault(s.vault_dir) else "folder"
    tz = s.timezone or "host local"
    return (
        f"journal folder : {s.vault_dir} ({known})\n"
        f"speech-to-text : {stt}\n"
        f"journal model  : {model}\n"
        f"timezone       : {tz} (daily at {s.daily_time}, week closes {s.weekly_day} {s.weekly_time})\n"
        f"audio kept     : {s.keep_audio_days} days (transcripts kept)\n"
        f"listening      : {s.host}:{s.port}\n"
    )
