"""Application settings: environment / .env file, overridden by config.json (written by the UI)."""
import json
import logging
import os
from functools import lru_cache
from pathlib import Path

from dotenv import set_key
from pydantic import ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

CONFIG_FILE = Path("config.json")
ENV_FILE = Path(".env")

# Settings the UI may change; anything else in config.json is ignored.
PATCHABLE = (
    "center_zip", "radius_miles", "center_lat", "center_lon",
    "enabled_sources", "search_keywords", "vendor_virtual_keywords",
    "user_keywords", "user_interests_raw", "user_interest_tags",
    "llm_model", "llm_api_base",
    "schedule_enabled", "schedule_hour", "schedule_minute",
    "cleanup_schedule_enabled", "cleanup_day_of_week",
    "cleanup_schedule_hour", "cleanup_days_past",
    "searxng_url",
    "wizard_completed",
)

# These are kept in .env only. config.json may hold a copy from an earlier version, which runs
# never used; reading it now could switch to another, more expensive model without notice.
ENV_ONLY = ("llm_model", "llm_api_base", "searxng_url")

# Every tag is one or two web searches, each with an LLM call, and a search on Eventbrite and Meetup.
# One "Extract Keywords" click can produce dozens.
MAX_INTEREST_TAGS = 10


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Geographic
    center_zip: str = "10001"
    radius_miles: int = 120
    center_lat: float | None = None  # if set, overrides ZIP centroid for distance calc
    center_lon: float | None = None

    # Provider-specific API keys (read automatically by LiteLLM)
    anthropic_api_key: str = ""
    openai_api_key: str = ""
    gemini_api_key: str = ""
    xai_api_key: str = ""        # Grok (xAI)
    mistral_api_key: str = ""    # Mistral AI
    eventbrite_api_key: str = ""
    meetup_api_key: str = ""
    serp_api_key: str = ""
    brave_api_key: str = ""

    # LLM config — model string follows LiteLLM conventions:
    #   claude-sonnet-4-6              → Anthropic (needs ANTHROPIC_API_KEY)
    #   gpt-4o                         → OpenAI    (needs OPENAI_API_KEY)
    #   gemini/gemini-2.0-flash        → Google    (needs GEMINI_API_KEY)
    #   ollama/llama3                  → Ollama    (needs LLM_API_BASE)
    llm_model: str = "claude-sonnet-4-6"
    llm_api_key: str = ""       # optional explicit override; otherwise uses provider env var
    llm_api_base: str = ""      # optional; required for Ollama (http://localhost:11434)

    # Database
    database_url: str = "sqlite+aiosqlite:///event_agent.db"

    # SearXNG (optional self-hosted search)
    searxng_url: str = ""

    # Scraping
    enabled_sources: list[str] = ["eventbrite", "meetup", "luma", "web_search"]
    search_keywords: list[str] = [
        "technology conference",
        "AI conference",
        "data analytics conference",
        "digital transformation conference",
        "business conference",
        "executive leadership summit",
        "sales conference",
        "product management conference",
        "startup summit",
        "manufacturing conference",
        "industrial automation conference",
        "supply chain conference",
        "robotics conference",
        "operations management conference",
        "fintech conference",
        "investment conference",
    ]
    user_keywords: list[str] = []   # user-added custom geo search terms
    user_interests_raw: str = ""            # free-form interest text entered by user
    user_interest_tags: list[str] = []      # LLM-normalised keywords extracted from interests

    # Virtual/vendor-specific keywords — searched globally (no geo restriction).
    # Results are expected to be online events so the location filter is bypassed.
    # Scheduled pipeline runs
    schedule_enabled: bool = True
    schedule_hour: int = 6    # 6 AM local server time
    schedule_minute: int = 0

    # Scheduled weekly cleanup
    cleanup_schedule_enabled: bool = True
    cleanup_day_of_week: int = 6   # APScheduler: 0=Mon … 6=Sun
    cleanup_schedule_hour: int = 3  # 3 AM
    cleanup_days_past: int = 30     # delete events ended >N days ago

    # Year is appended automatically by the scraper (current year, plus next year
    # from October onwards). Do not include a year in these strings.
    wizard_completed: bool = False   # set to True after first wizard run or dismiss

    vendor_virtual_keywords: list[str] = [
        "Qlik webinar",
        "Microsoft Fabric virtual event",
        "Microsoft Power BI webinar",
        "Google Cloud Next",
        "Snowflake Summit",
        "Databricks Data + AI Summit",
        "Tableau virtual event",
        "Anthropic developer event",
        "OpenAI developer event",
        "AWS analytics webinar",
        "NVIDIA GTC",
        "Microsoft Build",
        "Google I/O",
        "AWS re:Invent",
        "AUTOMATE robotics conference",
        "RoboBusiness conference",
        "industrial IoT virtual summit",
        "manufacturing technology webinar",
        "Gartner IT summit",
        "Forrester summit",
        "SaaStr Annual",
        "B2B sales conference",
        "fintech virtual summit",
        "product management summit",
        "growth marketing conference",
    ]

    @field_validator("*", mode="before")
    @classmethod
    def _comment_is_empty(cls, value):
        """In a .env file, `KEY=   # note` yields the note as the value."""
        return "" if isinstance(value, str) and value.startswith("#") else value


def load_overrides() -> dict:
    """Read config.json; an unreadable file counts as empty."""
    try:
        data = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_env(values: dict[str, str]) -> None:
    """Write settings to .env and to the running process."""
    ENV_FILE.touch()
    for key, value in values.items():
        set_key(str(ENV_FILE), key, value)
        os.environ[key] = value
    get_settings.cache_clear()


def save_overrides(values: dict) -> None:
    """Save settings changed in the UI, each to the file it is read from."""
    env = {k.upper(): str(v or "") for k, v in values.items() if k in ENV_ONLY}
    if env:
        save_env(env)
    merged = {**load_overrides(), **values}
    CONFIG_FILE.write_text(json.dumps({k: v for k, v in merged.items() if k not in ENV_ONLY}, indent=2))
    get_settings.cache_clear()  # the next pipeline run must see the change


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    overrides = {k: v for k, v in load_overrides().items() if k in PATCHABLE and k not in ENV_ONLY}
    try:
        return Settings(**overrides)
    except ValidationError as exc:
        bad = {str(err["loc"][0]) for err in exc.errors()}
        logger.warning("Ignoring invalid config.json values: %s", ", ".join(sorted(bad)))
        return Settings(**{k: v for k, v in overrides.items() if k not in bad})
