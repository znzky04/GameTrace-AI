from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="GAMETRACE_",
        extra="ignore",
    )

    app_env: str = "development"
    log_level: str = "INFO"
    database_url: str = "sqlite:///./gametrace.db"
    max_upload_bytes: int = 2_000_000
    max_events_per_run: int = 5_000
    max_attribute_bytes: int = 8_192

    llm_api_key: str | None = None
    llm_base_url: str | None = None
    llm_model: str | None = None
    llm_timeout_seconds: float = Field(default=20.0, gt=0)
    llm_max_output_tokens: int = Field(default=1_000, gt=0)
    llm_response_mode: Literal["json_schema", "json_object"] = "json_schema"
    llm_prompt_version: str = "diagnosis-v1"
    llm_budget_cny: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    llm_input_cny_per_million_tokens: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    llm_output_cny_per_million_tokens: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    data_dir: Path = Field(default=Path("data"))

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url and self.llm_model)

    @property
    def llm_prices_configured(self) -> bool:
        return (
            self.llm_input_cny_per_million_tokens > 0 and self.llm_output_cny_per_million_tokens > 0
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()
