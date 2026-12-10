"""FastAPI app: JSON API plus the single-page UI."""
from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, List, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .aws import Aws, Jobs, check_items, verify_change
from .creators import CreatorScan, lookup_targets
from .links import enrich
from .parser import ReportError, parse_report
from .store import Store

STATIC = Path(__file__).parent / "static"
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
CONFIRM_WORD = "DELETE"


class Ids(BaseModel):
    ids: list[str] = Field(default_factory=list)


class StateBody(Ids):
    state: str = ""          # kept | "" (clear)
    note: str = ""


class ExecuteBody(Ids):
    dry_run: bool = True
    snapshot: bool = True
    detach_stopped: bool = False
    keep_web_ports: bool = True
    allow_beyond_report: bool = False
    confirm: str = ""


class VerifyBody(BaseModel):
    ids: Optional[List[int]] = None


class ProfileBody(BaseModel):
    profile: str = ""


def create_app(store: Store | None = None, aws: Aws | None = None) -> FastAPI:
    store = store or Store()
    aws = aws or Aws()
    jobs = Jobs(aws, store)
    scan = CreatorScan(store, lambda region: aws.client("cloudtrail", region))
    live: dict[str, dict[str, Any]] = {}
    app = FastAPI(title="AWS Cleanup", docs_url=None, redoc_url=None)
    app.state.store, app.state.aws, app.state.jobs = store, aws, jobs

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # Block DNS rebinding and cross-site requests from other web pages.
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in ALLOWED_HOSTS:
            return JSONResponse({"detail": "Forbidden host"}, status_code=403)
        if request.method not in ("GET", "HEAD") and request.headers.get("x-aws-cleanup") != "1":
            return JSONResponse({"detail": "Missing X-AWS-Cleanup header"}, status_code=403)
        return await call_next(request)

    def report_items(rid: int, ids: list[str] | None = None) -> list[dict[str, Any]]:
        if store.report(rid) is None:
            raise HTTPException(404, "Report not found")
        return store.items(rid, ids)

    # identity ---------------------------------------------------------------
    @app.get("/api/identity")
    def identity():
        return aws.identity()

    @app.post("/api/profile")
    def set_profile(body: ProfileBody):
        if body.profile and body.profile not in aws.profiles():
            raise HTTPException(400, f"Unknown AWS profile '{body.profile}'")
        aws.set_profile(body.profile)
        live.clear()
        return aws.identity()

    # reports ----------------------------------------------------------------
    @app.get("/api/reports")
    def reports():
        return store.reports()

    @app.post("/api/reports")
    async def upload(file: UploadFile = File(...)):
        data = await file.read()
        if len(data) > 50 * 1024 * 1024:
            raise HTTPException(413, "File is larger than 50 MB")
        try:
            report = parse_report(io.BytesIO(data))
        except ReportError as exc:
            raise HTTPException(400, str(exc)) from exc
        rid = store.add_report(file.filename or "report.xlsx", report)
        return store.report(rid)

    @app.delete("/api/reports/{rid}")
    def delete_report(rid: int):
        store.delete_report(rid)
        return {"ok": True}

    @app.get("/api/reports/{rid}/items")
    def items(rid: int):
        its = report_items(rid)
        prev = store.previous_arns(rid)
        has_prev = bool(prev)
        creators = store.creators()
        for it in its:
            it["live"] = live.get(it["id"])
            it["new_this_week"] = has_prev and it["resource_arn"] not in prev
            t = lookup_targets(it)
            it["created_by"] = creators.get(t[0]) if t else {"status": "n/a"}
            enrich(it)
        return its

    @app.post("/api/reports/{rid}/creators")
    def scan_creators(rid: int, force: bool = False):
        ident = aws.identity()
        if not ident.get("ok"):
            raise HTTPException(401, ident.get("error", "Not signed in to AWS"))
        its = [i for i in report_items(rid) if i["account_id"] == ident["account"]]
        if not its:
            raise HTTPException(400, "You are signed in to a different AWS account than this report")
        return scan.start(its, force=force)

    @app.get("/api/creators/status")
    def scan_status():
        return scan.status()

    @app.post("/api/reports/{rid}/check")
    def check(rid: int, body: Ids):
        its = [i for i in report_items(rid, body.ids) if i.get("actionable")]
        if not its:
            return {}
        ident = aws.identity()
        if not ident.get("ok"):
            raise HTTPException(401, ident.get("error", "Not signed in to AWS"))
        wrong = [i for i in its if i["account_id"] != ident["account"]]
        res = check_items(aws, [i for i in its if i["account_id"] == ident["account"]])
        for i in wrong:
            res[i["id"]] = {"live": "wrong-account",
                            "detail": f"Signed in to {ident['account']}, resource is in {i['account_id']}"}
        live.update(res)
        return res

    @app.post("/api/reports/{rid}/state")
    def set_state(rid: int, body: StateBody):
        if body.state not in ("kept", ""):
            raise HTTPException(400, "state must be 'kept' or empty")
        its = [i for i in report_items(rid, body.ids) if i.get("actionable")]
        store.set_state(sorted({i["resource_arn"] for i in its}), body.state, body.note)
        return {"updated": len(its)}

    @app.post("/api/reports/{rid}/execute")
    def execute(rid: int, body: ExecuteBody):
        if not body.dry_run and body.confirm != CONFIRM_WORD:
            raise HTTPException(400, f"Type {CONFIRM_WORD} to confirm a real run")
        # Only items from this imported report can ever be acted on.
        its = [i for i in report_items(rid, body.ids) if i.get("actionable")]
        if not its:
            raise HTTPException(400, "None of the selected items can be acted on")
        creators = store.creators()
        for it in its:
            t = lookup_targets(it)
            it["created_by"] = creators.get(t[0]) if t else None
        opts = body.model_dump(exclude={"ids", "confirm"})
        job_id = jobs.start(rid, its, opts)
        return {"job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: str):
        j = jobs.get(job_id)
        if j is None:
            raise HTTPException(404, "Job not found")
        return j

    # history ------------------------------------------------------------------
    @app.get("/api/history")
    def history():
        return store.changes()

    @app.post("/api/history/verify")
    def verify(body: VerifyBody):
        ident = aws.identity()
        if not ident.get("ok"):
            raise HTTPException(401, ident.get("error", "Not signed in to AWS"))
        rows = store.changes(body.ids)
        out = {}
        from concurrent.futures import ThreadPoolExecutor

        def one(ch):
            if ch["account_id"] != ident["account"]:
                return ch["id"], ("skipped", f"Signed in to {ident['account']}, this was in {ch['account_id']}")
            return ch["id"], verify_change(aws, ch)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for cid, (st, detail) in pool.map(one, rows):
                if st != "skipped":
                    store.set_verify(cid, st, detail)
                out[cid] = {"verify_status": st, "verify_detail": detail}
        return out

    # audit ----------------------------------------------------------------------
    @app.get("/api/audit")
    def audit():
        return store.audit_log()

    @app.get("/api/audit.csv")
    def audit_csv():
        rows = store.audit_log(limit=1_000_000)
        buf = io.StringIO()
        cols = ["ts", "job_id", "report_id", "identity", "account_id", "region", "resource", "action", "dry_run", "result", "detail"]
        w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
        return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=aws-cleanup-audit.csv"})

    # UI ----------------------------------------------------------------------
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
