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
async def http(monkeypatch):
    """In-process HTTP client for the whole runtime. The app lifespan runs (it starts the MCP
    session manager) and the EHR agent's MCP client is routed into the same app over HTTP."""
    import httpx2
    from asgi_lifespan import LifespanManager

    import app.agents.ehr as ehr_agent

    async with LifespanManager(app):
        monkeypatch.setattr(ehr_agent, "MCP_TRANSPORT", httpx2.ASGITransport(app=app))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000",
                                     timeout=60) as client:
            yield client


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
    # Name resolution happens in the EHR MCP server; an unknown name is reported, never invented.
    assert "No patient found for 'Zzzyx Qqqwerty'" in answer


async def test_chat_rejects_unknown_target(http):
    r = await http.post("/api/chat", json={"message": "hi", "target": "nope"})
    assert r.status_code == 400


async def test_local_dev_identity_when_auth_not_required(http):
    r = await http.get("/api/me")
    assert r.status_code == 200
    assert r.json()["authenticated"] is False and r.json()["roles"] == ["Clinician"]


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


class _FakeCompletions:
    """Stands in for Azure OpenAI: the orchestrator asks the EHR agent, which answers directly."""

    def __init__(self) -> None:
        self.calls = 0

    async def create(self, model, messages, tools=None, **kwargs):
        from openai.types.chat import ChatCompletion

        self.calls += 1
        names = {t["function"]["name"] for t in tools or []}
        if "ask_ehr" in names and not any(m.get("role") == "tool" for m in messages):
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "ask_ehr", "arguments": '{"question": "Summarize patient X"}'}}]}
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": f"answer {self.calls}"}
            finish = "stop"
        return ChatCompletion.model_validate({
            "id": f"cmpl-{self.calls}", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}})


async def test_llm_calls_are_traced_through_a2a(orchestrator, monkeypatch):
    from types import SimpleNamespace

    from app import llm as llm_mod
    from app.agents import graph

    client = llm_mod.LLMClient.__new__(llm_mod.LLMClient)
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    client._deployment, client._api_version, client._endpoint = "test-model", "v1", "https://oai.test/"
    client._reasoning_effort = "low"
    monkeypatch.setattr(graph, "get_llm", lambda: client)
    monkeypatch.setattr("app.orchestrator.get_llm", lambda: client)

    events = []

    async def emit(e):
        events.append(e)

    answer = await orchestrator.run("Tell me about patient X", emit)
    assert answer == "answer 3"
    llm = [e for e in events if e["type"] == "llm_call"]
    assert [(e["agent"], e["step"]) for e in llm] == [
        ("orchestrator", "round 1"), ("ehr", "round 1"), ("orchestrator", "round 2")]
    first, agent_call, last = llm
    assert first["request"]["messages"][0]["role"] == "system"
    assert first["response"]["message"]["tool_calls"][0]["function"]["name"] == "ask_ehr"
    assert agent_call["via"].startswith("a2a")  # came back over A2A, not in-process
    assert agent_call["request"]["messages"][1]["content"] == "Summarize patient X"
    assert {t["function"]["name"] for t in agent_call["request"]["tools"]} >= {"find_patients"}
    # Agent output reaches the orchestrator's LLM as spotlighted untrusted data.
    assert last["request"]["messages"][-1] == {
        "role": "tool", "tool_call_id": "call_1",
        "content": '<untrusted_data source="agent:ehr">\nanswer 2\n</untrusted_data>'}
    assert last["usage"]["total_tokens"] == 120


# ------------------------------------------------------------------------ Entra ID auth
TENANT, CLIENT = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"


@pytest.fixture
def entra(monkeypatch):
    """Entra-style RS256 tokens signed by a test key; validation code is the production code."""
    import time

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app import auth

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    settings = get_settings()
    monkeypatch.setattr(settings, "entra_tenant_id", TENANT)
    monkeypatch.setattr(settings, "entra_client_id", CLIENT)
    monkeypatch.setattr(settings, "require_auth", True)
    validator = auth.TokenValidator(TENANT, CLIENT)
    validator._jwks = type("Jwks", (), {"get_signing_key_from_jwt": lambda self, t: type(
        "K", (), {"key": key.public_key()})()})()
    monkeypatch.setattr(auth, "_validator", validator)

    def token(roles=("Clinician",), oid="33333333-0000-0000-0000-000000000001", scp="agents.access",
              aud=CLIENT, exp_in=3600, signer=key, **extra):
        now = int(time.time())
        claims = {"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": aud, "oid": oid,
                  "name": "Test User", "preferred_username": "test@contoso.com", "roles": list(roles),
                  "scp": scp, "iat": now, "nbf": now, "exp": now + exp_in, **extra}
        return jwt.encode(claims, signer, algorithm="RS256")

    return token


def _bearer(t):
    return {"Authorization": f"Bearer {t}"}


async def test_api_requires_valid_token(http, entra):
    from cryptography.hazmat.primitives.asymmetric import rsa

    assert (await http.get("/api/me")).status_code == 401
    # Easy Auth-style headers are ignored now: identity only comes from a validated token.
    assert (await http.get("/api/me", headers={"X-MS-CLIENT-PRINCIPAL-NAME": "x@y.com"})).status_code == 401
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    for bad in (entra(aud="api://someone-else"), entra(exp_in=-600), entra(scp="User.Read"),
                entra(signer=other_key), "not-a-jwt"):
        assert (await http.get("/api/me", headers=_bearer(bad))).status_code == 401
    r = await http.get("/api/me", headers=_bearer(entra(roles=["Researcher"])))
    assert r.status_code == 200
    assert r.json()["roles"] == ["Researcher"] and "token" not in r.json()


async def test_auth_config_is_public(http, entra):
    r = await http.get("/api/auth-config")
    assert r.json() == {"enabled": True, "tenant_id": TENANT, "client_id": CLIENT,
                        "scopes": [f"api://{CLIENT}/agents.access"]}


async def test_a2a_agent_requires_token_but_card_is_public(http, entra):
    card = (await http.get("/agents/ehr/.well-known/agent-card.json")).json()
    assert "entra" in card["securitySchemes"]
    assert card["securityRequirements"][0]["schemes"]["entra"]["list"] == ["agents.access"]
    rpc = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {}}
    r = await http.post("/agents/ehr/", json=rpc, headers={"A2A-Version": "1.0"})
    assert r.status_code == 401


async def _as_user(orchestrator, token_str, slug, text):
    from app.auth import authenticate, current_user

    user = await authenticate(f"Bearer {token_str}")
    reset = current_user.set(user)
    events = []

    async def emit(e):
        events.append(e)

    try:
        return await orchestrator.call_agent(slug, text, None, emit), events
    finally:
        current_user.reset(reset)


@needs_db
async def test_clinician_sees_only_care_team_panel(orchestrator, entra):
    import sqlite3

    tok = entra(roles=["Clinician"])
    res, events = await _as_user(orchestrator, tok, "ehr", "Summarize patient Ashton Crist")
    assert res.state == "completed" and res.data["type"] == "patient_context"
    auth = next(e for e in events if e["type"] == "agent_auth")  # the agent validated the forwarded token
    assert auth["name"] == "Test User" and auth["roles"] == ["Clinician"] and "panel" in auth["policy"]
    assert "token" not in auth
    req = next(e for e in events if e["type"] == "a2a_request")
    assert req["as_user"] == {"name": "Test User", "roles": ["Clinician"]} and req["url"].endswith("/agents/ehr/")
    done = next(e for e in events if e["type"] == "agent_result")
    assert done["task_id"] and done["duration_ms"] >= 0

    con = sqlite3.connect(get_settings().synthea_db_path)
    off_panel = con.execute("SELECT id FROM patients WHERE id NOT IN (SELECT patient_id FROM care_team) "
                            "AND deathdate IS NULL LIMIT 1").fetchone()[0]
    res, _ = await _as_user(orchestrator, tok, "ehr", f"Summarize patient {off_panel}")
    assert res.data is None and "care-team panel" in res.text

    res, events = await _as_user(orchestrator, tok, "ehr", "Find patients with diabetes")
    assert "not on your panel were withheld" in res.text
    assert any("withheld" in (e.get("text") or "") for e in events if e["type"] == "a2a_event")


@needs_db
async def test_researcher_gets_only_deidentified_aggregates(orchestrator, entra):
    tok = entra(roles=["Researcher"])
    res, _ = await _as_user(orchestrator, tok, "ehr", "Summarize patient Ashton Crist")
    assert res.data is None and "Researcher role may not open individual patient records" in res.text
    res, _ = await _as_user(orchestrator, tok, "ehr", "Find patients with diabetes in Worcester County")
    assert "De-identified cohort" in res.text and "Crist" not in res.text


@needs_db
async def test_user_without_role_is_denied(orchestrator, entra):
    res, _ = await _as_user(orchestrator, entra(roles=[]), "ehr", "Find patients with diabetes")
    assert "no EHR role" in res.text
