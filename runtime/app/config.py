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
    # Entra ID: the app registration the browser gets access tokens for (audience) and its tenant.
    # Leave empty for local development without sign-in.
    entra_tenant_id: str = ""
    entra_client_id: str = ""
    # Reject /api and A2A calls without a valid bearer token (true in Azure).
    require_auth: bool = False
    # Local development only (no token): roles of the built-in developer identity.
    dev_user_roles: list[str] = ["Clinician"]
    # Clinician object id -> care-team panel. Clinicians not listed get the default panel.
    clinician_panels: dict[str, str] = {}
    default_care_panel: str = "demo-clinic"

    @property
    def effective_llm_provider(self) -> str:
        if self.llm_provider != "auto":
            return self.llm_provider
        return "azure_openai" if self.azure_openai_endpoint else "mock"


@lru_cache
def get_settings() -> Settings:
    return Settings()
