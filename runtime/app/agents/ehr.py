"""EHR & Claims agent: answers patient and claims questions via the EHR MCP server.

This agent has **no database access** (no file, no credentials, no Azure RBAC on the data). Its tools
are thin proxies to the EHR MCP server, called with an On-Behalf-Of token for the MCP server's own
audience. The MCP server enforces the user's role and care-team panel, so even a manipulated LLM can
only get what the signed-in user is allowed to see, through a fixed set of read-only operations.
"""

from __future__ import annotations

import json
import re
from typing import Any

from app.agents.base import HealthAgent, PlannedCall, Skill, Tool, md_table
from app.auth import current_user
from app.config import get_settings
from app.mcp_servers.ehr_data import _money, access_policy_text
from app.obo import token_for

UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
COST_WORDS = ("cost", "claim", "spend", "paid", "billing", "bill", "utilization", "payer", "insurance")
NAME_STOP = {"What", "Which", "How", "Find", "Show", "Compare", "Summarize", "The", "County", "Massachusetts",
             "Patient", "Patients", "List", "Get", "Give", "Tell", "Who", "Where", "When", "Type"}

# Tests replace this with an in-process ASGI transport (httpx2) so the MCP hop is still real HTTP.
MCP_TRANSPORT = None


def mcp_url() -> str:
    s = get_settings()
    return s.mcp_ehr_url or f"{s.a2a_base_url.rstrip('/')}/mcp/ehr/"


async def call_mcp(tool: str, args: dict[str, Any]) -> tuple[Any, str]:
    """Calls one EHR MCP tool as the current user. Returns (result, how the call was authorized)."""
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    token, how = await token_for(current_user.get(), "mcp_ehr")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    kwargs: dict[str, Any] = {"headers": headers, "timeout": get_settings().http_timeout_seconds}
    if MCP_TRANSPORT is not None:
        kwargs["transport"] = MCP_TRANSPORT
    async with httpx2.AsyncClient(**kwargs) as http:
        async with Client(streamable_http_client(mcp_url(), http_client=http)) as client:
            result = await client.call_tool(tool, args)
    text = "".join(getattr(c, "text", "") for c in result.content or [])
    if result.is_error:
        if "Access denied" in text or "Unauthenticated" in text:
            raise PermissionError(_clean_error(text))
        raise ValueError(_clean_error(text))
    if result.structured_content is not None:
        data = result.structured_content
        return (data["result"] if set(data) == {"result"} else data), how
    return (json.loads(text) if text else None), how


def _clean_error(text: str) -> str:
    # MCP wraps tool exceptions as "Error executing tool x: <message>"
    return re.sub(r"^Error executing tool \w+: ", "", text).strip()


def _name_in(text: str) -> str | None:
    for a, b in re.findall(r"\b([A-Z][a-z]+)\s+([A-Z][a-z]+)\b", text):
        if a not in NAME_STOP and b not in NAME_STOP:
            return f"{a} {b}"
    return None


class EhrClaimsAgent(HealthAgent):
    slug = "ehr"
    name = "EHR & Claims Agent"
    description = (
        "Answers questions about individual patients' clinical records (conditions, medications, "
        "encounters, labs) and their insurance claims and costs. Data is 100% synthetic (Synthea). "
        "Access is enforced from the caller's Entra ID token: Clinicians see only patients on their "
        "care-team panel; Researchers get de-identified aggregate statistics only."
    )
    system_prompt = (
        "You are an EHR and claims analyst for a healthcare demo. All patient data is synthetic "
        "(Synthea). Use the tools to look up patients before answering; never invent data. "
        "If several patients match a name, list them and ask which one. Present findings as concise "
        "markdown with short sections and tables where useful. Always include the patient's county "
        "and FIPS code in patient summaries, because other agents use them. Do not give medical advice. "
        "Tools enforce the user's access rights. If a tool returns an access error, tell the user plainly "
        "that their role does not permit it; never try to work around it or guess the data."
    )
    skills = [
        Skill("patient-summary", "Patient summary",
              "Demographics, active conditions, medications, recent encounters and key labs.",
              ["Summarize patient Ashton Crist", "What medications is Lani Schaefer taking?"],
              ["ehr", "fhir", "patient"]),
        Skill("claims-costs", "Claims and cost analysis",
              "Claims history, total cost of care, payer coverage and out-of-pocket by year.",
              ["What did Neil Keeling's care cost over the last 5 years?"],
              ["claims", "cost", "utilization"]),
        Skill("cohort-search", "Cohort search",
              "Find synthetic patients by name, condition or county.",
              ["Find patients with type 2 diabetes in Worcester County"],
              ["cohort", "search"]),
    ]

    # ------------------------------------------------------------------ tools
    def build_tools(self) -> list[Tool]:
        pid = {"type": "string", "description": "Patient id (UUID) or patient name"}
        return [
            Tool("find_patients", "Search patients by name, condition text and/or county. Clinicians get "
                 "patients on their care-team panel; Researchers get de-identified cohort counts only.",
                 {"type": "object", "properties": {
                     "name": {"type": "string"},
                     "condition": {"type": "string", "description": "e.g. 'diabetes', 'hypertension'"},
                     "county": {"type": "string", "description": "e.g. 'Suffolk' or a 5-digit FIPS"},
                     "limit": {"type": "integer", "default": 10}}},
                 self._proxy('find_patients')),
            Tool("get_patient_summary",
                 "Demographics (incl. county + FIPS), active conditions, active medications, "
                 "recent encounters, latest key labs and current payer.",
                 {"type": "object", "properties": {"patient": pid}, "required": ["patient"]},
                 self._proxy('get_patient_summary')),
            Tool("list_conditions", "All conditions for a patient.",
                 {"type": "object", "properties": {"patient": pid,
                     "active_only": {"type": "boolean", "default": False}}, "required": ["patient"]},
                 self._proxy('list_conditions')),
            Tool("list_medications", "Medications for a patient.",
                 {"type": "object", "properties": {"patient": pid,
                     "active_only": {"type": "boolean", "default": True}}, "required": ["patient"]},
                 self._proxy('list_medications')),
            Tool("get_claims", "Most recent claims with cost, payer paid and patient responsibility.",
                 {"type": "object", "properties": {"patient": pid,
                     "limit": {"type": "integer", "default": 15}}, "required": ["patient"]},
                 self._proxy('get_claims')),
            Tool("summarize_costs", "Cost of care by year and encounter class, plus medication spend.",
                 {"type": "object", "properties": {"patient": pid,
                     "years": {"type": "integer", "default": 5}}, "required": ["patient"]},
                 self._proxy('summarize_costs')),
        ]

    def _proxy(self, tool: str):
        async def call(**args: Any) -> Any:
            result, _how = await call_mcp(tool, args)
            return result
        return call

    def tool_route(self, name: str) -> str:
        return "via MCP server ehr-mcp"

    def access_policy(self, user) -> str:
        return access_policy_text(user) + " Enforced by the EHR MCP server; this agent has no data access."

    def structured_output(self, results):
        for name, _args, result in reversed(results):
            if name == "get_patient_summary" and isinstance(result, dict) and "fips" in result:
                return {
                    "type": "patient_context",
                    "patient_id": result["patient_id"],
                    "name": result["name"],
                    "age": result["age"],
                    "gender": result["gender"],
                    "county": result["county"],
                    "state": result["state"],
                    "fips": result["fips"],
                    "active_conditions": [c["description"] for c in result["active_conditions"]],
                    "active_medications": [m["description"] for m in result["active_medications"]],
                }
        return None

    # -------------------------------------------------------------- mock mode
    async def mock_plan(self, query: str, data: dict[str, Any] | None = None) -> list[PlannedCall]:
        q = query.lower()
        m = UUID_RE.search(query)
        patient = m.group(0) if m else _name_in(query)
        if not patient:
            condition = next((c for c in ("diabetes", "hypertension", "asthma", "obesity", "copd",
                                          "heart failure", "kidney") if c in q), "")
            county = re.search(r"([A-Za-z]+) county", query, re.I)
            return [PlannedCall("find_patients", {"condition": condition,
                                                  "county": county.group(1) if county else ""})]
        calls = [PlannedCall("get_patient_summary", {"patient": patient})]
        if any(w in q for w in COST_WORDS):
            calls += [PlannedCall("summarize_costs", {"patient": patient}),
                      PlannedCall("get_claims", {"patient": patient, "limit": 8})]
        return calls

    async def mock_answer(self, query: str, results) -> str:
        out: list[str] = []
        for call, r in results:
            if isinstance(r, dict) and "error" in r:
                out.append(f"⚠️ {r['error']}")
            elif call.tool == "find_patients" and r.get("deidentified"):
                out.append(f"**De-identified cohort** ({r['cohort']['condition']}, {r['cohort']['county']}): "
                           f"{r['count']} patients")
                for label, key in (("Gender", "by_gender"), ("Age band", "by_age_band"), ("County", "by_county")):
                    out.append(f"**{label}**")
                    out.append(md_table([label, "Patients"], [[k, v] for k, v in r[key].items()]))
                out.append(f"_{r['note']}_")
            elif call.tool == "find_patients":
                out.append(f"**{r['count']} matching patient(s) on your care-team panel**"
                           + (f" ({r['withheld_not_on_panel']} more not on your panel were withheld)"
                              if r.get("withheld_not_on_panel") else ""))
                out.append(md_table(
                    ["Name", "Age", "Gender", "County", "FIPS", "Id"],
                    [[p["name"], p["age"], p["gender"], p["county"], p["fips"], f"`{p['patient_id']}`"]
                     for p in r["patients"]]))
            elif call.tool == "get_patient_summary":
                out.append(f"### {r['name']} — {r['age']} y/o {r['gender']}, {r['county']}, "
                           f"{r['state']} (FIPS {r['fips']})")
                out.append(f"Payer: {r['current_payer'] or 'unknown'}")
                out.append("**Active conditions:** "
                           + (", ".join(c["description"] for c in r["active_conditions"]) or "none"))
                out.append("**Active medications:** "
                           + (", ".join(m["description"] for m in r["active_medications"]) or "none"))
                if r["latest_labs"]:
                    out.append("**Latest labs:** " + "; ".join(
                        f"{k} {v['value']} {v['units'] or ''} ({v['date']})"
                        for k, v in r["latest_labs"].items()))
                out.append("**Recent encounters:**\n" + "\n".join(
                    f"- {e['start'][:10]} · {e['encounter_class']} · {e['description']}"
                    for e in r["recent_encounters"]))
            elif call.tool == "summarize_costs":
                out.append(f"### Cost of care {r['period']}: ${r['total_encounter_cost']:,.2f}")
                out.append(md_table(
                    ["Year", "Encounters", "Total", "Payer paid", "Patient paid"],
                    [[y["year"], y["encounters"], f"${_money(y['total_cost']):,.2f}",
                      f"${_money(y['payer_paid']):,.2f}", f"${y['patient_paid']:,.2f}"]
                     for y in r["by_year"]]))
                ms = r["medication_spend"]
                if ms and ms.get("total"):
                    out.append(f"Medication spend: ${_money(ms['total']):,.2f} "
                               f"(payer covered ${_money(ms['covered']):,.2f})")
            elif call.tool == "get_claims":
                out.append("**Recent claims**")
                out.append(md_table(
                    ["Date", "Type", "Description", "Payer", "Billed", "Patient owes"],
                    [[c["service_date"], c["encounter_class"], c["description"], c["payer"],
                      f"${c['total_claim_cost']:,.2f}", f"${c['patient_responsibility']:,.2f}"]
                     for c in r["claims"]]))
        return "\n\n".join(out) or "I couldn't find anything for that request."
