"""Runtime tests. Run with: uv run pytest

The A2A round trip runs fully in-process (httpx ASGI transport), so these tests
need no network: they use the EHR agent and the local Synthea database.
Tests marked ``network`` call ClinicalTrials.gov / CDC and are skipped unless
RUN_NETWORK_TESTS=1.
"""

from __future__ import annotations

import os

import httpx
import pytest

os.environ.setdefault("LLM_PROVIDER", "mock")

from app.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402

needs_db = pytest.mark.skipif(not get_settings().synthea_db_path.exists(),
                              reason="run scripts/load_synthea.py first")
network = pytest.mark.skipif(os.environ.get("RUN_NETWORK_TESTS") != "1", reason="network test")


@pytest.fixture
def http() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000",
                             timeout=60)


@pytest.fixture
def orchestrator(http) -> Orchestrator:
    o = Orchestrator()
    o._http = http  # route the orchestrator's A2A calls into the in-process app
    return o


async def test_health(http):
    r = await http.get("/api/health")
    assert r.status_code == 200
    assert r.json()["llm_provider"] == "mock"


@pytest.mark.parametrize("slug", ["ehr", "trials", "pophealth"])
async def test_agent_card(http, slug):
    r = await http.get(f"/agents/{slug}/.well-known/agent-card.json")
    assert r.status_code == 200
    card = r.json()
    assert card["capabilities"]["streaming"] is True
    assert card["supportedInterfaces"][0]["url"].endswith(f"/agents/{slug}/")
    assert card["supportedInterfaces"][0]["protocolBinding"] == "JSONRPC"
    assert len(card["skills"]) >= 2


async def test_orchestrator_discovers_agents(orchestrator):
    agents = await orchestrator.agents()
    assert set(agents) == {"ehr", "trials", "pophealth"}


@needs_db
async def test_direct_a2a_call_to_ehr_returns_text_and_patient_context(orchestrator):
    events = []

    async def emit(e):
        events.append(e)

    result = await orchestrator.call_agent("ehr", "Summarize patient Ashton Crist", None, emit)
    assert result.state == "completed"
    assert "Ashton Crist" in result.text
    assert result.data["type"] == "patient_context"
    assert result.data["fips"] == "25027"
    kinds = [e.get("kind") for e in events if e["type"] == "a2a_event"]
    assert "artifact_update" in kinds
    assert events[0]["type"] == "a2a_request"


@needs_db
async def test_ehr_costs_mock(orchestrator):
    answer = await orchestrator.run("What did Lani Schaefer's care cost?", _noop, target="ehr")
    assert "Cost of care" in answer
    assert "Recent claims" in answer


@needs_db
async def test_ehr_ambiguous_or_unknown_patient(orchestrator):
    answer = await orchestrator.run("Summarize patient Zzzyx Qqqwerty", _noop, target="ehr")
    # Unknown names fall back to a cohort search rather than inventing a patient.
    assert "matching patient" in answer


async def test_chat_rejects_unknown_target(http):
    r = await http.post("/api/chat", json={"message": "hi", "target": "nope"})
    assert r.status_code == 400


async def test_identity_from_easy_auth_header(http):
    r = await http.get("/api/me", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "demo.user@contoso.com"})
    assert r.json() == {"name": "demo.user@contoso.com", "id": None, "authenticated": True}


async def test_upload_rejects_non_pdf(http):
    r = await http.post("/api/protocols", files={"file": ("x.txt", b"hello", "text/plain")})
    assert r.status_code == 400


@network
async def test_full_scenario_network(orchestrator):
    answer = await orchestrator.run(
        "Summarize patient Ashton Crist, find clinical trials she might qualify for, and compare "
        "diabetes prevalence in her county to the state", _noop)
    assert "Clinical trials" in answer and "Population health" in answer
    assert "NCT" in answer


async def _noop(_event):
    return None
