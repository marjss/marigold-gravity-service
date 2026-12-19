from __future__ import annotations

import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from app.db import db_session, init_db
from app.ingest import ingest_claims, ingest_members, seed_from_data_dir
from app.normalize import compute_deadline_bonus, normalize_care_manager
from app.models import (
    ClaimsIngestPayload,
    ContactPrefs,
    GoldenMemberOut,
    IngestResponse,
    LookupRequest,
    MembersIngestPayload,
    WorklistResponse,
)

DEFAULT_TENANT = "marigold-valley"
DATA_DIR = Path(os.environ.get("DATA_DIR", "data"))

logger = logging.getLogger("marigold_gravity")
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
logger.setLevel(logging.INFO)
logger.propagate = False


def log_event(event: str, **fields: Any) -> None:
    """Emit structured JSON log line without any PHI or member identifiers."""
    payload = {"event": event, **fields}
    logger.info(json.dumps(payload, ensure_ascii=True))


def _row_to_golden_out(row: Any) -> GoldenMemberOut:
    return GoldenMemberOut(
        golden_id=row["golden_id"],
        tenant_id=row["tenant_id"],
        first_name=row["first_name"],
        last_name=row["last_name"],
        sex=row["sex"],
        birth_year=row["birth_year"],
        preferred_language=row["preferred_language"],
        phone=row["phone"],
        care_manager=row["care_manager"],
        risk_tier=row["risk_tier"],
        open_gaps=json.loads(row["open_gaps_json"]),
        last_contact_at_utc=row["last_contact_at_utc"],
        last_contact_outcome=row["last_contact_outcome"],
        contact_prefs=ContactPrefs(
            phone=bool(row["pref_phone"]),
            sms=bool(row["pref_sms"]),
            do_not_contact=bool(row["do_not_contact"]),
        ),
        deceased_date=row["deceased_date"],
        contactable=bool(row["contactable"]),
        source_member_ids=json.loads(row["source_member_ids_json"]),
        priority_score=float(row["priority_score"]),
        updated_at_utc=row["updated_at_utc"],
    )


def create_app(db_path: str | None = None, auto_seed: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(db_path)
        if auto_seed:
            seed_from_data_dir(DATA_DIR, tenant_id=DEFAULT_TENANT, db_path=db_path)
        log_event("service_started", auto_seed=auto_seed)
        yield

    application = FastAPI(
        title="Marigold Valley Gravity Ingest & Merge Service",
        version="1.0.0",
        lifespan=lifespan,
    )

    @application.middleware("http")
    async def structured_logging_middleware(request: Request, call_next):
        req_id = uuid.uuid4().hex[:12]
        start = time.perf_counter()
        tenant_id = request.headers.get("x-tenant-id", DEFAULT_TENANT)
        response = await call_next(request)
        duration_ms = round((time.perf_counter() - start) * 1000.0, 2)
        # Never log query strings, request bodies, or member identifiers.
        log_event(
            "http_request",
            request_id=req_id,
            tenant_id=tenant_id,
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=duration_ms,
        )
        return response

    @application.get("/")
    def root() -> dict[str, Any]:
        return {
            "service": "marigold-gravity",
            "status": "ok",
            "endpoints": {
                "healthz": "/healthz",
                "readyz": "/readyz",
                "worklist": "/v1/worklist",
                "worklist_today": "/v1/worklist/today",
                "search": "/v1/golden-members",
                "lookup_by_golden_id": "/v1/golden-members/{golden_id}",
                "lookup_by_source_id": "POST /v1/golden-members/lookup",
                "admin_html": "/admin",
                "admin_json": "/admin/status",
                "metrics": "/metrics",
                "docs": "/docs",
            },
        }

    @application.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/readyz")
    def readyz() -> dict[str, str]:
        try:
            with db_session(db_path) as conn:
                conn.execute("SELECT 1 FROM golden_members LIMIT 1").fetchone()
        except Exception as exc:
            raise HTTPException(status_code=503, detail="database not ready") from exc
        return {"status": "ready"}

    @application.post("/v1/ingest/members", response_model=IngestResponse)
    def post_ingest_members(
        payload: MembersIngestPayload,
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
        idempotency_key: str | None = Header(default=None),
    ) -> IngestResponse:
        res = ingest_members(
            payload=payload.model_dump(),
            tenant_id=x_tenant_id,
            idempotency_key=idempotency_key,
            db_path=db_path,
        )
        log_event(
            "ingest_members_completed",
            tenant_id=x_tenant_id,
            run_id=res.run_id,
            replayed=res.replayed,
            total_rows=res.total_rows,
            inserted=res.inserted,
            merged=res.merged,
            skipped=res.skipped,
            rejected=res.rejected,
        )
        return res

    @application.post("/v1/ingest/claims", response_model=IngestResponse)
    def post_ingest_claims(
        payload: ClaimsIngestPayload,
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
        idempotency_key: str | None = Header(default=None),
    ) -> IngestResponse:
        res = ingest_claims(
            payload=payload.model_dump(),
            tenant_id=x_tenant_id,
            idempotency_key=idempotency_key,
            db_path=db_path,
        )
        log_event(
            "ingest_claims_completed",
            tenant_id=x_tenant_id,
            run_id=res.run_id,
            replayed=res.replayed,
            total_rows=res.total_rows,
            inserted=res.inserted,
            merged=res.merged,
            skipped=res.skipped,
            rejected=res.rejected,
        )
        return res

    @application.post("/v1/golden-members/lookup", response_model=GoldenMemberOut)
    def lookup_by_source_member_id(
        body: LookupRequest,
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
    ) -> GoldenMemberOut:
        with db_session(db_path) as conn:
            row = conn.execute(
                """
                SELECT g.*
                FROM member_sources s
                JOIN golden_members g ON g.golden_id = s.golden_id AND g.tenant_id = s.tenant_id
                WHERE s.tenant_id = ? AND s.source_member_id = ?
                """,
                (x_tenant_id, body.member_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="member not found")
        return _row_to_golden_out(row)

    @application.get("/v1/golden-members/{golden_id}", response_model=GoldenMemberOut)
    def get_golden_member(
        golden_id: str,
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
    ) -> GoldenMemberOut:
        with db_session(db_path) as conn:
            row = conn.execute(
                "SELECT * FROM golden_members WHERE tenant_id = ? AND golden_id = ?",
                (x_tenant_id, golden_id),
            ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="golden member not found")
        return _row_to_golden_out(row)

    @application.get("/v1/golden-members", response_model=WorklistResponse)
    def search_golden_members(
        care_manager: str | None = Query(default=None),
        gap: str | None = Query(default=None),
        contactable: bool | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
    ) -> WorklistResponse:
        clauses = ["tenant_id = ?"]
        params: list[Any] = [x_tenant_id]

        if care_manager:
            norm_cm = normalize_care_manager(care_manager)
            if norm_cm:
                clauses.append("care_manager_norm LIKE ?")
                params.append(f"%{norm_cm}%")
        if contactable is not None:
            clauses.append("contactable = ?")
            params.append(int(contactable))
        if gap:
            clauses.append("open_gaps_json LIKE ?")
            params.append(f'%"{gap.strip().upper()}"%')

        where_sql = " AND ".join(clauses)
        offset = (page - 1) * page_size

        with db_session(db_path) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM golden_members WHERE {where_sql}",
                params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM golden_members
                WHERE {where_sql}
                ORDER BY priority_score DESC, golden_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        return WorklistResponse(
            tenant_id=x_tenant_id,
            total=total,
            page=page,
            page_size=page_size,
            items=[_row_to_golden_out(r) for r in rows],
        )

    @application.get("/v1/worklist", response_model=WorklistResponse)
    def get_worklist(
        care_manager: str | None = Query(default=None),
        gap: str | None = Query(default=None),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=25, ge=1, le=200),
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
    ) -> WorklistResponse:
        """Prioritised outreach worklist (excludes opted-out, deceased, and zero-gap members)."""
        clauses = ["tenant_id = ?", "contactable = 1", "open_gaps_json != '[]'"]
        params: list[Any] = [x_tenant_id]

        if care_manager:
            norm_cm = normalize_care_manager(care_manager)
            if norm_cm:
                clauses.append("care_manager_norm LIKE ?")
                params.append(f"%{norm_cm}%")
        if gap:
            clauses.append("open_gaps_json LIKE ?")
            params.append(f'%"{gap.strip().upper()}"%')

        where_sql = " AND ".join(clauses)
        offset = (page - 1) * page_size

        with db_session(db_path) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM golden_members WHERE {where_sql}",
                params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM golden_members
                WHERE {where_sql}
                ORDER BY priority_score DESC, risk_tier DESC, golden_id ASC
                LIMIT ? OFFSET ?
                """,
                [*params, page_size, offset],
            ).fetchall()

        return WorklistResponse(
            tenant_id=x_tenant_id,
            total=total,
            page=page,
            page_size=page_size,
            items=[_row_to_golden_out(r) for r in rows],
        )

    @application.get("/v1/worklist/today", response_model=WorklistResponse)
    def get_worklist_today(
        care_manager: str | None = Query(default=None),
        gap: str | None = Query(default=None),
        as_of_date: str = Query(default="2026-12-17"),
        measure_year_end: str | None = Query(default=None),
        x_tenant_id: str = Header(default=DEFAULT_TENANT),
    ) -> WorklistResponse:
        """Today's 20: top 20 contactable members per care manager with <30-day measure-year-end weight."""
        clauses = ["tenant_id = ?", "contactable = 1", "open_gaps_json != '[]'"]
        params: list[Any] = [x_tenant_id]

        if care_manager:
            norm_cm = normalize_care_manager(care_manager)
            if norm_cm:
                clauses.append("care_manager_norm LIKE ?")
                params.append(f"%{norm_cm}%")
        if gap:
            clauses.append("open_gaps_json LIKE ?")
            params.append(f'%"{gap.strip().upper()}"%')

        where_sql = " AND ".join(clauses)
        try:
            bonus = compute_deadline_bonus(as_of_date=as_of_date, measure_year_end=measure_year_end)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="invalid date format; use YYYY or YYYY-MM-DD") from exc

        with db_session(db_path) as conn:
            total = conn.execute(
                f"SELECT COUNT(*) FROM golden_members WHERE {where_sql}",
                params,
            ).fetchone()[0]
            rows = conn.execute(
                f"""
                SELECT * FROM golden_members
                WHERE {where_sql}
                ORDER BY priority_score DESC, risk_tier DESC, golden_id ASC
                LIMIT 20
                """,
                params,
            ).fetchall()

        items = []
        for r in rows:
            out = _row_to_golden_out(r)
            out.priority_score = round(out.priority_score + bonus, 2)
            items.append(out)

        return WorklistResponse(
            tenant_id=x_tenant_id,
            total=min(total, 20),
            page=1,
            page_size=20,
            items=items,
        )

    @application.get("/admin/status")
    def admin_status(x_tenant_id: str = Header(default=DEFAULT_TENANT)) -> dict[str, Any]:
        with db_session(db_path) as conn:
            golden_count = conn.execute(
                "SELECT COUNT(*) FROM golden_members WHERE tenant_id = ?", (x_tenant_id,)
            ).fetchone()[0]
            source_count = conn.execute(
                "SELECT COUNT(*) FROM member_sources WHERE tenant_id = ?", (x_tenant_id,)
            ).fetchone()[0]
            contactable_count = conn.execute(
                "SELECT COUNT(*) FROM golden_members WHERE tenant_id = ? AND contactable = 1",
                (x_tenant_id,),
            ).fetchone()[0]
            claims_count = conn.execute(
                "SELECT COUNT(*) FROM claims WHERE tenant_id = ?", (x_tenant_id,)
            ).fetchone()[0]
            runs = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT run_id, source_type, snapshot_date, total_rows,
                           inserted_count, merged_count, skipped_count, rejected_count,
                           status, created_at_utc
                    FROM ingest_runs
                    WHERE tenant_id = ?
                    ORDER BY created_at_utc DESC
                    LIMIT 50
                    """,
                    (x_tenant_id,),
                ).fetchall()
            ]
            rejected = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT id, run_id, source_type, row_index, error_reason, created_at_utc
                    FROM rejected_rows
                    WHERE tenant_id = ?
                    ORDER BY id DESC
                    LIMIT 50
                    """,
                    (x_tenant_id,),
                ).fetchall()
            ]

        return {
            "tenant_id": x_tenant_id,
            "counts": {
                "golden_members": golden_count,
                "source_records": source_count,
                "merged_duplicates": max(0, source_count - golden_count),
                "contactable_members": contactable_count,
                "claims": claims_count,
                "rejected_rows": len(rejected),
            },
            "ingest_runs": runs,
            "rejected_rows": rejected,
        }

    @application.get("/admin", response_class=HTMLResponse)
    def admin_html(x_tenant_id: str = Header(default=DEFAULT_TENANT)) -> str:
        status = admin_status(x_tenant_id=x_tenant_id)
        c = status["counts"]
        run_rows = "".join(
            f"<tr><td>{r['run_id']}</td><td>{r['source_type']}</td><td>{r['total_rows']}</td>"
            f"<td>{r['inserted_count']}</td><td>{r['merged_count']}</td><td>{r['skipped_count']}</td>"
            f"<td>{r['rejected_count']}</td><td>{r['created_at_utc']}</td></tr>"
            for r in status["ingest_runs"]
        )
        rej_rows = "".join(
            f"<tr><td>{r['run_id']}</td><td>{r['source_type']}</td><td>{r['row_index']}</td>"
            f"<td>{r['error_reason']}</td><td>{r['created_at_utc']}</td></tr>"
            for r in status["rejected_rows"]
        ) or "<tr><td colspan='5'>None</td></tr>"
        return f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Gravity Admin Status</title>
<style>body{{font-family:system-ui,sans-serif;max-width:960px;margin:2rem auto;padding:0 1rem}}
table{{border-collapse:collapse;width:100%;margin:1rem 0}}th,td{{border:1px solid #ddd;padding:6px 10px;text-align:left}}
th{{background:#f5f5f5}}.cards{{display:flex;gap:1rem;flex-wrap:wrap}}.card{{border:1px solid #ddd;padding:10px 14px;border-radius:6px}}</style>
</head><body>
<h1>Gravity Ingest &amp; Merge Status ({status['tenant_id']})</h1>
<div class="cards">
  <div class="card"><b>Golden Members:</b> {c['golden_members']}</div>
  <div class="card"><b>Source Records:</b> {c['source_records']}</div>
  <div class="card"><b>Merged Duplicates:</b> {c['merged_duplicates']}</div>
  <div class="card"><b>Contactable:</b> {c['contactable_members']}</div>
  <div class="card"><b>Claims:</b> {c['claims']}</div>
</div>
<h2>Ingest Runs</h2>
<table><thead><tr><th>Run ID</th><th>Type</th><th>Total</th><th>Inserted</th><th>Merged</th><th>Skipped</th><th>Rejected</th><th>Created (UTC)</th></tr></thead>
<tbody>{run_rows}</tbody></table>
<h2>Rejected Rows (Dead-Letter)</h2>
<table><thead><tr><th>Run ID</th><th>Type</th><th>Row #</th><th>Reason</th><th>Created (UTC)</th></tr></thead>
<tbody>{rej_rows}</tbody></table>
</body></html>"""

    @application.get("/metrics", response_class=PlainTextResponse)
    def metrics(x_tenant_id: str = Header(default=DEFAULT_TENANT)) -> str:
        status = admin_status(x_tenant_id=x_tenant_id)
        c = status["counts"]
        lines = [
            "# HELP gravity_golden_members_total Total golden member records",
            "# TYPE gravity_golden_members_total gauge",
            f'gravity_golden_members_total{{tenant="{x_tenant_id}"}} {c["golden_members"]}',
            "# HELP gravity_source_records_total Total raw source member records",
            "# TYPE gravity_source_records_total gauge",
            f'gravity_source_records_total{{tenant="{x_tenant_id}"}} {c["source_records"]}',
            "# HELP gravity_contactable_members_total Total contactable golden members",
            "# TYPE gravity_contactable_members_total gauge",
            f'gravity_contactable_members_total{{tenant="{x_tenant_id}"}} {c["contactable_members"]}',
            "# HELP gravity_rejected_rows_total Total rejected ingest rows",
            "# TYPE gravity_rejected_rows_total counter",
            f'gravity_rejected_rows_total{{tenant="{x_tenant_id}"}} {c["rejected_rows"]}',
        ]
        return "\n".join(lines) + "\n"

    return application


app = create_app()
