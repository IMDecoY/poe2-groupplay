from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

_RESEARCH_BACKENDS = ("local", "hermes", "claude-code")
_SCHEDULES = ("league-start", "steady", "off")
_TRUE_VALUES = ("1", "true", "yes")


class ConfigError(Exception):
    """Raised when configuration is missing or invalid."""


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("./data")
    # Path of Building (PoE2) source for the build planner engine: <pob_dir>/src + runtime/lua.
    pob_dir: Path = Path("./data/pob")
    secret_key: str = field(default="", repr=False)  # never shown in repr
    admin_user: str | None = None
    admin_password: str | None = field(default=None, repr=False)
    public_url: str = "http://localhost:8000"
    contact: str = ""
    trust_proxy: bool = False
    qwen_url: str = "http://localhost:11434"
    qwen_model: str = "qwen4:35b-a3b-uncensored"
    searxng_url: str = "http://127.0.0.1:8888"
    firecrawl_url: str = "http://127.0.0.1:3002"
    hermes_bin: str = "hermes"
    claude_bin: str = "claude"
    claude_model: str = "claude-sonnet-5-5"
    claude_usage_file: Path = Path("~/.claude/usage-status.json")
    research_backend: str = "local"
    # A scheduled agent run nobody claimed within this many hours runs locally instead (0 = off).
    research_agent_fallback_hours: int = 6
    research_max_queries: int = 40
    research_max_fetches: int = 80
    # General (solo or party) farm-strategy queries/fetches, on top of the group-play budget (D3)
    research_general_queries: int = 12
    research_general_fetches: int = 24
    research_max_videos: int = 25
    research_max_claude_sessions: int = 6
    research_agent_youtube_fetches: int = 15
    # Fetch budget of the local dated-sources run (YouTube, Reddit API) done on the site before
    # an agent run is queued for the worker (0 = no supplement).
    research_supplement_fetches: int = 20
    # Gear stage (PoBs / build guides per build): builds per pass and fetch budget per pass.
    research_gear_builds: int = 12
    research_gear_fetches: int = 40
    # caimogu.cc: /post/ links followed from a fetched board/circle page, per page.
    research_caimogu_posts: int = 8
    research_chinese: bool = True
    searxng_fallback_engines: tuple[str, ...] = ("bing", "yahoo", "yandex")
    schedule: str = "off"
    # Hourly poe.ninja price refresh, independent of the research schedule. Off for settings
    # built in code (tests); from_env turns it on unless POE2GP_PRICE_REFRESH=false.
    price_refresh: bool = False
    worker_token: str | None = field(default=None, repr=False)
    site_url: str | None = None
    ntfy_url: str | None = None
    discord_webhook: str | None = field(default=None, repr=False)
    ggg_client_id: str | None = None
    ggg_client_secret: str | None = field(default=None, repr=False)
    # Reddit Data API ("script" app, application-only OAuth). Used when id and secret are set.
    reddit_client_id: str = ""
    reddit_client_secret: str = field(default="", repr=False)
    reddit_username: str = ""
    # Only with written permission from Mobalytics: lifts their bot-protection block-list entry.
    mobalytics_permitted: bool = False

    @property
    def reddit_configured(self) -> bool:
        return bool(self.reddit_client_id and self.reddit_client_secret)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "poe2gp.db"


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    e = dict(os.environ if env is None else env)

    def get(name: str, default: str | None = None) -> str:
        var = f"POE2GP_{name}"
        value = e.get(var)
        if value is None or value == "":
            if default is not None:
                return default
            raise ConfigError(f"{var} is required")
        return value

    def get_bool(name: str, default: bool) -> bool:
        var = f"POE2GP_{name}"
        value = e.get(var)
        if value is None or value == "":
            return default
        lowered = value.strip().lower()
        if lowered in _TRUE_VALUES:
            return True
        if lowered in ("0", "false", "no", ""):
            return False
        raise ConfigError(f"{var} must be a boolean (1/true/yes)")

    def get_int(name: str, default: int) -> int:
        var = f"POE2GP_{name}"
        value = e.get(var)
        if value is None or value == "":
            return default
        try:
            return int(value)
        except ValueError as exc:
            raise ConfigError(f"{var} must be an integer") from exc

    def get_path(name: str, default: str) -> Path:
        return Path(get(name, default)).expanduser()

    def get_choice(name: str, default: str, choices: tuple[str, ...]) -> str:
        value = get(name, default)
        if value not in choices:
            raise ConfigError(f"POE2GP_{name} must be one of: {', '.join(choices)}")
        return value

    secret = get("SECRET_KEY")
    data_dir = get_path("DATA_DIR", "./data")
    image_pob = Path("/opt/pob")  # where the Docker image ships PoB; locally <data_dir>/pob
    default_pob = str(image_pob if image_pob.is_dir() else data_dir / "pob")

    settings = Settings(
        data_dir=data_dir,
        pob_dir=get_path("POB_DIR", default_pob),
        secret_key=secret,
        admin_user=e.get("POE2GP_ADMIN_USER") or None,
        admin_password=e.get("POE2GP_ADMIN_PASSWORD") or None,
        public_url=get("PUBLIC_URL", "http://localhost:8000"),
        contact=get("CONTACT", ""),
        trust_proxy=get_bool("TRUST_PROXY", False),
        qwen_url=get("QWEN_URL", "http://localhost:11434"),
        qwen_model=get("QWEN_MODEL", "qwen4:35b-a3b-uncensored"),
        searxng_url=get("SEARXNG_URL", "http://127.0.0.1:8888"),
        firecrawl_url=get("FIRECRAWL_URL", "http://127.0.0.1:3002"),
        hermes_bin=get("HERMES_BIN", "hermes"),
        claude_bin=get("CLAUDE_BIN", "claude"),
        claude_model=get("CLAUDE_MODEL", "claude-sonnet-5-5"),
        claude_usage_file=get_path("CLAUDE_USAGE_FILE", "~/.claude/usage-status.json"),
        research_backend=get_choice("RESEARCH_BACKEND", "local", _RESEARCH_BACKENDS),
        research_max_queries=get_int("RESEARCH_MAX_QUERIES", 40),
        research_max_fetches=get_int("RESEARCH_MAX_FETCHES", 80),
        research_general_queries=get_int("RESEARCH_GENERAL_QUERIES", 12),
        research_general_fetches=get_int("RESEARCH_GENERAL_FETCHES", 24),
        research_agent_fallback_hours=get_int("RESEARCH_AGENT_FALLBACK_HOURS", 6),
        research_max_videos=get_int("RESEARCH_MAX_VIDEOS", 25),
        research_agent_youtube_fetches=get_int("RESEARCH_AGENT_YOUTUBE_FETCHES", 15),
        research_supplement_fetches=get_int("RESEARCH_SUPPLEMENT_FETCHES", 20),
        research_gear_builds=get_int("RESEARCH_GEAR_BUILDS", 12),
        research_gear_fetches=get_int("RESEARCH_GEAR_FETCHES", 40),
        research_caimogu_posts=get_int("RESEARCH_CAIMOGU_POSTS", 8),
        research_chinese=get_bool("RESEARCH_CHINESE", True),
        searxng_fallback_engines=tuple(
            e.strip()
            for e in get("SEARXNG_FALLBACK_ENGINES", "bing,yahoo,yandex").split(",")
            if e.strip()
        ),
        research_max_claude_sessions=get_int("RESEARCH_MAX_CLAUDE_SESSIONS", 6),
        schedule=get_choice("SCHEDULE", "off", _SCHEDULES),
        price_refresh=get_bool("PRICE_REFRESH", True),
        worker_token=e.get("POE2GP_WORKER_TOKEN") or None,
        site_url=e.get("POE2GP_SITE_URL") or None,
        ntfy_url=e.get("POE2GP_NTFY_URL") or None,
        discord_webhook=e.get("POE2GP_DISCORD_WEBHOOK") or None,
        ggg_client_id=e.get("POE2GP_GGG_CLIENT_ID") or None,
        ggg_client_secret=e.get("POE2GP_GGG_CLIENT_SECRET") or None,
        reddit_client_id=e.get("POE2GP_REDDIT_CLIENT_ID", "").strip(),
        reddit_client_secret=e.get("POE2GP_REDDIT_CLIENT_SECRET", "").strip(),
        reddit_username=e.get("POE2GP_REDDIT_USERNAME", "").strip().removeprefix("/u/"),
        mobalytics_permitted=get_bool("MOBALYTICS_PERMITTED", False),
    )
    logger.debug("Loaded settings (data_dir=%s)", settings.data_dir)
    if settings.trust_proxy and not settings.public_url.lower().startswith("https://"):
        logger.warning(
            "POE2GP_TRUST_PROXY is on but POE2GP_PUBLIC_URL is not https://: "
            "session cookies will not be Secure and invite links will use the wrong scheme"
        )
    return settings
