"""Clinical Trial Protocol agent: ClinicalTrials.gov search, protocol summaries and eligibility pre-screening."""

from __future__ import annotations

import re
from typing import Any

import httpx

from app import protocols
from app.agents.base import HealthAgent, PlannedCall, Skill, Tool, md_table
from app.config import get_settings
from app.security.egress import guarded_client

CTGOV = "https://clinicaltrials.gov/api/v2/studies"
NCT_RE = re.compile(r"\bNCT\d{8}\b", re.I)
DOC_RE = re.compile(r"protocol(?:[ _-]?doc(?:ument)?)?(?: id)?[:\s]+([0-9a-f]{12})", re.I)
CONDITIONS = [
    "type 2 diabetes", "type 1 diabetes", "prediabetes", "diabetes", "hypertension", "heart failure",
    "obesity", "asthma", "copd", "chronic kidney disease", "breast cancer", "lung cancer",
    "prostate cancer", "colorectal cancer", "alzheimer", "depression", "osteoarthritis",
    "rheumatoid arthritis", "atrial fibrillation", "anemia", "hyperlipidemia", "metabolic syndrome",
]
STATES = [
    "Massachusetts", "New York", "California", "Texas", "Florida", "Georgia", "Illinois",
    "Pennsylvania", "Ohio", "Michigan", "Connecticut", "Rhode Island", "New Hampshire", "Washington",
]


def _age_years(text: str | None) -> float | None:
    """'18 Years' -> 18.0, '6 Months' -> 0.5."""
    if not text:
        return None
    m = re.match(r"(\d+)\s*(year|month|week|day)", text, re.I)
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2).lower()
    return n / {"year": 1, "month": 12, "week": 52, "day": 365}[unit]


def _summarize_study(s: dict[str, Any], state: str | None = None) -> dict[str, Any]:
    ps = s.get("protocolSection", {})
    ident = ps.get("identificationModule", {})
    status = ps.get("statusModule", {})
    design = ps.get("designModule", {})
    elig = ps.get("eligibilityModule", {})
    locs = ps.get("contactsLocationsModule", {}).get("locations", [])
    in_state = [f"{l.get('facility', '?')} ({l.get('city', '')})" for l in locs
                if state and (l.get("state") or "").lower() == state.lower()]
    return {
        "nct_id": ident.get("nctId"),
        "title": ident.get("briefTitle"),
        "status": status.get("overallStatus"),
        "phases": design.get("phases", []),
        "enrollment": design.get("enrollmentInfo", {}).get("count"),
        "sponsor": ps.get("sponsorCollaboratorsModule", {}).get("leadSponsor", {}).get("name"),
        "conditions": ps.get("conditionsModule", {}).get("conditions", []),
        "sex": elig.get("sex"),
        "min_age": elig.get("minimumAge"),
        "max_age": elig.get("maximumAge"),
        "site_count": len(locs),
        "sites_in_state": in_state[:5],
        "url": f"https://clinicaltrials.gov/study/{ident.get('nctId')}",
    }


class ClinicalTrialAgent(HealthAgent):
    shield_tool_results = True  # public API / uploaded document text is untrusted
    slug = "trials"
    name = "Clinical Trial Protocol Agent"
    description = (
        "Finds clinical trials on ClinicalTrials.gov, summarizes trial protocols (registry records or "
        "uploaded protocol PDFs) and pre-screens patients against eligibility criteria."
    )
    system_prompt = (
        "You are a clinical trial protocol specialist. Use the tools to search ClinicalTrials.gov, read "
        "trial records and uploaded protocol documents. When a patient profile is provided, pre-screen "
        "against the eligibility criteria: list which criteria appear met, not met, or need more "
        "information. Be explicit that this is a pre-screen for a demo, not an enrollment decision. "
        "Always cite NCT ids with links. Answer in concise markdown."
    )
    skills = [
        Skill("trial-search", "Trial search",
              "Search recruiting trials by condition, location, age and sex.",
              ["Find recruiting type 2 diabetes trials in Massachusetts"], ["clinicaltrials.gov", "search"]),
        Skill("protocol-summary", "Protocol summary",
              "Summarize design, arms, endpoints and eligibility for an NCT id or an uploaded protocol PDF.",
              ["Summarize NCT05822609", "Summarize the uploaded protocol"], ["protocol", "summary"]),
        Skill("eligibility-prescreen", "Eligibility pre-screen",
              "Match a patient profile against trial eligibility criteria.",
              ["Which diabetes trials might a 62-year-old woman in Worcester, MA qualify for?"],
              ["eligibility", "matching"]),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._http = guarded_client("trials")  # egress allowlist: clinicaltrials.gov only

    def build_tools(self) -> list[Tool]:
        return [
            Tool("search_trials", "Search ClinicalTrials.gov studies.",
                 {"type": "object", "properties": {
                     "condition": {"type": "string"},
                     "location": {"type": "string", "description": "US state name, e.g. 'Massachusetts'"},
                     "keywords": {"type": "string"},
                     "recruiting_only": {"type": "boolean", "default": True},
                     "patient_age": {"type": "integer", "description": "filter by eligible age"},
                     "patient_sex": {"type": "string", "enum": ["MALE", "FEMALE"]},
                     "limit": {"type": "integer", "default": 8}},
                  "required": ["condition"]},
                 self.search_trials),
            Tool("get_trial", "Full details of one trial: summary, design, arms, outcomes, eligibility criteria.",
                 {"type": "object", "properties": {"nct_id": {"type": "string"}}, "required": ["nct_id"]},
                 self.get_trial),
            Tool("get_protocol_document",
                 "Text and detected sections of a protocol PDF the user uploaded (by document id).",
                 {"type": "object", "properties": {"doc_id": {"type": "string"}}, "required": ["doc_id"]},
                 self.get_protocol_document),
        ]

    # ------------------------------------------------------------------ tools
    async def search_trials(self, condition: str, location: str = "", keywords: str = "",
                            recruiting_only: bool = True, patient_age: int | None = None,
                            patient_sex: str | None = None, limit: int = 8) -> dict[str, Any]:
        params: dict[str, Any] = {"query.cond": condition, "pageSize": 50, "countTotal": "true"}
        if location:
            params["query.locn"] = location
        if keywords:
            params["query.term"] = keywords
        if recruiting_only:
            params["filter.overallStatus"] = "RECRUITING"
        r = await self._http.get(CTGOV, params=params)
        r.raise_for_status()
        body = r.json()
        studies = [_summarize_study(s, location or None) for s in body.get("studies", [])]
        if patient_age is not None:
            studies = [s for s in studies
                       if (_age_years(s["min_age"]) or 0) <= patient_age <= (_age_years(s["max_age"]) or 200)]
        if patient_sex:
            studies = [s for s in studies if s["sex"] in (None, "ALL", patient_sex.upper())]
        if location:  # prefer trials with a site in the requested state
            studies.sort(key=lambda s: -len(s["sites_in_state"]))
        return {"total_matching_registry": body.get("totalCount"), "returned": len(studies[:limit]),
                "trials": studies[:limit]}

    async def get_trial(self, nct_id: str) -> dict[str, Any]:
        r = await self._http.get(f"{CTGOV}/{nct_id.upper()}")
        if r.status_code == 404:
            return {"error": f"{nct_id} not found on ClinicalTrials.gov"}
        r.raise_for_status()
        s = r.json()
        ps = s.get("protocolSection", {})
        arms = ps.get("armsInterventionsModule", {})
        outcomes = ps.get("outcomesModule", {})
        design = ps.get("designModule", {})
        return {
            **_summarize_study(s),
            "brief_summary": ps.get("descriptionModule", {}).get("briefSummary", "")[:2000],
            "study_type": design.get("studyType"),
            "allocation": design.get("designInfo", {}).get("allocation"),
            "masking": design.get("designInfo", {}).get("maskingInfo", {}).get("masking"),
            "arms": [{"label": a.get("label"), "type": a.get("type"), "description": (a.get("description") or "")[:300]}
                     for a in arms.get("armGroups", [])],
            "interventions": [f"{i.get('type')}: {i.get('name')}" for i in arms.get("interventions", [])],
            "primary_outcomes": [f"{o.get('measure')} ({o.get('timeFrame')})" for o in outcomes.get("primaryOutcomes", [])],
            "secondary_outcomes": [o.get("measure") for o in outcomes.get("secondaryOutcomes", [])][:8],
            "eligibility_criteria": ps.get("eligibilityModule", {}).get("eligibilityCriteria", "")[:6000],
            "healthy_volunteers": ps.get("eligibilityModule", {}).get("healthyVolunteers"),
        }

    async def get_protocol_document(self, doc_id: str) -> dict[str, Any]:
        doc = protocols.get(doc_id)
        if not doc:
            return {"error": f"No uploaded protocol with id {doc_id}"}
        return {"doc_id": doc.id, "filename": doc.filename, "pages": doc.pages,
                "sections": protocols.extract_sections(doc.text), "text_excerpt": doc.text[:8000]}

    def structured_output(self, results):
        trials = [t for name, _a, r in results if name == "search_trials" and isinstance(r, dict)
                  for t in r.get("trials", [])]
        if trials:
            return {"type": "trial_list", "trials": [
                {k: t[k] for k in ("nct_id", "title", "phases", "status", "url")} for t in trials]}
        return None

    # -------------------------------------------------------------- mock mode
    async def mock_plan(self, query: str, data: dict[str, Any] | None = None) -> list[PlannedCall]:
        q = query.lower()
        if doc := DOC_RE.search(query):
            return [PlannedCall("get_protocol_document", {"doc_id": doc.group(1)})]
        if nct := NCT_RE.search(query):
            return [PlannedCall("get_trial", {"nct_id": nct.group(0).upper()})]
        text = q + " " + " ".join((data or {}).get("active_conditions", [])).lower()
        text = text.replace("diabetes mellitus type 2", "type 2 diabetes").replace("diabetes mellitus type 1", "type 1 diabetes")
        condition = next((c for c in CONDITIONS if c in text), None)
        if condition is None:
            m = re.search(r"(?:trials?|studies) (?:for|on|in) ([a-z0-9 \-]+?)(?: in | near |\?|$)", q)
            condition = m.group(1).strip() if m else "diabetes"
        location = next((s for s in STATES if s.lower() in q), None)
        args: dict[str, Any] = {"condition": condition, "limit": 6}
        if data:
            location = location or data.get("state")
            if data.get("age") is not None:
                args["patient_age"] = int(data["age"])
            if data.get("gender") in ("M", "F"):
                args["patient_sex"] = "MALE" if data["gender"] == "M" else "FEMALE"
        if location:
            args["location"] = location
        return [PlannedCall("search_trials", args)]

    async def mock_answer(self, query: str, results) -> str:
        out: list[str] = []
        for call, r in results:
            if isinstance(r, dict) and "error" in r:
                out.append(f"⚠️ {r['error']}")
            elif call.tool == "search_trials":
                a = call.args
                who = ""
                if "patient_age" in a:
                    who = f" eligible by age/sex for a {a['patient_age']}-year-old {a.get('patient_sex', '').lower()} patient"
                out.append(f"### Recruiting trials for **{a['condition']}**"
                           f"{' in ' + a['location'] if a.get('location') else ''}{who}")
                out.append(f"{r['total_matching_registry']} registry matches; showing {r['returned']}.")
                out.append(md_table(["Trial", "Phase", "Ages", "Sex", "Sites in state", "Sponsor"], [
                    [f"[{t['nct_id']}]({t['url']}) {t['title'][:80]}", ", ".join(t["phases"]) or "n/a",
                     f"{t['min_age'] or '–'} to {t['max_age'] or '–'}", t["sex"] or "ALL",
                     len(t["sites_in_state"]), t["sponsor"]] for t in r["trials"]]))
                if "patient_age" in a:
                    out.append("_Pre-screen covers age, sex and location only. Full inclusion/exclusion "
                               "criteria must be reviewed by the study team._")
            elif call.tool == "get_trial":
                out.append(f"### [{r['nct_id']}]({r['url']}) — {r['title']}")
                out.append(f"**Status:** {r['status']} · **Phase:** {', '.join(r['phases']) or 'n/a'} · "
                           f"**Enrollment:** {r['enrollment']} · **Sponsor:** {r['sponsor']}")
                out.append(f"**Design:** {r['study_type']}, {r['allocation'] or ''}, masking {r['masking'] or 'none'}")
                out.append(r["brief_summary"][:800])
                if r["interventions"]:
                    out.append("**Interventions:** " + "; ".join(r["interventions"]))
                if r["primary_outcomes"]:
                    out.append("**Primary outcomes:**\n" + "\n".join(f"- {o}" for o in r["primary_outcomes"]))
                out.append(f"**Eligibility:** {r['sex']}, {r['min_age'] or '–'} to {r['max_age'] or '–'}\n\n"
                           f"```\n{r['eligibility_criteria'][:1500]}\n```")
            elif call.tool == "get_protocol_document":
                out.append(f"### Protocol: {r['filename']} ({r['pages']} pages)")
                if r["sections"]:
                    for key, body in r["sections"].items():
                        out.append(f"**{key.replace('_', ' ').title()}**\n\n```\n{body[:900]}\n```")
                else:
                    out.append(f"```\n{r['text_excerpt'][:1500]}\n```")
        return "\n\n".join(out) or "I couldn't find any trials for that request."
