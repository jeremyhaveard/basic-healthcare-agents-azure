"""EHR & Claims agent: patient records and claims from the Synthea synthetic dataset (SQLite, read-only)."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Any

from app.agents.base import HealthAgent, PlannedCall, Skill, Tool, md_table
from app.auth import ROLE_CLINICIAN, ROLE_RESEARCHER, audit, require_user
from app.config import get_settings

KEY_LABS = {
    "4548-4": "HbA1c",
    "2339-0": "Glucose",
    "39156-5": "BMI",
    "8480-6": "Systolic BP",
    "8462-4": "Diastolic BP",
    "2093-3": "Total cholesterol",
    "33914-3": "eGFR",
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
COST_WORDS = ("cost", "claim", "spend", "paid", "billing", "bill", "utilization", "payer", "insurance")
# Synthea social-history "findings" are noise for clinical summaries.
NON_CLINICAL = ("(finding)", "(situation)", "(person)")


def clean_name(value: str | None) -> str:
    """Synthea appends digits to names (e.g. 'Ashton21'); strip them for display."""
    return re.sub(r"\d+", "", value or "").strip()


def age_of(birthdate: str | None, deathdate: str | None = None) -> int | None:
    if not birthdate:
        return None
    b = date.fromisoformat(birthdate[:10])
    end = date.fromisoformat(deathdate[:10]) if deathdate else date.today()
    return end.year - b.year - ((end.month, end.day) < (b.month, b.day))


def _money(v: Any) -> float:
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


SMALL_CELL = 5  # suppress aggregate counts below this (standard de-identification practice)


@dataclass(frozen=True)
class Access:
    """What the current user may see. Derived from the validated token, never from the prompt."""

    role: str  # "clinician" | "researcher"
    panel: str | None = None
    patient_ids: frozenset[str] = frozenset()


def _band(age: int | None) -> str:
    if age is None:
        return "unknown"
    lo = min(age // 10 * 10, 80)
    return "80+" if lo == 80 else f"{lo}-{lo + 9}"


def _suppress(counter: Counter) -> dict[str, Any]:
    return {k: (v if v >= SMALL_CELL else f"<{SMALL_CELL}") for k, v in counter.most_common()}


class EhrDb:
    """Read-only SQLite access. Calls run in a worker thread to keep the event loop free."""

    def __init__(self) -> None:
        self.path = get_settings().synthea_db_path

    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        if not self.path.exists():
            raise RuntimeError(
                f"Synthea database not found at {self.path}. Run scripts/load_synthea.py first."
            )
        con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, params).fetchall()]
        finally:
            con.close()

    async def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._query, sql, params)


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

    def __init__(self) -> None:
        self.db = EhrDb()
        super().__init__()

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
                 self.find_patients),
            Tool("get_patient_summary",
                 "Demographics (incl. county + FIPS), active conditions, active medications, "
                 "recent encounters, latest key labs and current payer.",
                 {"type": "object", "properties": {"patient": pid}, "required": ["patient"]},
                 self.get_patient_summary),
            Tool("list_conditions", "All conditions for a patient.",
                 {"type": "object", "properties": {"patient": pid,
                     "active_only": {"type": "boolean", "default": False}}, "required": ["patient"]},
                 self.list_conditions),
            Tool("list_medications", "Medications for a patient.",
                 {"type": "object", "properties": {"patient": pid,
                     "active_only": {"type": "boolean", "default": True}}, "required": ["patient"]},
                 self.list_medications),
            Tool("get_claims", "Most recent claims with cost, payer paid and patient responsibility.",
                 {"type": "object", "properties": {"patient": pid,
                     "limit": {"type": "integer", "default": 15}}, "required": ["patient"]},
                 self.get_claims),
            Tool("summarize_costs", "Cost of care by year and encounter class, plus medication spend.",
                 {"type": "object", "properties": {"patient": pid,
                     "years": {"type": "integer", "default": 5}}, "required": ["patient"]},
                 self.summarize_costs),
        ]

    # ----------------------------------------------------------- access control
    async def _access(self) -> Access:
        """Policy decision point for the EHR: roles from the token + care-team relationships."""
        user = require_user()
        s = get_settings()
        if user.has_role(ROLE_CLINICIAN):
            panel = s.clinician_panels.get(user.oid, s.default_care_panel)
            rows = await self.db.query("SELECT patient_id FROM care_team WHERE panel = ?", (panel,))
            return Access("clinician", panel, frozenset(r["patient_id"] for r in rows))
        if user.has_role(ROLE_RESEARCHER):
            return Access("researcher")
        audit("ehr_denied", reason="no_ehr_role")
        raise PermissionError("Access denied: your account has no EHR role (Clinician or Researcher).")

    async def _resolve(self, patient: str, tool: str = "") -> dict[str, Any]:
        """Resolve a UUID or name to exactly one patient the current user may open."""
        access = await self._access()
        if access.role == "researcher":
            audit("ehr_denied", tool=tool, reason="researcher_record_level")
            raise PermissionError("Access denied: the Researcher role may not open individual patient "
                                  "records. Ask for de-identified cohort statistics instead.")
        if UUID_RE.fullmatch(patient.strip()):
            rows = await self.db.query("SELECT * FROM patients WHERE id = ?", (patient.strip(),))
        else:
            rows = await self._match_name(patient)
        # Only patients on the clinician's panel exist for them (don't confirm others exist).
        allowed = [r for r in rows if r["id"] in access.patient_ids]
        if rows and not allowed:
            audit("ehr_denied", tool=tool, reason="not_on_panel", panel=access.panel)
        rows = allowed
        if not rows:
            raise ValueError(f"No patient found for '{patient}' on your care-team panel")
        if len(rows) > 1:
            names = ", ".join(f"{clean_name(r['first'])} {clean_name(r['last'])} ({r['id']})" for r in rows[:5])
            raise ValueError(f"'{patient}' matches several patients: {names}")
        audit("ehr_access", tool=tool, patient=rows[0]["id"], decision="allow", panel=access.panel)
        return rows[0]

    async def _match_name(self, text: str) -> list[dict[str, Any]]:
        all_patients = await self.db.query("SELECT * FROM patients")
        words = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", text)}
        scored = []
        for p in all_patients:
            first, last = clean_name(p["first"]).lower(), clean_name(p["last"]).lower()
            score = (first in words) + (last in words)
            if score:
                scored.append((score, p))
        if not scored:
            return []
        best = max(s for s, _ in scored)
        return [p for s, p in scored if s == best]

    @staticmethod
    def _patient_header(p: dict[str, Any]) -> dict[str, Any]:
        return {
            "patient_id": p["id"],
            "name": f"{clean_name(p['first'])} {clean_name(p['last'])}",
            "gender": p["gender"],
            "age": age_of(p["birthdate"], p["deathdate"]),
            "deceased": bool(p["deathdate"]),
            "race": p["race"],
            "ethnicity": p["ethnicity"],
            "city": p["city"],
            "county": p["county"],
            "state": p["state"],
            "fips": p["fips"],
            "income": p["income"],
        }

    async def find_patients(self, name: str = "", condition: str = "", county: str = "",
                            limit: int = 10) -> dict[str, Any]:
        access = await self._access()
        if access.role == "researcher" and name:
            audit("ehr_denied", tool="find_patients", reason="researcher_name_search")
            raise PermissionError("Access denied: the Researcher role may not search patients by name.")
        rows = await self._match_name(name) if name else await self.db.query("SELECT * FROM patients")
        if condition:
            ids = {r["patient_id"] for r in await self.db.query(
                "SELECT DISTINCT patient_id FROM conditions WHERE description LIKE ? AND stop IS NULL",
                (f"%{condition}%",))}
            rows = [r for r in rows if r["id"] in ids]
        if county:
            c = county.lower().replace("county", "").strip()
            rows = [r for r in rows if r["fips"] == c or c in (r["county"] or "").lower()]
        rows = [r for r in rows if not r["deathdate"]] or rows
        if access.role == "researcher":
            audit("ehr_aggregate", tool="find_patients", cohort=len(rows))
            return self._deidentified(rows, condition, county)
        visible = [r for r in rows if r["id"] in access.patient_ids]
        audit("ehr_access", tool="find_patients", decision="filter", panel=access.panel,
              shown=len(visible), withheld=len(rows) - len(visible))
        return {"count": len(visible), "care_team_panel": access.panel,
                "withheld_not_on_panel": len(rows) - len(visible),
                "patients": [self._patient_header(r) for r in visible[:limit]]}

    def _deidentified(self, rows: list[dict[str, Any]], condition: str, county: str) -> dict[str, Any]:
        """Aggregate cohort statistics with no identifiers and small cells suppressed."""
        ages = [age_of(r["birthdate"], r["deathdate"]) for r in rows]
        return {
            "deidentified": True,
            "cohort": {"condition": condition or "any", "county": county or "any"},
            "count": len(rows) if len(rows) >= SMALL_CELL else f"<{SMALL_CELL}",
            "by_gender": _suppress(Counter(r["gender"] for r in rows)),
            "by_age_band": _suppress(Counter(_band(a) for a in ages)),
            "by_county": _suppress(Counter(r["county"] for r in rows)),
            "note": f"De-identified: no names, ids or dates; counts under {SMALL_CELL} suppressed.",
        }

    async def get_patient_summary(self, patient: str) -> dict[str, Any]:
        p = await self._resolve(patient, "get_patient_summary")
        pid = p["id"]
        conditions, meds, encounters, payer = await asyncio.gather(
            self.db.query("SELECT start, description, code FROM conditions WHERE patient_id=? "
                          "AND stop IS NULL ORDER BY start", (pid,)),
            self.db.query("SELECT start, description, reason FROM medications WHERE patient_id=? "
                          "AND stop IS NULL ORDER BY start", (pid,)),
            self.db.query("SELECT start, encounter_class, description, reason FROM encounters "
                          "WHERE patient_id=? ORDER BY start DESC LIMIT 5", (pid,)),
            self.db.query("SELECT py.name FROM encounters e JOIN payers py ON py.id=e.payer_id "
                          "WHERE e.patient_id=? ORDER BY e.start DESC LIMIT 1", (pid,)),
        )
        labs = {}
        for code, label in KEY_LABS.items():
            r = await self.db.query("SELECT date, value, units FROM observations WHERE patient_id=? "
                                    "AND code=? ORDER BY date DESC LIMIT 1", (pid, code))
            if r:
                labs[label] = {"value": r[0]["value"], "units": r[0]["units"], "date": r[0]["date"][:10]}
        return {
            **self._patient_header(p),
            "current_payer": payer[0]["name"] if payer else None,
            "active_conditions": [c for c in conditions
                                  if not c["description"].endswith(NON_CLINICAL)],
            "active_medications": meds,
            "recent_encounters": encounters,
            "latest_labs": labs,
        }

    async def list_conditions(self, patient: str, active_only: bool = False) -> dict[str, Any]:
        p = await self._resolve(patient, "list_conditions")
        sql = "SELECT start, stop, code, description FROM conditions WHERE patient_id=?"
        if active_only:
            sql += " AND stop IS NULL"
        return {"patient": self._patient_header(p)["name"],
                "conditions": await self.db.query(sql + " ORDER BY start", (p["id"],))}

    async def list_medications(self, patient: str, active_only: bool = True) -> dict[str, Any]:
        p = await self._resolve(patient, "list_medications")
        sql = "SELECT start, stop, description, reason, total_cost FROM medications WHERE patient_id=?"
        if active_only:
            sql += " AND stop IS NULL"
        return {"patient": self._patient_header(p)["name"],
                "medications": await self.db.query(sql + " ORDER BY start DESC LIMIT 50", (p["id"],))}

    async def get_claims(self, patient: str, limit: int = 15) -> dict[str, Any]:
        p = await self._resolve(patient, "get_claims")
        rows = await self.db.query(
            "SELECT c.id AS claim_id, substr(c.service_date,1,10) AS service_date, "
            "e.encounter_class, e.description, py.name AS payer, e.total_claim_cost, "
            "e.payer_coverage, c.status_primary "
            "FROM claims c JOIN encounters e ON e.id = c.encounter_id "
            "LEFT JOIN payers py ON py.id = e.payer_id "
            # One encounter can produce several claims (visit, meds); costs live on the encounter.
            "WHERE c.patient_id=? GROUP BY c.encounter_id ORDER BY c.service_date DESC LIMIT ?",
            (p["id"], limit))
        for r in rows:
            r["total_claim_cost"] = _money(r["total_claim_cost"])
            r["payer_coverage"] = _money(r["payer_coverage"])
            r["patient_responsibility"] = round(r["total_claim_cost"] - r["payer_coverage"], 2)
        return {"patient": self._patient_header(p)["name"], "claims": rows}

    async def summarize_costs(self, patient: str, years: int = 5) -> dict[str, Any]:
        p = await self._resolve(patient, "summarize_costs")
        since = f"{date.today().year - years + 1}-01-01"
        by_year = await self.db.query(
            "SELECT substr(start,1,4) AS year, COUNT(*) AS encounters, "
            "ROUND(SUM(total_claim_cost),2) AS total_cost, ROUND(SUM(payer_coverage),2) AS payer_paid "
            "FROM encounters WHERE patient_id=? AND start>=? GROUP BY 1 ORDER BY 1", (p["id"], since))
        by_class = await self.db.query(
            "SELECT encounter_class, COUNT(*) AS encounters, ROUND(SUM(total_claim_cost),2) AS total_cost "
            "FROM encounters WHERE patient_id=? AND start>=? GROUP BY 1 ORDER BY 3 DESC", (p["id"], since))
        meds = await self.db.query(
            "SELECT ROUND(SUM(total_cost),2) AS total, ROUND(SUM(payer_coverage),2) AS covered "
            "FROM medications WHERE patient_id=? AND start>=?", (p["id"], since))
        for r in by_year:
            r["patient_paid"] = round(_money(r["total_cost"]) - _money(r["payer_paid"]), 2)
        total = sum(_money(r["total_cost"]) for r in by_year)
        return {
            "patient": self._patient_header(p)["name"],
            "period": f"{since[:4]}-{date.today().year}",
            "total_encounter_cost": round(total, 2),
            "by_year": by_year,
            "by_encounter_class": by_class,
            "medication_spend": meds[0] if meds else {},
        }

    def access_policy(self, user) -> str:
        if user.has_role(ROLE_CLINICIAN):
            panel = get_settings().clinician_panels.get(user.oid, get_settings().default_care_panel)
            return (f"Clinician: full records, but only for patients on care-team panel '{panel}'. "
                    "Other patients are treated as not found; searches report how many were withheld.")
        if user.has_role(ROLE_RESEARCHER):
            return ("Researcher: no patient-level records or name searches. Cohort questions return "
                    f"de-identified aggregates; counts under {SMALL_CELL} are suppressed.")
        return "No EHR role in token: every EHR tool is denied."

    # ------------------------------------------------------- structured output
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
        patient = m.group(0) if m else None
        if not patient:
            matches = await self._match_name(query)
            if len(matches) == 1:
                patient = matches[0]["id"]
            elif matches:
                return [PlannedCall("find_patients", {"name": query})]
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
