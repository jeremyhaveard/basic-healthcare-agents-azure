"""Strict schemas for structured data passed between agents (A2A data parts).

One agent's output becomes another agent's prompt, so it's a prompt-injection path. Only fixed,
typed, length-limited fields are passed on; anything else is dropped. Free text is limited to short
clinical terms with control characters and markup stripped.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_SAFE_TEXT = re.compile(r"[^A-Za-z0-9 ,.'()/+\-:%&]")


def _clean(value: str, limit: int) -> str:
    return _SAFE_TEXT.sub("", value)[:limit].strip()


class PatientContext(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Literal["patient_context"] = "patient_context"
    patient_id: str = Field(pattern=r"^[0-9a-f-]{36}$")
    name: str = Field(max_length=80)
    age: int | None = Field(default=None, ge=0, le=130)
    gender: Literal["M", "F", "U", ""] | None = None
    county: str | None = Field(default=None, max_length=60)
    state: str | None = Field(default=None, max_length=40)
    fips: str | None = Field(default=None, pattern=r"^\d{5}$")
    active_conditions: list[str] = Field(default_factory=list, max_length=40)
    active_medications: list[str] = Field(default_factory=list, max_length=40)

    @field_validator("name", "county", "state")
    @classmethod
    def _text(cls, v: str | None) -> str | None:
        return _clean(v, 80) if v else v

    @field_validator("active_conditions", "active_medications")
    @classmethod
    def _terms(cls, v: list[str]) -> list[str]:
        return [t for t in (_clean(str(x), 120) for x in v) if t]

    @field_validator("age", mode="before")
    @classmethod
    def _age(cls, v: Any) -> Any:
        return int(v) if isinstance(v, float) else v  # A2A data parts carry numbers as floats


def validate_agent_data(data: dict[str, Any] | None) -> tuple[dict[str, Any] | None, str | None]:
    """Returns (safe data, problem). Unknown types are dropped rather than passed on."""
    if not data:
        return None, None
    if data.get("type") == "patient_context":
        try:
            return PatientContext.model_validate(data).model_dump(), None
        except ValidationError as exc:
            return None, f"patient_context rejected: {exc.error_count()} invalid field(s)"
    return None, f"unknown data part type '{data.get('type')}' dropped"
