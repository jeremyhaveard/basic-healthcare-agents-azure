"""Runtime settings, read from environment variables (or a local .env file)."""

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

RUNTIME_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=RUNTIME_DIR / ".env", extra="ignore")

    # Base URL the runtime is reachable at *from inside the container*. Agent Cards
    # advertise this, and the orchestrator calls the agents through it over A2A.
    a2a_base_url: str = "http://localhost:8000"

    # LLM: "azure_openai" or "mock". "auto" picks azure_openai when an endpoint is set.
    llm_provider: str = "auto"
    azure_openai_endpoint: str = ""
    azure_openai_deployment: str = "gpt-5-nano"
    # gpt-5 family: "minimal" | "low" | "medium" | "high". Lower = fewer (billed) reasoning tokens. Empty = model default.
    azure_openai_reasoning_effort: str = "low"
    azure_openai_api_version: str = "2025-04-01-preview"
    # Leave empty to use managed identity / DefaultAzureCredential (recommended in Azure).
    azure_openai_api_key: str = ""

    # Optional. Without it the population health agent falls back to Census Reporter.
    census_api_key: str = ""

    synthea_db_path: Path = RUNTIME_DIR / "data" / "synthea.db"

    http_timeout_seconds: float = 30.0
    log_level: str = "INFO"
    # Reject /api calls without an Easy Auth identity header (set true in Azure).
    require_auth: bool = False

    @property
    def effective_llm_provider(self) -> str:
        if self.llm_provider != "auto":
            return self.llm_provider
        return "azure_openai" if self.azure_openai_endpoint else "mock"


@lru_cache
def get_settings() -> Settings:
    return Settings()
