"""Find out who created each resource, using CloudTrail event history.

CloudTrail's LookupEvents API only covers the last 90 days and allows about
2 requests per second per region, so results are cached in SQLite and the
lookups run as a throttled background scan.
"""
from __future__ import annotations

import json
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from .store import Store, now

CREATE_PREFIXES = ("Create", "Run", "Allocate", "Import", "Register", "Request", "Copy", "Launch")
GLOBAL_SERVICES = {"iam", "s3", "route53", "cloudfront", "organizations"}
MAX_PAGES = 6          # 50 events per page
MIN_INTERVAL = 0.55    # seconds between calls per region (limit is 2/s)
UNKNOWN_TTL_H = 24     # re-check "not found" results after a day


def lookup_targets(item: dict[str, Any]) -> tuple[str, str, list[tuple[str, str]]] | None:
    """(cache key, region to query, [(attribute key, value), ...]) for an item, or None if n/a."""
    arn = item.get("resource_arn") or ""
    rid = item.get("resource_id") or ""
    if not rid or arn.startswith("AWS::::Account"):
        return None
    region = item.get("region") or "us-east-1"
    if arn.startswith("AWS::IAM::AccessKey") or rid.startswith(("AKIA", "ASIA")):
        return f"key:{rid}", "us-east-1" if rid.startswith("AKIA") else region, [("AccessKeyId", rid)]
    service = arn.split(":")[2] if arn.startswith("arn:") else ""
    if service in GLOBAL_SERVICES:
        region = "us-east-1"
    cands = [rid]
    if arn.startswith("arn:") and arn != rid:
        cands.append(arn)
    return f"{region}:{rid}", region, [("ResourceName", c) for c in cands]


def _user(ev: dict[str, Any]) -> str:
    if ev.get("Username"):
        return ev["Username"]
    try:
        ident = json.loads(ev.get("CloudTrailEvent") or "{}").get("userIdentity", {})
    except ValueError:
        return ""
    arn = ident.get("arn", "")
    return arn.rsplit("/", 1)[-1] if arn else ident.get("invokedBy", "") or ident.get("type", "")


def find_creator(client: Any, attrs: list[tuple[str, str]], wait: Callable[[], None]) -> dict[str, Any]:
    """Look through CloudTrail events for the resource and pick its create event."""
    by_key = attrs[0][0] == "AccessKeyId"
    for key, value in attrs:
        events: list[dict] = []
        token = None
        for _ in range(MAX_PAGES):
            wait()
            kw: dict[str, Any] = {"LookupAttributes": [{"AttributeKey": key, "AttributeValue": value}], "MaxResults": 50}
            if token:
                kw["NextToken"] = token
            resp = client.lookup_events(**kw)
            events.extend(resp.get("Events", []))
            token = resp.get("NextToken")
            # Results come newest first; a create event ends the search.
            if any(e.get("EventName", "").startswith(CREATE_PREFIXES) for e in events) and not by_key:
                break
            if not token:
                break
        if not events:
            continue
        events.sort(key=lambda e: e["EventTime"])
        if by_key:
            e = events[0]
            return {"status": "used-by", "user": _user(e), "event": e["EventName"], "time": _iso(e["EventTime"])}
        creates = [e for e in events if e.get("EventName", "").startswith(CREATE_PREFIXES)]
        if creates:
            e = creates[0]
            return {"status": "found", "user": _user(e), "event": e["EventName"], "time": _iso(e["EventTime"])}
        e = events[0]
        return {"status": "earliest", "user": _user(e), "event": e["EventName"], "time": _iso(e["EventTime"]),
                "note": "Created more than 90 days ago; this is the earliest activity CloudTrail still has"}
    return {"status": "unknown", "note": "No CloudTrail events in the last 90 days"}


def _iso(t: Any) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ") if hasattr(t, "strftime") else str(t)


class CreatorScan:
    """Runs one background scan at a time and reports progress."""

    def __init__(self, store: Store, client_for: Callable[[str], Any]):
        self.store, self.client_for = store, client_for
        self.state: dict[str, Any] = {"running": False, "total": 0, "done": 0, "errors": 0, "error": ""}
        self._lock = threading.Lock()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.state)

    def start(self, items: list[dict[str, Any]], force: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.state["running"]:
                return dict(self.state)
        cached = self.store.creators()
        todo: dict[str, tuple[str, list]] = {}
        for it in items:
            t = lookup_targets(it)
            if not t:
                continue
            key, region, attrs = t
            c = cached.get(key)
            if c and not force and (c["status"] != "unknown" or _age_h(c["checked_at"]) < UNKNOWN_TTL_H) and c["status"] != "error":
                continue
            todo[key] = (region, attrs)
        with self._lock:
            self.state = {"running": bool(todo), "total": len(todo), "done": 0, "errors": 0, "error": "", "started_at": now()}
        if todo:
            threading.Thread(target=self._run, args=(todo,), daemon=True).start()
        return self.status()

    def _run(self, todo: dict[str, tuple[str, list]]) -> None:
        by_region: dict[str, list] = defaultdict(list)
        for key, (region, attrs) in todo.items():
            by_region[region].append((key, attrs))

        def region_worker(region: str, work: list) -> None:
            client = self.client_for(region)
            last = [0.0]

            def wait() -> None:
                delay = MIN_INTERVAL - (time.monotonic() - last[0])
                if delay > 0:
                    time.sleep(delay)
                last[0] = time.monotonic()

            for key, attrs in work:
                try:
                    res = find_creator(client, attrs, wait)
                except Exception as exc:  # noqa: BLE001
                    res = {"status": "error", "note": str(exc)[:300]}
                    with self._lock:
                        self.state["errors"] += 1
                        self.state["error"] = res["note"]
                self.store.save_creator(key, res)
                with self._lock:
                    self.state["done"] += 1

        try:
            with ThreadPoolExecutor(max_workers=max(1, len(by_region))) as pool:
                for f in [pool.submit(region_worker, r, w) for r, w in by_region.items()]:
                    f.result()
        finally:
            with self._lock:
                self.state["running"] = False
                self.state["finished_at"] = now()


def _age_h(ts: str) -> float:
    from datetime import datetime, timezone
    try:
        t = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return 1e9
    return (datetime.now(timezone.utc) - t).total_seconds() / 3600
