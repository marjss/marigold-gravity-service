from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from app.db import db_session
from app.models import (
    ClaimsIngestPayload,
    IngestResponse,
    MembersIngestPayload,
    RawClaimRecord,
    RawMemberRecord,
)
from app.normalize import (
    GAP_CLOSING_CODES,
    build_identity_key,
    compute_priority_score,
    normalize_care_manager,
    parse_utc_iso,
    payload_sha256,
    utc_now_iso,
)


def _recompute_golden_record(
    conn: sqlite3.Connection,
    tenant_id: str,
    golden_id: str,
) -> None:
    """Deterministically rebuild a golden record from all linked sources and claims."""
    rows = conn.execute(
        """
        SELECT source_member_id, event_time_utc, raw_json
        FROM member_sources
        WHERE tenant_id = ? AND golden_id = ?
        """,
        (tenant_id, golden_id),
    ).fetchall()

    if not rows:
        return

    parsed_sources: list[tuple[str, str, RawMemberRecord]] = []
    for row in rows:
        rec = RawMemberRecord.model_validate_json(row["raw_json"])
        ev_time = row["event_time_utc"] or ""
        parsed_sources.append((ev_time, row["source_member_id"], rec))

    # Newest by event_time_utc wins; deterministic tie-break on source_member_id.
    parsed_sources.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, winning_member_id, winner = parsed_sources[0]
    winning_event_time = parsed_sources[0][0] or None

    # Monotone compliance rules across all linked sources.
    any_dnc = any(src.contact_prefs.do_not_contact for _, _, src in parsed_sources)
    deceased_dates = sorted(
        src.deceased_date for _, _, src in parsed_sources if src.deceased_date
    )
    deceased_date = deceased_dates[0] if deceased_dates else None
    contactable = (not any_dnc) and (deceased_date is None)

    pref_phone = bool(winner.contact_prefs.phone) if contactable else False
    pref_sms = bool(winner.contact_prefs.sms) if contactable else False

    # Union of open gaps across linked sources, minus any gap-closing claims.
    union_gaps: set[str] = set()
    source_ids: list[str] = []
    for _, mid, src in parsed_sources:
        source_ids.append(mid)
        union_gaps.update(src.open_gaps)
    source_ids.sort()

    placeholders = ",".join("?" for _ in source_ids)
    claim_rows = conn.execute(
        f"""
        SELECT code, service_date
        FROM claims
        WHERE tenant_id = ? AND source_member_id IN ({placeholders})
        """,
        (tenant_id, *source_ids),
    ).fetchall()

    for crow in claim_rows:
        code = crow["code"].strip().upper()
        if code in GAP_CLOSING_CODES:
            union_gaps.discard(code)

    open_gaps = sorted(union_gaps)
    identity_key = build_identity_key(winner.last_name, winner.birth_year, winner.first_name)
    cm_norm = normalize_care_manager(winner.care_manager)
    priority_score = compute_priority_score(
        risk_tier=winner.risk_tier,
        open_gaps=open_gaps,
        last_contact_at_utc=winning_event_time,
        last_contact_outcome=winner.last_contact_outcome,
        contactable=contactable,
    )
    now_utc = utc_now_iso()

    existing = conn.execute(
        "SELECT 1 FROM golden_members WHERE golden_id = ?",
        (golden_id,),
    ).fetchone()

    if existing:
        conn.execute(
            """
            UPDATE golden_members
            SET identity_key = ?,
                first_name = ?,
                last_name = ?,
                sex = ?,
                birth_year = ?,
                preferred_language = ?,
                phone = ?,
                care_manager = ?,
                care_manager_norm = ?,
                risk_tier = ?,
                open_gaps_json = ?,
                last_contact_at_utc = ?,
                last_contact_outcome = ?,
                pref_phone = ?,
                pref_sms = ?,
                do_not_contact = ?,
                deceased_date = ?,
                contactable = ?,
                winning_source_member_id = ?,
                source_member_ids_json = ?,
                priority_score = ?,
                updated_at_utc = ?
            WHERE golden_id = ? AND tenant_id = ?
            """,
            (
                identity_key,
                winner.first_name,
                winner.last_name,
                winner.sex,
                winner.birth_year,
                winner.preferred_language,
                winner.phone,
                winner.care_manager,
                cm_norm,
                winner.risk_tier,
                json.dumps(open_gaps),
                winning_event_time,
                winner.last_contact_outcome,
                int(pref_phone),
                int(pref_sms),
                int(any_dnc),
                deceased_date,
                int(contactable),
                winning_member_id,
                json.dumps(source_ids),
                priority_score,
                now_utc,
                golden_id,
                tenant_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO golden_members (
                golden_id, tenant_id, identity_key, first_name, last_name, sex, birth_year,
                preferred_language, phone, care_manager, care_manager_norm, risk_tier, open_gaps_json,
                last_contact_at_utc, last_contact_outcome, pref_phone, pref_sms,
                do_not_contact, deceased_date, contactable, winning_source_member_id,
                source_member_ids_json, priority_score, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                golden_id,
                tenant_id,
                identity_key,
                winner.first_name,
                winner.last_name,
                winner.sex,
                winner.birth_year,
                winner.preferred_language,
                winner.phone,
                winner.care_manager,
                cm_norm,
                winner.risk_tier,
                json.dumps(open_gaps),
                winning_event_time,
                winner.last_contact_outcome,
                int(pref_phone),
                int(pref_sms),
                int(any_dnc),
                deceased_date,
                int(contactable),
                winning_member_id,
                json.dumps(source_ids),
                priority_score,
                now_utc,
            ),
        )


def ingest_members(
    payload: dict[str, Any],
    tenant_id: str,
    idempotency_key: str | None = None,
    db_path: str | None = None,
) -> IngestResponse:
    parsed_payload = MembersIngestPayload.model_validate(payload)
    p_hash = payload_sha256(payload)
    idem_key = idempotency_key or p_hash

    with db_session(db_path) as conn:
        prior = conn.execute(
            """
            SELECT run_id, total_rows, inserted_count, merged_count, skipped_count, rejected_count
            FROM ingest_runs
            WHERE tenant_id = ? AND source_type = 'members' AND idempotency_key = ?
            """,
            (tenant_id, idem_key),
        ).fetchone()

        if prior:
            return IngestResponse(
                run_id=prior["run_id"],
                tenant_id=tenant_id,
                source_type="members",
                replayed=True,
                total_rows=prior["total_rows"],
                inserted=prior["inserted_count"],
                merged=prior["merged_count"],
                skipped=prior["skipped_count"],
                rejected=prior["rejected_count"],
            )

        run_id = f"run_{uuid.uuid4().hex[:12]}"
        now_utc = utc_now_iso()
        inserted = 0
        merged = 0
        skipped = 0
        rejected = 0

        for idx, raw_row in enumerate(parsed_payload.data):
            try:
                rec = RawMemberRecord.model_validate(raw_row)
                event_time_utc = parse_utc_iso(rec.last_contact_at)
            except (ValidationError, ValueError) as exc:
                rejected += 1
                conn.execute(
                    """
                    INSERT INTO rejected_rows (run_id, tenant_id, source_type, row_index, error_reason, created_at_utc)
                    VALUES (?, ?, 'members', ?, ?, ?)
                    """,
                    (run_id, tenant_id, idx, type(exc).__name__, now_utc),
                )
                continue

            row_hash = payload_sha256(raw_row)
            identity_key = build_identity_key(rec.last_name, rec.birth_year, rec.first_name)

            existing_src = conn.execute(
                """
                SELECT golden_id, payload_hash
                FROM member_sources
                WHERE tenant_id = ? AND source_member_id = ?
                """,
                (tenant_id, rec.member_id),
            ).fetchone()

            if existing_src and existing_src["payload_hash"] == row_hash:
                skipped += 1
                continue

            if existing_src:
                golden_id = existing_src["golden_id"]
                action = "updated"
                reason = "source_member_id_update"
                merged += 1
            else:
                existing_golden = conn.execute(
                    """
                    SELECT golden_id
                    FROM golden_members
                    WHERE tenant_id = ? AND identity_key = ?
                    """,
                    (tenant_id, identity_key),
                ).fetchone()
                if existing_golden:
                    golden_id = existing_golden["golden_id"]
                    action = "merged"
                    reason = "conservative_identity_match"
                    merged += 1
                else:
                    golden_id = f"gld_{uuid.uuid4().hex[:16]}"
                    action = "created"
                    reason = "new_golden_record"
                    inserted += 1

            raw_json_str = rec.model_dump_json()

            # Insert golden placeholder first if new so foreign key on member_sources holds.
            if action == "created":
                conn.execute(
                    """
                    INSERT INTO golden_members (
                        golden_id, tenant_id, identity_key, first_name, last_name, sex, birth_year,
                        preferred_language, phone, care_manager, care_manager_norm, risk_tier, open_gaps_json,
                        last_contact_at_utc, last_contact_outcome, pref_phone, pref_sms,
                        do_not_contact, deceased_date, contactable, winning_source_member_id,
                        source_member_ids_json, priority_score, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?, ?, 1, 0, 0, NULL, 1, ?, '[]', 0.0, ?)
                    """,
                    (
                        golden_id,
                        tenant_id,
                        identity_key,
                        rec.first_name,
                        rec.last_name,
                        rec.sex,
                        rec.birth_year,
                        rec.preferred_language,
                        rec.phone,
                        rec.care_manager,
                        normalize_care_manager(rec.care_manager),
                        rec.risk_tier,
                        event_time_utc,
                        rec.last_contact_outcome,
                        rec.member_id,
                        now_utc,
                    ),
                )

            conn.execute(
                """
                INSERT INTO member_sources (
                    tenant_id, source_member_id, golden_id, identity_key,
                    event_time_utc, payload_hash, raw_json, ingested_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tenant_id, source_member_id) DO UPDATE SET
                    golden_id = excluded.golden_id,
                    identity_key = excluded.identity_key,
                    event_time_utc = excluded.event_time_utc,
                    payload_hash = excluded.payload_hash,
                    raw_json = excluded.raw_json,
                    ingested_at_utc = excluded.ingested_at_utc
                """,
                (
                    tenant_id,
                    rec.member_id,
                    golden_id,
                    identity_key,
                    event_time_utc,
                    row_hash,
                    raw_json_str,
                    now_utc,
                ),
            )

            _recompute_golden_record(conn, tenant_id, golden_id)

            conn.execute(
                """
                INSERT INTO merge_audit (
                    tenant_id, golden_id, source_member_id, action, reason, event_time_utc, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (tenant_id, golden_id, rec.member_id, action, reason, event_time_utc, now_utc),
            )

        conn.execute(
            """
            INSERT INTO ingest_runs (
                run_id, tenant_id, source_type, idempotency_key, payload_hash, snapshot_date,
                total_rows, inserted_count, merged_count, skipped_count, rejected_count,
                status, created_at_utc
            ) VALUES (?, ?, 'members', ?, ?, ?, ?, ?, ?, ?, ?, 'completed', ?)
            """,
            (
                run_id,
                tenant_id,
                idem_key,
                p_hash,
                parsed_payload.snapshot_date,
                len(parsed_payload.data),
                inserted,
                merged,
                skipped,
                rejected,
                now_utc,
            ),
        )

        return IngestResponse(
            run_id=run_id,
            tenant_id=tenant_id,
            source_type="members",
            replayed=False,
            total_rows=len(parsed_payload.data),
            inserted=inserted,
            merged=merged,
            skipped=skipped,
            rejected=rejected,
        )


def ingest_claims(
    payload: dict[str, Any],
    tenant_id: str,
    idempotency_key: str | None = None,
    db_path: str | None = None,
) -> IngestResponse:
    parsed_payload = ClaimsIngestPayload.model_validate(payload)
    p_hash = payload_sha256(payload)
    idem_key = idempotency_key or p_hash

    with db_session(db_path) as conn:
        prior = conn.execute(
            """
            SELECT run_id, total_rows, inserted_count, merged_count, skipped_count, rejected_count
            FROM ingest_runs
            WHERE tenant_id = ? AND source_type = 'claims' AND idempotency_key = ?
            """,
            (tenant_id, idem_key),
        ).fetchone()

        if prior:
            return IngestResponse(
                run_id=prior["run_id"],
                tenant_id=tenant_id,
                source_type="claims",
                replayed=True,
                total_rows=prior["total_rows"],
                inserted=prior["inserted_count"],
                merged=prior["merged_count"],
                skipped=prior["skipped_count"],
                rejected=prior["rejected_count"],
            )

        run_id = f"run_{uuid.uuid4().hex[:12]}"
        now_utc = utc_now_iso()
        inserted = 0
        merged = 0
        skipped = 0
        rejected = 0
        affected_golden: set[str] = set()

        for idx, raw_row in enumerate(parsed_payload.data):
            try:
                rec = RawClaimRecord.model_validate(raw_row)
            except ValidationError as exc:
                rejected += 1
                conn.execute(
                    """
                    INSERT INTO rejected_rows (run_id, tenant_id, source_type, row_index, error_reason, created_at_utc)
                    VALUES (?, ?, 'claims', ?, ?, ?)
                    """,
                    (run_id, tenant_id, idx, type(exc).__name__, now_utc),
                )
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO claims (
                    tenant_id, source_member_id, code, service_date, received_date, note, ingested_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id,
                    rec.member_id,
                    rec.code.strip().upper(),
                    rec.service_date,
                    rec.received_date,
                    rec.note,
                    now_utc,
                ),
            )
            if cur.rowcount == 0:
                skipped += 1
                continue

            inserted += 1
            if rec.code.strip().upper() in GAP_CLOSING_CODES:
                src_row = conn.execute(
                    "SELECT golden_id FROM member_sources WHERE tenant_id = ? AND source_member_id = ?",
                    (tenant_id, rec.member_id),
                ).fetchone()
                if src_row:
                    affected_golden.add(src_row["golden_id"])

        for gid in affected_golden:
            _recompute_golden_record(conn, tenant_id, gid)
            merged += 1

        conn.execute(
            """
            INSERT INTO ingest_runs (
                run_id, tenant_id, source_type, idempotency_key, payload_hash, snapshot_date,
                total_rows, inserted_count, merged_count, skipped_count, rejected_count,
                status, created_at_utc
            ) VALUES (?, ?, 'claims', ?, ?, NULL, ?, ?, ?, ?, ?, 'completed', ?)
            """,
            (
                run_id,
                tenant_id,
                idem_key,
                p_hash,
                len(parsed_payload.data),
                inserted,
                merged,
                skipped,
                rejected,
                now_utc,
            ),
        )

        return IngestResponse(
            run_id=run_id,
            tenant_id=tenant_id,
            source_type="claims",
            replayed=False,
            total_rows=len(parsed_payload.data),
            inserted=inserted,
            merged=merged,
            skipped=skipped,
            rejected=rejected,
        )


def seed_from_data_dir(data_dir: str | Path, tenant_id: str = "marigold-valley", db_path: str | None = None) -> None:
    """Auto-seed bundled synthetic exports on startup if database has no ingest runs."""
    with db_session(db_path) as conn:
        count = conn.execute("SELECT COUNT(*) FROM ingest_runs").fetchone()[0]
    if count > 0:
        return

    base = Path(data_dir)
    if not base.exists():
        return

    for path in sorted(base.glob("members_page_*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        ingest_members(payload, tenant_id=tenant_id, idempotency_key=f"seed:{path.name}", db_path=db_path)

    claims_path = base / "recent_claims.json"
    if claims_path.exists():
        payload = json.loads(claims_path.read_text(encoding="utf-8"))
        ingest_claims(payload, tenant_id=tenant_id, idempotency_key="seed:recent_claims.json", db_path=db_path)
