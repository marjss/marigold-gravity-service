from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.normalize import parse_utc_iso

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture()
def client(tmp_path: Path) -> TestClient:
    db_file = str(tmp_path / "test_gravity.db")
    app = create_app(db_path=db_file, auto_seed=False)
    with TestClient(app) as tc:
        yield tc


def _ingest_all_synthetic(client: TestClient, tenant: str = "marigold-valley") -> None:
    for name in ("members_page_1.json", "members_page_2.json", "members_page_3.json"):
        payload = json.loads((DATA_DIR / name).read_text(encoding="utf-8"))
        resp = client.post(
            "/v1/ingest/members",
            json=payload,
            headers={"X-Tenant-Id": tenant, "Idempotency-Key": name},
        )
        assert resp.status_code == 200, resp.text

    claims = json.loads((DATA_DIR / "recent_claims.json").read_text(encoding="utf-8"))
    resp = client.post(
        "/v1/ingest/claims",
        json=claims,
        headers={"X-Tenant-Id": tenant, "Idempotency-Key": "recent_claims.json"},
    )
    assert resp.status_code == 200, resp.text


def test_health_and_ready(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_timezone_normalization() -> None:
    assert parse_utc_iso("2026-09-22T15:54:00-05:00") == "2026-09-22T20:54:00Z"
    assert parse_utc_iso("2026-11-27T17:10:00-06:00") == "2026-11-27T23:10:00Z"
    assert parse_utc_iso("2026-08-31T19:34:00Z") == "2026-08-31T19:34:00Z"
    assert parse_utc_iso(None) is None


def test_synthetic_ingest_merges_nicknames_and_keeps_112_golden(client: TestClient) -> None:
    _ingest_all_synthetic(client)
    status = client.get("/admin/status").json()
    assert status["counts"]["source_records"] == 115
    assert status["counts"]["golden_members"] == 112
    assert status["counts"]["merged_duplicates"] == 3
    assert status["counts"]["claims"] == 4

    # Bob + Robert Villarreal share a golden record and union their open_gaps
    bob = client.post("/v1/golden-members/lookup", json={"member_id": "SYN-M-871532"}).json()
    rob = client.post("/v1/golden-members/lookup", json={"member_id": "SYN-M-955990"}).json()
    assert bob["golden_id"] == rob["golden_id"]
    assert set(bob["source_member_ids"]) == {"SYN-M-871532", "SYN-M-955990"}
    assert bob["open_gaps"] == ["BCS-E", "COL-E"]


def test_idempotent_replay_changes_nothing(client: TestClient) -> None:
    _ingest_all_synthetic(client)
    p1 = json.loads((DATA_DIR / "members_page_1.json").read_text(encoding="utf-8"))

    # Exact replay with same Idempotency-Key
    r1 = client.post(
        "/v1/ingest/members",
        json=p1,
        headers={"Idempotency-Key": "members_page_1.json"},
    ).json()
    assert r1["replayed"] is True

    # Replay with a brand-new Idempotency-Key still skips all 50 unchanged rows
    r2 = client.post(
        "/v1/ingest/members",
        json=p1,
        headers={"Idempotency-Key": "members_page_1_replay_2"},
    ).json()
    assert r2["replayed"] is False
    assert r2["inserted"] == 0
    assert r2["merged"] == 0
    assert r2["skipped"] == 50

    status = client.get("/admin/status").json()
    assert status["counts"]["golden_members"] == 112
    assert status["counts"]["source_records"] == 115


def test_event_time_ordering_and_monotone_opt_out(client: TestClient) -> None:
    newer_record = {
        "data": [
            {
                "member_id": "SYN-M-100001",
                "first_name": "Elizabeth",
                "last_name": "Tester",
                "sex": "F",
                "birth_year": 1955,
                "preferred_language": "en",
                "phone": "(414) 555-0199",
                "care_manager": "Alvarez R.",
                "risk_tier": 3,
                "open_gaps": ["BCS-E"],
                "last_contact_at": "2026-12-10T18:00:00Z",
                "last_contact_outcome": "reached",
                "contact_prefs": {"phone": True, "sms": False, "do_not_contact": False},
                "deceased_date": None,
            }
        ]
    }
    older_opt_out = {
        "data": [
            {
                "member_id": "SYN-M-100002",
                "first_name": "Liz",
                "last_name": "Tester",
                "sex": "F",
                "birth_year": 1955,
                "preferred_language": "es",
                "phone": "(414) 555-0100",
                "care_manager": "Huang J.",
                "risk_tier": 2,
                "open_gaps": ["COL-E"],
                "last_contact_at": "2026-12-01T12:00:00-06:00",
                "last_contact_outcome": "voicemail",
                "contact_prefs": {"phone": False, "sms": False, "do_not_contact": True},
                "deceased_date": None,
            }
        ]
    }

    client.post("/v1/ingest/members", json=newer_record)
    client.post("/v1/ingest/members", json=older_opt_out)

    golden = client.post("/v1/golden-members/lookup", json={"member_id": "SYN-M-100001"}).json()
    # Newer event wins for care_manager and phone, even though older arrived second
    assert golden["care_manager"] == "Alvarez R."
    assert golden["phone"] == "(414) 555-0199"
    # Union of open_gaps
    assert golden["open_gaps"] == ["BCS-E", "COL-E"]
    # Any-source do_not_contact wins monotonically
    assert golden["contact_prefs"]["do_not_contact"] is True
    assert golden["contactable"] is False

    # Excluded from worklist
    wl = client.get("/v1/worklist", params={"care_manager": "Alvarez R."}).json()
    assert all(item["golden_id"] != golden["golden_id"] for item in wl["items"])


def test_claims_close_matching_gap_and_ignore_informational(client: TestClient) -> None:
    _ingest_all_synthetic(client)
    # SYN-M-265340 has COL-E
    before = client.post("/v1/golden-members/lookup", json={"member_id": "SYN-M-265340"}).json()
    assert before["open_gaps"] == ["COL-E"]

    claim_payload = {
        "data": [
            {
                "member_id": "SYN-M-265340",
                "code": "COL-E",
                "service_date": "2026-12-12",
                "received_date": "2026-12-14",
                "note": "screening completed",
            }
        ]
    }
    resp = client.post("/v1/ingest/claims", json=claim_payload)
    assert resp.status_code == 200
    assert resp.json()["inserted"] == 1
    assert resp.json()["merged"] == 1

    after = client.post("/v1/golden-members/lookup", json={"member_id": "SYN-M-265340"}).json()
    assert after["open_gaps"] == []


def test_worklist_priority_and_tenant_isolation(client: TestClient) -> None:
    _ingest_all_synthetic(client, tenant="marigold-valley")

    wl = client.get(
        "/v1/worklist",
        params={"care_manager": "Alvarez R.", "gap": "COL-E"},
        headers={"X-Tenant-Id": "marigold-valley"},
    ).json()
    assert wl["total"] > 0
    scores = [item["priority_score"] for item in wl["items"]]
    assert scores == sorted(scores, reverse=True)
    for item in wl["items"]:
        assert item["contactable"] is True
        assert item["care_manager"] == "Alvarez R."
        assert "COL-E" in item["open_gaps"]

    # Other tenant sees 0 records
    other_wl = client.get("/v1/worklist", headers={"X-Tenant-Id": "other-plan"}).json()
    assert other_wl["total"] == 0


def test_rejected_rows_dead_letter_and_metrics(client: TestClient) -> None:
    bad_payload = {
        "data": [
            {"member_id": "SYN-M-BAD", "first_name": "NoLastName"}  # missing required fields
        ]
    }
    resp = client.post("/v1/ingest/members", json=bad_payload).json()
    assert resp["rejected"] == 1
    assert resp["inserted"] == 0

    status = client.get("/admin/status").json()
    assert status["counts"]["rejected_rows"] == 1

    metrics_text = client.get("/metrics").text
    assert "gravity_rejected_rows_total" in metrics_text


def test_invalid_top_level_ingest_payload_returns_422(client: TestClient) -> None:
    assert client.post("/v1/ingest/members", json={"additionalProp1": {}}).status_code == 422
    assert client.post("/v1/ingest/claims", json={"additionalProp1": {}}).status_code == 422


def test_flexible_care_manager_search(client: TestClient) -> None:
    _ingest_all_synthetic(client)
    # Partial lowercase last name, no initial/period
    r1 = client.get("/v1/golden-members", params={"care_manager": "alvarez"}).json()
    assert r1["total"] > 0
    assert all(item["care_manager"] == "Alvarez R." for item in r1["items"])

    # Accent-insensitive partial search (Engström K. -> engstrom)
    r2 = client.get("/v1/worklist", params={"care_manager": "engstrom"}).json()
    assert r2["total"] > 0
    assert all(item["care_manager"] == "Engström K." for item in r2["items"])

    # Punctuation-insensitive search ("Jackson D" without period)
    r3 = client.get("/v1/golden-members", params={"care_manager": "Jackson D"}).json()
    assert r3["total"] > 0
    assert all(item["care_manager"] == "Jackson D." for item in r3["items"])


def test_todays_20_deadline_weight_and_rollback_flag(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _ingest_all_synthetic(client)

    base_wl = client.get("/v1/worklist", params={"care_manager": "Alvarez"}).json()
    today_wl = client.get("/v1/worklist/today", params={"care_manager": "Alvarez", "as_of_date": "2026-12-17"}).json()

    assert len(today_wl["items"]) <= 20
    assert today_wl["page_size"] == 20
    # Snapshot 2026-12-17 -> 14 days to 2026-12-31 (<30 days), so +150.0 bonus applied
    assert today_wl["items"][0]["golden_id"] == base_wl["items"][0]["golden_id"]
    assert today_wl["items"][0]["priority_score"] == round(base_wl["items"][0]["priority_score"] + 150.0, 2)

    # Stored score on /v1/worklist is unchanged
    base_after = client.get("/v1/worklist", params={"care_manager": "Alvarez"}).json()
    assert base_after["items"][0]["priority_score"] == base_wl["items"][0]["priority_score"]

    # Outside 30-day window -> no bonus
    early_wl = client.get("/v1/worklist/today", params={"care_manager": "Alvarez", "as_of_date": "2026-10-01"}).json()
    assert early_wl["items"][0]["priority_score"] == base_wl["items"][0]["priority_score"]

    # Config flag rollback
    monkeypatch.setenv("DEADLINE_WEIGHT_ENABLED", "false")
    rolled_back = client.get("/v1/worklist/today", params={"care_manager": "Alvarez", "as_of_date": "2026-12-17"}).json()
    assert rolled_back["items"][0]["priority_score"] == base_wl["items"][0]["priority_score"]

    # Year-only measure_year_end ("2025" -> 2025-12-31, past deadline -> no bonus) and invalid date -> 422
    year_only = client.get("/v1/worklist/today", params={"care_manager": "Alvarez", "measure_year_end": "2025"})
    assert year_only.status_code == 200
    assert year_only.json()["items"][0]["priority_score"] == base_wl["items"][0]["priority_score"]
    assert client.get("/v1/worklist/today", params={"measure_year_end": "invalid-date"}).status_code == 422
    assert client.get("/v1/worklist/today", params={"as_of_date": "1213"}).status_code == 422
