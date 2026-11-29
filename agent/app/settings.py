"""Configuration, read once from the environment and the repo-root .env.

Every knob that differs between zero-payment local development and a deployed
Cloud Run service lives here, so switching is an environment change and never
a code change.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_ROOT = Path(__file__).resolve().parents[1]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env", AGENT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Gemini
    google_api_key: str = ""
    google_genai_use_vertexai: bool = False
    google_cloud_project: str = ""
    google_cloud_location: str = "us-central1"
    gemini_model: str = "gemini-3.5-flash-lite"
    # Document reading. Set EXTRACT_MODEL="" to fall back to gemini_model; empty thinking/resolution means the model's own default.
    # Hydrogen (thinking low) reads every bill. The second reader is OFF: on the held-out v3 test (128 docs) Hydrogen
    # alone, Argon alone and Hydrogen + Argon-on-doubtful all left 1/86 bills and 1/42 non-bills silently wrong, and
    # the hybrid took 4x the time per bill (data/bench/reports/V3_RESULT.md, DECISION_v3_reader.md). Set VERIFY_MODEL to
    # turn it back on.
    extract_model: str = "gemini-4-hydrogen"
    extract_thinking_level: str = "low"  # minimal | low | medium | high
    extract_media_resolution: str = ""  # low | medium | high
    verify_model: str = ""  # second reader for doubtful bills; empty disables it
    verify_thinking_level: str = "high"
    verify_policy: str = "doubtful"  # doubtful | utility | always: which bills get a second read
    gemini_timeout_s: int = 240  # one call never hangs a request or a batch; the slowest healthy reads take about 3 minutes
    gemini_retries: int = 2  # in-client retries on 429/503; the benchmark sets 0 and paces/defers itself (one retry layer)
    gemini_rpm: int = 15
    gemini_rpd: int = 500
    gemini_cache_dir: Path = Path(".cache/gemini")

    # Google Maps Platform (Geocoding + Solar API). Server-side only; never sent to the browser.
    google_maps_api_key: str = ""
    solar_cache_dir: Path = Path(".cache/solar")
    # Address suggestions (Places API) one signed-in user may request per hour, per agent instance.
    places_hourly_limit: int = 150

    # Firebase
    firebase_project_id: str = "fir-testing-f96b1"
    firestore_emulator_host: str = ""
    firebase_auth_emulator_host: str = ""
    firebase_storage_emulator_host: str = ""

    # Storage
    storage_backend: str = "local"  # local | gcs
    storage_bucket: str = ""
    local_storage_dir: Path = Path(".local_storage")

    # API
    auth_disabled: bool = False
    cors_origins: str = "http://localhost:3000"

    # Data
    factors_dir: Path = REPO_ROOT / "data" / "factors"
    price_bands_dir: Path = REPO_ROOT / "data" / "price_bands"
    levers_dir: Path = REPO_ROOT / "data" / "levers"
    questionnaires_dir: Path = REPO_ROOT / "data" / "questionnaires"
    templates_dir: Path = REPO_ROOT / "data" / "templates"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def resolve(self, p: Path) -> Path:
        return p if p.is_absolute() else (AGENT_ROOT / p)


@lru_cache
def get_settings() -> Settings:
    return Settings()
