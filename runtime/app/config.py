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
    # Delegated scope every caller's token must carry for THIS service (its own app registration).
    required_scope: str = "agents.access"

    # ---- deployment topology ------------------------------------------------
    # Which part of the system this process runs. Azure runs one container app per role, each with
    # its own managed identity and Entra audience; "all" runs everything in one process (local/tests).
    #   all | orchestrator | agent:ehr | agent:trials | agent:pophealth | mcp:ehr
    service_role: str = "all"
    # slug -> base URL of each agent's container app (default: a2a_base_url).
    agent_urls: dict[str, str] = {}
    # EHR MCP server endpoint used by the EHR agent (default: <a2a_base_url>/mcp/ehr/).
    mcp_ehr_url: str = ""
    # On-Behalf-Of: downstream key ("ehr", "trials", "pophealth", "mcp_ehr") -> scope to request,
    # e.g. "api://<ehr-agent app id>/agents.access". Empty -> forward the caller's token as-is
    # (single-audience local/test setups). Credentials come from managed identity, never a secret.
    downstream_scopes: dict[str, str] = {}

    # ---- data ---------------------------------------------------------------
    # The EHR MCP server downloads the database from here at startup with its managed identity
    # (only that identity has read access). Empty -> use synthea_db_path directly (local dev).
    synthea_db_blob_url: str = ""

    # ---- durable state --------------------------------------------------------
    # Azure Cosmos DB (serverless) for LangGraph checkpoints and A2A tasks; each service has its own
    # container. Empty -> in memory (local development; lost on restart).
    cosmos_endpoint: str = ""
    cosmos_database: str = "agent-state"
    cosmos_container: str = ""
    # Blob container for uploaded protocol PDFs (orchestrator only). Empty -> in memory.
    protocol_blob_container_url: str = ""

    # ---- prompt-injection defences ------------------------------------------
    # Azure AI Content Safety endpoint for Prompt Shields. Empty -> shields off (local dev).
    content_safety_endpoint: str = ""
    # Shields fail closed in Azure: if the check itself errors, the content is not used.
    shields_fail_closed: bool = True

    @property
    def effective_llm_provider(self) -> str:
        if self.llm_provider != "auto":
            return self.llm_provider
        return "azure_openai" if self.azure_openai_endpoint else "mock"


@lru_cache
def get_settings() -> Settings:
    return Settings()
