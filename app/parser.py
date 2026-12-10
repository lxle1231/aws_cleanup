"""Parse the weekly CloudOps AWS report (.xlsx) into a flat list of items.

The report's "- all" sheets have a title row, a count row, a blank row and then
the header row. We locate the header row by looking for known column names so a
small layout change in the report does not break the import.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, BinaryIO

import openpyxl

COST_SHEET = "Cost Optimization - all"
SECHUB_SHEET = "Security Hub - all"
GUARDDUTY_SHEET = "GuardDuty - all"

# Security Hub controls about security groups open to the internet. For these
# the app can remove the 0.0.0.0/0 and ::/0 inbound rules.
OPEN_SG_CONTROLS = {"EC2.13", "EC2.14", "EC2.18", "EC2.19", "EC2.53", "EC2.54"}


def beyond_report(source: str, action: str, fix: str) -> bool:
    """True when the app can delete it but the report did not recommend deleting it."""
    return bool(fix) and source == "cost" and action != "Delete"


def fix_for(source: str, resource_type: str, action: str) -> str:
    """Name of the fix the app can carry out for an item, or "" if review only."""
    if source == "cost" and resource_type == "EbsVolume":
        return "delete-volume"
    # Not delete recommendations (Rightsize, MigrateToGraviton, ...): the app can
    # still check them and, with an extra warning, delete them.
    if source == "cost" and resource_type == "Ec2Instance":
        return "terminate-instance"
    if source == "cost" and resource_type == "EcsService":
        return "delete-ecs-service"
    if source == "securityhub" and resource_type == "ec2:security-group" and action in OPEN_SG_CONTROLS:
        return "revoke-open-ingress"
    if source == "securityhub" and resource_type == "eks:cluster":
        return "delete-eks-cluster"
    if source == "securityhub" and resource_type == "ecs:cluster":
        return "delete-ecs-cluster"
    return ""


class ReportError(ValueError):
    """The uploaded file is not a report this app understands."""


@dataclass
class Item:
    source: str                      # cost | securityhub | guardduty
    account_id: str
    account_name: str
    region: str
    resource_arn: str
    resource_id: str
    resource_type: str
    action: str                      # Delete, Rightsize, control id, finding type
    title: str
    recommendation: str = ""
    severity: str = ""
    owner: str = ""
    status: str = ""
    savings: float = 0.0
    monthly_cost: float = 0.0
    first_seen: str = ""
    description: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    id: str = ""
    fix: str = ""
    actionable: bool = False
    beyond_report: bool = False

    def finalize(self) -> "Item":
        key = "|".join([self.source, self.account_id, self.region, self.resource_arn, self.action])
        self.id = hashlib.sha1(key.encode()).hexdigest()[:16]
        self.fix = fix_for(self.source, self.resource_type, self.action)
        self.actionable = bool(self.fix)
        self.beyond_report = beyond_report(self.source, self.action, self.fix)
        return self

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Report:
    title: str
    generated: str
    items: list[Item]
    accounts: dict[str, str]          # account id -> name

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {"cost": 0, "securityhub": 0, "guardduty": 0}
        for it in self.items:
            out[it.source] += 1
        return out


def _s(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _f(v: Any) -> float:
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return 0.0


def _rows(ws, required: set[str]) -> list[dict[str, Any]]:
    rows = ws.iter_rows(values_only=True)
    header: list[str] | None = None
    for _ in range(15):
        try:
            row = next(rows)
        except StopIteration:
            break
        names = [_s(c) for c in row]
        if required.issubset(names):
            header = names
            break
    if header is None:
        raise ReportError(f"Sheet '{ws.title}' has no header row with {sorted(required)}")
    out = []
    for row in rows:
        if row is None or all(c is None for c in row):
            continue
        out.append({h: row[i] if i < len(row) else None for i, h in enumerate(header) if h})
    return out


def _resource_id(arn: str) -> str:
    # arn:aws:ec2:us-east-1:123:volume/vol-abc -> vol-abc
    # AWS::IAM::AccessKey:ASIA... -> ASIA...
    if arn.startswith("arn:"):
        tail = arn.split(":", 5)[-1]
        if tail.startswith("stack/"):
            # arn:...:stack/<name>/<uuid>: the name is what people recognise
            return tail.split("/")[1]
        return re.split(r"[/:]", tail)[-1] if ("/" in tail or ":" in tail) else tail
    return arn.rsplit(":", 1)[-1] if ":" in arn else arn


def _arn_type(arn: str) -> str:
    if arn.startswith("arn:"):
        parts = arn.split(":", 5)
        service = parts[2]
        tail = parts[5] if len(parts) > 5 else ""
        kind = re.split(r"[/:]", tail)[0] if ("/" in tail or ":" in tail) else ""
        return f"{service}:{kind}" if kind else service
    if arn.startswith("AWS::"):
        # AWS::::Account:123 -> Account, AWS::IAM::AccessKey:ASIA -> IAM::AccessKey
        parts = [p for p in arn.split(":") if p][1:-1]
        return "::".join(parts) or arn
    return ""


def parse_report(fp: str | BinaryIO) -> Report:
    try:
        wb = openpyxl.load_workbook(fp, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - surface any openpyxl failure
        raise ReportError(f"Could not open the file as an Excel workbook: {exc}") from exc

    names = set(wb.sheetnames)
    if not names & {COST_SHEET, SECHUB_SHEET, GUARDDUTY_SHEET}:
        raise ReportError(
            "This does not look like the weekly AWS report: none of the sheets "
            f"'{COST_SHEET}', '{SECHUB_SHEET}' or '{GUARDDUTY_SHEET}' were found."
        )

    title, generated = "Weekly AWS report", ""
    if "Overview" in names:
        first = [r[0] for r in wb["Overview"].iter_rows(max_row=2, values_only=True)]
        title = _s(first[0]) or title
        if len(first) > 1:
            m = re.search(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) UTC", _s(first[1]))
            generated = m.group(1) if m else _s(first[1])

    items: list[Item] = []
    accounts: dict[str, str] = {}

    if COST_SHEET in names:
        for r in _rows(wb[COST_SHEET], {"ActionType", "ResourceType", "Resource"}):
            arn = _s(r.get("Resource"))
            acct = _s(r.get("Account"))
            accounts[acct] = _s(r.get("AccountName"))
            items.append(Item(
                source="cost",
                account_id=acct,
                account_name=_s(r.get("AccountName")),
                region=_s(r.get("Region")),
                resource_arn=arn,
                resource_id=_resource_id(arn),
                resource_type=_s(r.get("ResourceType")),
                action=_s(r.get("ActionType")),
                title=f"{_s(r.get('ActionType'))} {_s(r.get('ResourceType'))}",
                recommendation=_s(r.get("RecommendedResource")),
                severity=_s(r.get("ImplementationEffort")),
                owner=_s(r.get("Owner")),
                status=_s(r.get("Status")),
                savings=_f(r.get("EstimatedMonthlySavings")),
                monthly_cost=_f(r.get("EstimatedMonthlyCost")),
                first_seen=_s(r.get("FirstReported")),
                extra={
                    "current": _s(r.get("CurrentResource")),
                    "restart_needed": _s(r.get("RestartNeeded")),
                    "rollback_possible": _s(r.get("RollbackPossible")),
                    "recommendation_id": _s(r.get("RecommendationId")),
                    "source": _s(r.get("Source")),
                    "lookback_days": _s(r.get("LookbackDays")),
                },
            ).finalize())

    if SECHUB_SHEET in names:
        for r in _rows(wb[SECHUB_SHEET], {"Severity", "Standard", "Resource"}):
            arn = _s(r.get("Resource"))
            acct = _s(r.get("Account"))
            accounts.setdefault(acct, _s(r.get("AccountName")))
            control = _s(r.get("Standard")).replace("security-control/", "")
            items.append(Item(
                source="securityhub",
                account_id=acct,
                account_name=_s(r.get("AccountName")),
                region=_s(r.get("Region")),
                resource_arn=arn,
                resource_id=_resource_id(arn),
                resource_type=_arn_type(arn),
                action=control,
                title=_s(r.get("Title")),
                severity=_s(r.get("Severity")).upper(),
                owner=_s(r.get("Owner")),
                status=_s(r.get("Status")),
                description=_s(r.get("Description")),
            ).finalize())

    if GUARDDUTY_SHEET in names:
        for r in _rows(wb[GUARDDUTY_SHEET], {"Severity", "FindingType", "Resource"}):
            arn = _s(r.get("Resource"))
            acct = _s(r.get("Account"))
            accounts.setdefault(acct, _s(r.get("AccountName")))
            items.append(Item(
                source="guardduty",
                account_id=acct,
                account_name=_s(r.get("AccountName")),
                region=_s(r.get("Region")),
                resource_arn=arn,
                resource_id=_resource_id(arn),
                resource_type=_s(r.get("ResourceType")),
                action=_s(r.get("FindingType")),
                title=_s(r.get("Title")),
                severity=_s(r.get("Severity")).upper(),
                owner=_s(r.get("Owner")),
                status=_s(r.get("Status")),
                first_seen=_s(r.get("FirstSeen")),
                description=_s(r.get("Description")),
                extra={"last_seen": _s(r.get("LastSeen"))},
            ).finalize())

    # The same resource/action can appear twice in a report; keep the first.
    seen: set[str] = set()
    unique = []
    for it in items:
        if it.id not in seen:
            seen.add(it.id)
            unique.append(it)

    if not generated:
        generated = datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    return Report(title=title, generated=generated, items=unique, accounts=accounts)
