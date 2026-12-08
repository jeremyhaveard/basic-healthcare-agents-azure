"""Census & CDC agent: demographics (US Census ACS 5-year) and health measures (CDC PLACES)."""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.agents.base import HealthAgent, PlannedCall, Skill, Tool, md_table
from app.config import get_settings
from app.security.egress import guarded_client

CDC_PLACES_COUNTY = "https://data.cdc.gov/resource/swc5-untb.json"
CENSUS_REPORTER = "https://api.censusreporter.org/1.0/data/show/latest"
CENSUS_API = "https://api.census.gov/data/2023/acs/acs5"

# CDC PLACES measure ids (subset) -> label
MEASURES = {
    "DIABETES": "Diagnosed diabetes",
    "OBESITY": "Obesity",
    "BPHIGH": "High blood pressure",
    "HIGHCHOL": "High cholesterol",
    "CHD": "Coronary heart disease",
    "STROKE": "Stroke",
    "COPD": "COPD",
    "CASTHMA": "Current asthma",
    "KIDNEY": "Chronic kidney disease",
    "CANCER": "Cancer (non-skin)",
    "DEPRESSION": "Depression",
    "CSMOKING": "Current smoking",
    "BINGE": "Binge drinking",
    "LPA": "No leisure-time physical activity",
    "ACCESS2": "No health insurance (18-64)",
    "CHECKUP": "Annual checkup",
    "FOODINSECU": "Food insecurity",
    "ISOLATION": "Social isolation",
    "LACKTRPT": "Lack of reliable transportation",
}
KEYWORDS = {
    "diabet": "DIABETES", "obes": "OBESITY", "blood pressure": "BPHIGH", "hypertens": "BPHIGH",
    "cholesterol": "HIGHCHOL", "heart": "CHD", "stroke": "STROKE", "copd": "COPD",
    "asthma": "CASTHMA", "kidney": "KIDNEY", "cancer": "CANCER", "depress": "DEPRESSION",
    "smok": "CSMOKING", "drink": "BINGE", "physical activity": "LPA", "uninsured": "ACCESS2",
    "insurance": "ACCESS2", "checkup": "CHECKUP", "food": "FOODINSECU", "isolation": "ISOLATION",
    "transport": "LACKTRPT",
}
STATE_FIPS = {
    "AL": "01", "AK": "02", "AZ": "04", "AR": "05", "CA": "06", "CO": "08", "CT": "09", "DE": "10",
    "DC": "11", "FL": "12", "GA": "13", "HI": "15", "ID": "16", "IL": "17", "IN": "18", "IA": "19",
    "KS": "20", "KY": "21", "LA": "22", "ME": "23", "MD": "24", "MA": "25", "MI": "26", "MN": "27",
    "MS": "28", "MO": "29", "MT": "30", "NE": "31", "NV": "32", "NH": "33", "NJ": "34", "NM": "35",
    "NY": "36", "NC": "37", "ND": "38", "OH": "39", "OK": "40", "OR": "41", "PA": "42", "RI": "44",
    "SC": "45", "SD": "46", "TN": "47", "TX": "48", "UT": "49", "VT": "50", "VA": "51", "WA": "53",
    "WV": "54", "WI": "55", "WY": "56",
}
STATE_NAMES = {
    "massachusetts": "MA", "new york": "NY", "california": "CA", "texas": "TX", "florida": "FL",
    "georgia": "GA", "illinois": "IL", "pennsylvania": "PA", "ohio": "OH", "michigan": "MI",
    "connecticut": "CT", "rhode island": "RI", "new hampshire": "NH", "vermont": "VT", "maine": "ME",
    "new jersey": "NJ", "washington": "WA", "north carolina": "NC", "virginia": "VA",
}
FIPS_TO_STATE = {v: k for k, v in STATE_FIPS.items()}

# ACS variables: label -> Census Reporter column id
ACS = {
    "population": "B01003001",
    "median_age": "B01002001",
    "median_household_income": "B19013001",
    "poverty_universe": "B17001001",
    "below_poverty": "B17001002",
    "total_race_universe": "B03002001",
    "white_non_hispanic": "B03002003",
    "black_non_hispanic": "B03002004",
    "asian_non_hispanic": "B03002006",
    "hispanic": "B03002012",
}


def _f(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class PopulationHealthAgent(HealthAgent):
    shield_tool_results = True  # public API / uploaded document text is untrusted
    slug = "pophealth"
    name = "Census & CDC Population Health Agent"
    description = (
        "Answers population health questions for US counties and states: demographics and income "
        "from the Census American Community Survey, and chronic disease, risk behaviour and social "
        "needs prevalence from CDC PLACES."
    )
    system_prompt = (
        "You are a population health analyst. Use the tools to get Census ACS demographics and CDC "
        "PLACES health measures for counties (5-digit FIPS) or states. When given a county, compare "
        "it with its state and the US. Cite the data source and year. Keep answers concise markdown; "
        "use tables for comparisons. Prevalence values are age-adjusted percentages of adults."
    )
    skills = [
        Skill("demographics", "County & state demographics",
              "Population, age, income, poverty and race/ethnicity from Census ACS 5-year.",
              ["What are the demographics of Suffolk County, MA?"], ["census", "acs", "sdoh"]),
        Skill("disease-prevalence", "Chronic disease prevalence",
              "CDC PLACES prevalence (diabetes, obesity, hypertension, COPD, ...) with state and US comparison.",
              ["How does diabetes prevalence in FIPS 25027 compare to Massachusetts?"],
              ["cdc", "places", "prevalence"]),
        Skill("social-needs", "Social determinants of health",
              "Uninsured rate, food insecurity, transportation barriers and social isolation.",
              ["What social needs are most common in Hampden County, MA?"], ["sdoh"]),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._http = guarded_client("pophealth")  # egress allowlist: CDC + Census hosts only
        self._state_avg_cache: dict[tuple[str, str], dict[str, Any]] = {}

    def build_tools(self) -> list[Tool]:
        geo = {"type": "string", "description": "5-digit county FIPS, 2-letter state code, or 'Suffolk County, MA'"}
        return [
            Tool("resolve_county", "Find the 5-digit FIPS code for a county name and state.",
                 {"type": "object", "properties": {"county": {"type": "string"},
                  "state": {"type": "string", "description": "2-letter code"}}, "required": ["county", "state"]},
                 self.resolve_county),
            Tool("get_demographics", "Census ACS 5-year demographics for a county or state.",
                 {"type": "object", "properties": {"geo": geo}, "required": ["geo"]},
                 self.get_demographics),
            Tool("get_health_measures",
                 "CDC PLACES age-adjusted prevalence for a county, with state and US averages. "
                 f"Measure ids: {', '.join(MEASURES)}.",
                 {"type": "object", "properties": {
                     "fips": {"type": "string", "description": "5-digit county FIPS"},
                     "measures": {"type": "array", "items": {"type": "string"}}},
                  "required": ["fips", "measures"]},
                 self.get_health_measures),
        ]

    # ------------------------------------------------------------------ tools
    async def resolve_county(self, county: str, state: str) -> dict[str, Any]:
        name = re.sub(r"\s+county$", "", county.strip(), flags=re.I)
        st = STATE_NAMES.get(state.lower(), state.upper())
        r = await self._http.get(CDC_PLACES_COUNTY, params={
            "$select": "locationid,locationname,stateabbr", "$limit": 1,
            "stateabbr": st, "locationname": name.title()})
        r.raise_for_status()
        rows = r.json()
        if not rows:
            return {"error": f"County '{county}' not found in {st}"}
        return {"fips": rows[0]["locationid"], "county": f"{rows[0]['locationname']} County", "state": st}

    async def _geo(self, geo: str) -> tuple[str, str, str]:
        """Returns (kind, fips, label) for a FIPS, state code or 'X County, ST' string."""
        g = geo.strip()
        if re.fullmatch(r"\d{5}", g):
            return "county", g, f"county {g}"
        if g.upper() in STATE_FIPS:
            return "state", STATE_FIPS[g.upper()], g.upper()
        if g.lower() in STATE_NAMES:
            st = STATE_NAMES[g.lower()]
            return "state", STATE_FIPS[st], st
        m = re.match(r"(.+?),\s*(.+)", g)
        if m:
            res = await self.resolve_county(m.group(1), m.group(2))
            if "fips" in res:
                return "county", res["fips"], f"{res['county']}, {res['state']}"
        raise ValueError(f"Could not interpret geography '{geo}'. Use a FIPS code or 'County, ST'.")

    async def get_demographics(self, geo: str) -> dict[str, Any]:
        kind, fips, label = await self._geo(geo)
        key = get_settings().census_api_key
        values = await (self._acs_census_api(kind, fips, key) if key else self._acs_census_reporter(kind, fips))
        name, release, v = values
        pop = v.get("population")
        pct = lambda n: round(100 * n / pop, 1) if (n is not None and pop) else None  # noqa: E731
        poverty = (round(100 * v["below_poverty"] / v["poverty_universe"], 1)
                   if v.get("below_poverty") is not None and v.get("poverty_universe") else None)
        return {
            "geography": name or label,
            "fips": fips,
            "source": f"US Census Bureau American Community Survey ({release})",
            "population": pop,
            "median_age": v.get("median_age"),
            "median_household_income": v.get("median_household_income"),
            "poverty_rate_pct": poverty,
            "race_ethnicity_pct": {
                "White (non-Hispanic)": pct(v.get("white_non_hispanic")),
                "Black (non-Hispanic)": pct(v.get("black_non_hispanic")),
                "Asian (non-Hispanic)": pct(v.get("asian_non_hispanic")),
                "Hispanic or Latino": pct(v.get("hispanic")),
            },
        }

    async def _acs_census_reporter(self, kind: str, fips: str):
        geo_id = f"05000US{fips}" if kind == "county" else f"04000US{fips}"
        tables = sorted({c[:6] for c in ACS.values()})
        r = await self._http.get(CENSUS_REPORTER, params={"table_ids": ",".join(tables), "geo_ids": geo_id})
        r.raise_for_status()
        body = r.json()
        data = body["data"][geo_id]
        values = {}
        for label, col in ACS.items():
            values[label] = _f(data.get(col[:6], {}).get("estimate", {}).get(col))
        name = body.get("geography", {}).get(geo_id, {}).get("name")
        release = body.get("release", {}).get("name", "latest")
        return name, release, values

    async def _acs_census_api(self, kind: str, fips: str, key: str):
        cols = {label: f"{c[:6]}_{c[6:]}E" for label, c in ACS.items()}
        params = {"get": "NAME," + ",".join(cols.values()), "key": key}
        if kind == "county":
            params.update({"for": f"county:{fips[2:]}", "in": f"state:{fips[:2]}"})
        else:
            params["for"] = f"state:{fips}"
        r = await self._http.get(CENSUS_API, params=params)
        r.raise_for_status()
        header, row = r.json()[:2]
        rec = dict(zip(header, row))
        return rec["NAME"], "ACS 2023 5-year", {label: _f(rec.get(var)) for label, var in cols.items()}

    async def _places(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        r = await self._http.get(CDC_PLACES_COUNTY, params={
            "datavaluetypeid": "AgeAdjPrv", "$limit": 50000, **params})
        r.raise_for_status()
        return r.json()

    async def _weighted_avg(self, measure: str, state: str | None) -> dict[str, Any]:
        """Adult-population-weighted mean of county values (state or national)."""
        cache_key = (measure, state or "US")
        if cache_key in self._state_avg_cache:
            return self._state_avg_cache[cache_key]
        params = {"measureid": measure, "$select": "year,data_value,totalpop18plus,stateabbr"}
        if state:
            params["stateabbr"] = state
        rows = await self._places(params)
        latest = max((r["year"] for r in rows), default=None)
        num = den = 0.0
        for r in rows:
            if r["year"] == latest and _f(r.get("data_value")) is not None and _f(r.get("totalpop18plus")):
                w = float(r["totalpop18plus"])
                num += float(r["data_value"]) * w
                den += w
        result = {"value": round(num / den, 1) if den else None, "year": latest}
        self._state_avg_cache[cache_key] = result
        return result

    async def get_health_measures(self, fips: str, measures: list[str]) -> dict[str, Any]:
        measures = [m.upper() for m in measures if m.upper() in MEASURES] or ["DIABETES"]
        in_list = ",".join(f"'{m}'" for m in measures)
        rows = await self._places({"locationid": fips, "$where": f"measureid in ({in_list})",
                                   "$order": "year DESC"})
        if not rows:
            return {"error": f"No CDC PLACES data for FIPS {fips}"}
        state = rows[0]["stateabbr"]
        out = []
        for m in measures:
            row = next((r for r in rows if r["measureid"] == m), None)
            if not row:
                continue
            st = await self._weighted_avg(m, state)
            us = await self._weighted_avg(m, None)
            out.append({
                "measure_id": m,
                "measure": MEASURES[m],
                "year": row["year"],
                "county_pct": _f(row["data_value"]),
                "ci_95": [_f(row.get("low_confidence_limit")), _f(row.get("high_confidence_limit"))],
                "state_avg_pct": st["value"],
                "us_avg_pct": us["value"],
            })
        return {
            "county": f"{rows[0]['locationname']} County, {state}",
            "fips": fips,
            "source": "CDC PLACES (BRFSS model-based estimates), age-adjusted prevalence among adults",
            "adult_population": rows[0].get("totalpop18plus"),
            "measures": out,
        }

    def structured_output(self, results):
        for name, _args, result in reversed(results):
            if name == "get_health_measures" and isinstance(result, dict) and "measures" in result:
                return {"type": "health_measures", **result}
        return None

    # -------------------------------------------------------------- mock mode
    async def mock_plan(self, query: str, data: dict[str, Any] | None = None) -> list[PlannedCall]:
        q = query.lower()
        fips_m = re.search(r"\b(\d{5})\b", query)
        measures = sorted({mid for kw, mid in KEYWORDS.items() if kw in q})
        if data and data.get("fips"):
            fips = data["fips"]
            # Patient context from the EHR agent: look at the patient's own chronic conditions too.
            conds = " ".join(data.get("active_conditions", [])).lower()
            measures = sorted(set(measures) | {mid for kw, mid in KEYWORDS.items()
                                               if kw in conds and mid in MEASURES})
        elif fips_m:
            fips = fips_m.group(1)
        else:
            county_m = re.search(r"([A-Za-z]+(?: [A-Za-z]+)?) county(?:,?\s*([A-Za-z]{2}\b|[A-Za-z ]+))?", query, re.I)
            if county_m:
                state = (county_m.group(2) or "MA").strip()
                res = await self.resolve_county(county_m.group(1).split()[-1], state)
                fips = res.get("fips")
            else:
                st = next((code for name, code in STATE_NAMES.items() if name in q), None)
                if st:
                    return [PlannedCall("get_demographics", {"geo": st})]
                fips = None
        if not fips:
            return [PlannedCall("get_demographics", {"geo": "MA"})]
        calls = [PlannedCall("get_health_measures",
                             {"fips": fips, "measures": measures or ["DIABETES", "OBESITY", "BPHIGH", "ACCESS2"]})]
        if any(w in q for w in ("demograph", "population", "income", "poverty", "race", "census", "age")) or not measures:
            calls.insert(0, PlannedCall("get_demographics", {"geo": fips}))
        return calls

    async def mock_answer(self, query: str, results) -> str:
        out: list[str] = []
        for call, r in results:
            if isinstance(r, dict) and "error" in r:
                out.append(f"⚠️ {r['error']}")
            elif call.tool == "get_demographics":
                inc = r["median_household_income"]
                out.append(f"### Demographics — {r['geography']}")
                out.append(md_table(["Metric", "Value"], [
                    ["Population", f"{r['population']:,.0f}" if r["population"] else "n/a"],
                    ["Median age", r["median_age"]],
                    ["Median household income", f"${inc:,.0f}" if inc else "n/a"],
                    ["Poverty rate", f"{r['poverty_rate_pct']}%"],
                    *[[k, f"{v}%"] for k, v in r["race_ethnicity_pct"].items()],
                ]))
                out.append(f"_Source: {r['source']}_")
            elif call.tool == "get_health_measures":
                out.append(f"### Health measures — {r['county']} (FIPS {r['fips']})")
                out.append(md_table(["Measure", "County", "State avg", "US avg", "Year"], [
                    [m["measure"], f"{m['county_pct']}%", f"{m['state_avg_pct']}%", f"{m['us_avg_pct']}%", m["year"]]
                    for m in r["measures"]]))
                out.append(f"_Source: {r['source']}_")
        return "\n\n".join(out) or "I couldn't find population data for that request."
