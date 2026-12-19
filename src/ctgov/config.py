"""Runtime settings, read from the environment or a `.env` file.

Defaults are chosen so `ctgov sync` works with nothing configured.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field("sqlite:///ctgov.db", validation_alias="DATABASE_URL")
    # Quoted: unquoted Essie search also matches ALS, systemic and tuberous sclerosis.
    condition: str = Field('"multiple sclerosis"', validation_alias="CTGOV_CONDITION")
    phase: str = Field("PHASE2", validation_alias="CTGOV_PHASE")
    page_size: int = Field(1000, ge=1, le=1000, validation_alias="CTGOV_PAGE_SIZE")
