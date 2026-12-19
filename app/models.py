from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, Field


class ContactPrefs(BaseModel):
    phone: bool = True
    sms: bool = False
    do_not_contact: bool = False


class RawMemberRecord(BaseModel):
    member_id: str = Field(..., min_length=1)
    first_name: str = Field(..., min_length=1)
    last_name: str = Field(..., min_length=1)
    sex: str = Field(..., min_length=1)
    birth_year: int = Field(..., ge=1900, le=2026)
    preferred_language: str = "en"
    phone: str | None = None
    care_manager: str = Field(..., min_length=1)
    risk_tier: int = Field(..., ge=1, le=4)
    open_gaps: list[str] = Field(default_factory=list)
    last_contact_at: str | None = None
    last_contact_outcome: str | None = None
    contact_prefs: ContactPrefs = Field(default_factory=ContactPrefs)
    deceased_date: str | None = None


class MembersIngestPayload(BaseModel):
    snapshot_date: str | None = None
    page: int | None = None
    data: list[dict]


class RawClaimRecord(BaseModel):
    member_id: str = Field(..., min_length=1)
    code: str = Field(..., min_length=1)
    service_date: str = Field(..., min_length=1)
    received_date: str = Field(..., min_length=1)
    note: str | None = None


class ClaimsIngestPayload(BaseModel):
    data: list[dict]


class LookupRequest(BaseModel):
    member_id: str = Field(..., min_length=1)


class GoldenMemberOut(BaseModel):
    golden_id: str
    tenant_id: str
    first_name: str
    last_name: str
    sex: str
    birth_year: int
    preferred_language: str
    phone: str | None
    care_manager: str
    risk_tier: int
    open_gaps: list[str]
    last_contact_at_utc: str | None
    last_contact_outcome: str | None
    contact_prefs: ContactPrefs
    deceased_date: str | None
    contactable: bool
    source_member_ids: list[str]
    priority_score: float = 0.0
    updated_at_utc: str


class WorklistResponse(BaseModel):
    tenant_id: str
    total: int
    page: int
    page_size: int
    items: list[GoldenMemberOut]


class IngestResponse(BaseModel):
    run_id: str
    tenant_id: str
    source_type: Literal["members", "claims"]
    replayed: bool
    total_rows: int
    inserted: int
    merged: int
    skipped: int
    rejected: int
