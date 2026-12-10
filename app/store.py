"""Local SQLite storage for imported reports, "keep" decisions and the audit log.

Everything lives in ~/.aws-cleanup/ (override with AWS_CLEANUP_HOME). No AWS
credentials are ever written here.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .parser import Report, beyond_report, fix_for

_lock = threading.RLock()


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def data_dir() -> Path:
    d = Path(os.environ.get("AWS_CLEANUP_HOME", Path.home() / ".aws-cleanup"))
    d.mkdir(parents=True, exist_ok=True)
    return d


SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  filename TEXT, title TEXT, generated TEXT, imported_at TEXT,
  accounts TEXT, counts TEXT
);
CREATE TABLE IF NOT EXISTS items (
  report_id INTEGER, id TEXT, data TEXT,
  PRIMARY KEY (report_id, id)
);
CREATE TABLE IF NOT EXISTS item_state (
  resource_arn TEXT PRIMARY KEY,
  state TEXT,              -- deleted | fixed | kept
  note TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS creators (
  key TEXT PRIMARY KEY, data TEXT, checked_at TEXT
);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT, job_id TEXT, report_id INTEGER, identity TEXT,
  account_id TEXT, account_name TEXT, region TEXT, resource_arn TEXT, resource_id TEXT,
  fix TEXT, result TEXT, detail TEXT, savings REAL, snapshot_id TEXT, restore_command TEXT,
  created_by TEXT, owner TEXT,
  verify_status TEXT, verify_detail TEXT, verified_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT, job_id TEXT, report_id INTEGER, identity TEXT,
  account_id TEXT, region TEXT, resource TEXT, action TEXT,
  dry_run INTEGER, result TEXT, detail TEXT
);
"""


class Store:
    def __init__(self, path: Path | None = None):
        self.path = path or data_dir() / "aws-cleanup.db"
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    # reports ---------------------------------------------------------------
    def add_report(self, filename: str, report: Report) -> int:
        with _lock:
            cur = self.db.execute(
                "INSERT INTO reports (filename, title, generated, imported_at, accounts, counts) VALUES (?,?,?,?,?,?)",
                (filename, report.title, report.generated, now(), json.dumps(report.accounts), json.dumps(report.summary())),
            )
            rid = cur.lastrowid
            self.db.executemany(
                "INSERT OR REPLACE INTO items (report_id, id, data) VALUES (?,?,?)",
                [(rid, it.id, json.dumps(it.to_dict())) for it in report.items],
            )
            self.db.commit()
            return rid

    def reports(self) -> list[dict[str, Any]]:
        with _lock:
            rows = self.db.execute("SELECT * FROM reports ORDER BY id DESC").fetchall()
        return [{**dict(r), "accounts": json.loads(r["accounts"]), "counts": json.loads(r["counts"])} for r in rows]

    def report(self, rid: int) -> dict[str, Any] | None:
        return next((r for r in self.reports() if r["id"] == rid), None)

    def delete_report(self, rid: int) -> None:
        with _lock:
            self.db.execute("DELETE FROM items WHERE report_id=?", (rid,))
            self.db.execute("DELETE FROM reports WHERE id=?", (rid,))
            self.db.commit()

    def items(self, rid: int, ids: list[str] | None = None) -> list[dict[str, Any]]:
        with _lock:
            if ids is None:
                rows = self.db.execute("SELECT data FROM items WHERE report_id=?", (rid,)).fetchall()
            else:
                q = ",".join("?" * len(ids)) or "''"
                rows = self.db.execute(f"SELECT data FROM items WHERE report_id=? AND id IN ({q})", (rid, *ids)).fetchall()
            states = {r["resource_arn"]: dict(r) for r in self.db.execute("SELECT * FROM item_state")}
        out = []
        for r in rows:
            it = json.loads(r["data"])
            # Recompute what the app can do, so reports imported by an older
            # version pick up newly supported actions.
            if it["resource_type"] == "EbsVolume" and not it["resource_id"].startswith("vol-"):
                it["resource_id"] = it["resource_arn"].rsplit("/", 1)[-1]  # older imports used the volume type here
            it["fix"] = fix_for(it["source"], it["resource_type"], it["action"])
            it["actionable"] = bool(it["fix"])
            it["beyond_report"] = beyond_report(it["source"], it["action"], it["fix"])
            st = states.get(it["resource_arn"]) if it.get("actionable") else None
            it["app_state"] = st["state"] if st else ""
            it["app_note"] = st["note"] if st else ""
            out.append(it)
        return out

    def previous_arns(self, rid: int) -> set[str]:
        """Resource ARNs present in the report imported just before this one."""
        with _lock:
            prev = self.db.execute("SELECT id FROM reports WHERE id < ? ORDER BY id DESC LIMIT 1", (rid,)).fetchone()
            if not prev:
                return set()
            rows = self.db.execute("SELECT data FROM items WHERE report_id=?", (prev["id"],)).fetchall()
        return {json.loads(r["data"])["resource_arn"] for r in rows}

    # keep / deleted state -----------------------------------------------------
    def set_state(self, arns: list[str], state: str, note: str = "") -> None:
        with _lock:
            if state:
                self.db.executemany(
                    "INSERT OR REPLACE INTO item_state (resource_arn, state, note, updated_at) VALUES (?,?,?,?)",
                    [(a, state, note, now()) for a in arns],
                )
            else:
                self.db.executemany("DELETE FROM item_state WHERE resource_arn=?", [(a,) for a in arns])
            self.db.commit()

    # who created what (CloudTrail cache) --------------------------------------
    def creators(self) -> dict[str, dict[str, Any]]:
        with _lock:
            rows = self.db.execute("SELECT * FROM creators").fetchall()
        return {r["key"]: {**json.loads(r["data"]), "checked_at": r["checked_at"]} for r in rows}

    def save_creator(self, key: str, data: dict[str, Any]) -> None:
        with _lock:
            self.db.execute("INSERT OR REPLACE INTO creators (key, data, checked_at) VALUES (?,?,?)",
                            (key, json.dumps(data), now()))
            self.db.commit()

    # history of completed changes ------------------------------------------
    CHANGE_COLS = ["ts", "job_id", "report_id", "identity", "account_id", "account_name", "region", "resource_arn",
                   "resource_id", "fix", "result", "detail", "savings", "snapshot_id", "restore_command", "created_by", "owner"]

    def add_change(self, **row: Any) -> None:
        row.setdefault("ts", now())
        cols = self.CHANGE_COLS
        with _lock:
            self.db.execute(f"INSERT INTO changes ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                            [row.get(c) for c in cols])
            self.db.commit()

    def changes(self, ids: list[int] | None = None) -> list[dict[str, Any]]:
        with _lock:
            if ids is None:
                rows = self.db.execute("SELECT * FROM changes ORDER BY id DESC").fetchall()
            else:
                q = ",".join("?" * len(ids)) or "''"
                rows = self.db.execute(f"SELECT * FROM changes WHERE id IN ({q}) ORDER BY id DESC", ids).fetchall()
        return [dict(r) for r in rows]

    def set_verify(self, cid: int, status: str, detail: str) -> None:
        with _lock:
            self.db.execute("UPDATE changes SET verify_status=?, verify_detail=?, verified_at=? WHERE id=?",
                            (status, detail, now(), cid))
            self.db.commit()

    # audit ----------------------------------------------------------------
    def audit(self, **row: Any) -> None:
        row.setdefault("ts", now())
        row["dry_run"] = int(bool(row.get("dry_run")))
        cols = ["ts", "job_id", "report_id", "identity", "account_id", "region", "resource", "action", "dry_run", "result", "detail"]
        with _lock:
            self.db.execute(
                f"INSERT INTO audit ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [row.get(c) for c in cols],
            )
            self.db.commit()

    def audit_log(self, limit: int = 5000) -> list[dict[str, Any]]:
        with _lock:
            rows = self.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
