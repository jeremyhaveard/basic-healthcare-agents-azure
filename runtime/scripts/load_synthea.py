"""Download the Synthea synthetic sample data (CSV) and load it into SQLite.

Usage:
    uv run python scripts/load_synthea.py [--zip path/to/local.zip] [--db data/synthea.db]

The data is 100% synthetic (https://synthea.mitre.org). Identifier-like
columns (SSN, driver's license, passport) are dropped anyway, so the demo
never displays anything that looks like a real identifier.
"""

from __future__ import annotations

import argparse
import csv
import io
import sqlite3
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

SYNTHEA_CSV_URL = (
    "https://synthetichealth.github.io/synthea-sample-data/downloads/latest/"
    "synthea_sample_data_csv_latest.zip"
)
DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "synthea.db"

# table -> (csv file, {csv column: db column})
TABLES: dict[str, tuple[str, dict[str, str]]] = {
    "patients": (
        "patients.csv",
        {
            "Id": "id", "BIRTHDATE": "birthdate", "DEATHDATE": "deathdate",
            "PREFIX": "prefix", "FIRST": "first", "LAST": "last", "MARITAL": "marital",
            "RACE": "race", "ETHNICITY": "ethnicity", "GENDER": "gender",
            "CITY": "city", "STATE": "state", "COUNTY": "county", "FIPS": "fips",
            "ZIP": "zip", "HEALTHCARE_EXPENSES": "healthcare_expenses",
            "HEALTHCARE_COVERAGE": "healthcare_coverage", "INCOME": "income",
        },
    ),
    "conditions": (
        "conditions.csv",
        {"START": "start", "STOP": "stop", "PATIENT": "patient_id", "ENCOUNTER": "encounter_id",
         "CODE": "code", "DESCRIPTION": "description"},
    ),
    "medications": (
        "medications.csv",
        {"START": "start", "STOP": "stop", "PATIENT": "patient_id", "PAYER": "payer_id",
         "ENCOUNTER": "encounter_id", "CODE": "code", "DESCRIPTION": "description",
         "BASE_COST": "base_cost", "PAYER_COVERAGE": "payer_coverage", "DISPENSES": "dispenses",
         "TOTALCOST": "total_cost", "REASONDESCRIPTION": "reason"},
    ),
    "encounters": (
        "encounters.csv",
        {"Id": "id", "START": "start", "STOP": "stop", "PATIENT": "patient_id",
         "ORGANIZATION": "organization_id", "PROVIDER": "provider_id", "PAYER": "payer_id",
         "ENCOUNTERCLASS": "encounter_class", "CODE": "code", "DESCRIPTION": "description",
         "BASE_ENCOUNTER_COST": "base_cost", "TOTAL_CLAIM_COST": "total_claim_cost",
         "PAYER_COVERAGE": "payer_coverage", "REASONDESCRIPTION": "reason"},
    ),
    "observations": (
        "observations.csv",
        {"DATE": "date", "PATIENT": "patient_id", "ENCOUNTER": "encounter_id",
         "CATEGORY": "category", "CODE": "code", "DESCRIPTION": "description",
         "VALUE": "value", "UNITS": "units", "TYPE": "type"},
    ),
    "procedures": (
        "procedures.csv",
        {"START": "start", "PATIENT": "patient_id", "ENCOUNTER": "encounter_id",
         "CODE": "code", "DESCRIPTION": "description", "BASE_COST": "base_cost",
         "REASONDESCRIPTION": "reason"},
    ),
    "claims": (
        "claims.csv",
        {"Id": "id", "PATIENTID": "patient_id", "PROVIDERID": "provider_id",
         "APPOINTMENTID": "encounter_id", "SERVICEDATE": "service_date",
         "DIAGNOSIS1": "diagnosis1", "DIAGNOSIS2": "diagnosis2", "DIAGNOSIS3": "diagnosis3",
         "DIAGNOSIS4": "diagnosis4", "STATUS1": "status_primary", "STATUSP": "status_patient",
         "OUTSTANDING1": "outstanding_primary", "OUTSTANDINGP": "outstanding_patient"},
    ),
    "payers": ("payers.csv", {"Id": "id", "NAME": "name", "OWNERSHIP": "ownership"}),
    "providers": (
        "providers.csv",
        {"Id": "id", "ORGANIZATION": "organization_id", "NAME": "name",
         "SPECIALITY": "speciality", "CITY": "city", "STATE": "state"},
    ),
    "organizations": ("organizations.csv", {"Id": "id", "NAME": "name", "CITY": "city", "STATE": "state"}),
}

INDEXES = [
    "CREATE INDEX ix_conditions_patient ON conditions(patient_id)",
    "CREATE INDEX ix_medications_patient ON medications(patient_id)",
    "CREATE INDEX ix_encounters_patient ON encounters(patient_id)",
    "CREATE INDEX ix_observations_patient ON observations(patient_id, code)",
    "CREATE INDEX ix_procedures_patient ON procedures(patient_id)",
    "CREATE INDEX ix_claims_patient ON claims(patient_id)",
    "CREATE INDEX ix_claims_encounter ON claims(encounter_id)",
    "CREATE INDEX ix_patients_fips ON patients(fips)",
]


# Demo care-team panel (relationship-based access): clinicians may only open records of patients on
# their panel. The UI's scenario patients are on it; the rest of the panel is a fixed, deterministic
# pick of living patients, so most of the dataset is *off* the panel and access checks are visible.
DEMO_PANEL = "demo-clinic"
PANEL_NAMED = [("Ashton", "Crist"), ("Lani", "Schaefer"), ("Neil", "Keeling")]
PANEL_EXTRA = 12


def build_care_team(con: sqlite3.Connection) -> None:
    con.execute("DROP TABLE IF EXISTS care_team")
    con.execute("CREATE TABLE care_team (panel TEXT NOT NULL, patient_id TEXT NOT NULL, "
                "PRIMARY KEY (panel, patient_id))")
    ids: list[str] = []
    for first, last in PANEL_NAMED:
        ids += [r[0] for r in con.execute(
            "SELECT id FROM patients WHERE first LIKE ? AND last LIKE ?", (f"{first}%", f"{last}%"))]
    ids += [r[0] for r in con.execute(
        "SELECT id FROM patients WHERE deathdate IS NULL ORDER BY id LIMIT ?", (PANEL_EXTRA + len(ids),))
        if r[0] not in ids][:PANEL_EXTRA]
    con.executemany("INSERT OR IGNORE INTO care_team VALUES (?, ?)", [(DEMO_PANEL, i) for i in ids])
    print(f"  care_team      {len(ids):>8,} patients on panel '{DEMO_PANEL}'")


def load(zip_path: Path, db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    con = sqlite3.connect(tmp)
    with zipfile.ZipFile(zip_path) as zf:
        names = {Path(n).name: n for n in zf.namelist()}
        for table, (filename, columns) in TABLES.items():
            if filename not in names:
                sys.exit(f"{filename} not found in {zip_path}")
            cols = list(columns.values())
            con.execute(f"CREATE TABLE {table} ({', '.join(cols)})")
            with zf.open(names[filename]) as fh:
                reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8"))
                rows = (
                    tuple((row.get(src) or None) for src in columns) for row in reader
                )
                con.executemany(
                    f"INSERT INTO {table} VALUES ({', '.join('?' * len(cols))})", rows
                )
            count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            print(f"  {table:<14} {count:>8,} rows")
    # FIPS is sometimes missing a leading zero or absent; normalise to 5 digits.
    con.execute(
        "UPDATE patients SET fips = substr('00000' || fips, -5, 5) WHERE fips IS NOT NULL"
    )
    # Fill missing FIPS from other patients in the same county.
    con.execute(
        "UPDATE patients SET fips = (SELECT p2.fips FROM patients p2 WHERE p2.county = patients.county "
        "AND p2.state = patients.state AND p2.fips IS NOT NULL LIMIT 1) WHERE fips IS NULL"
    )
    for stmt in INDEXES:
        con.execute(stmt)
    build_care_team(con)
    con.commit()
    con.execute("VACUUM")
    con.close()
    tmp.replace(db_path)
    print(f"Wrote {db_path} ({db_path.stat().st_size / 1e6:.1f} MB)")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--zip", type=Path, help="local Synthea CSV zip (default: download)")
    p.add_argument("--db", type=Path, default=DEFAULT_DB)
    p.add_argument("--url", default=SYNTHEA_CSV_URL)
    p.add_argument("--care-team-only", action="store_true",
                   help="only (re)build the care_team table in an existing database")
    args = p.parse_args()

    if args.care_team_only:
        con = sqlite3.connect(args.db)
        build_care_team(con)
        con.commit()
        con.close()
        return
    if args.zip:
        load(args.zip, args.db)
        return
    with tempfile.TemporaryDirectory() as td:
        zip_path = Path(td) / "synthea_csv.zip"
        print(f"Downloading {args.url} ...")
        urllib.request.urlretrieve(args.url, zip_path)
        load(zip_path, args.db)


if __name__ == "__main__":
    main()
