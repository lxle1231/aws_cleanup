"""AWS side: who am I, live checks and the delete jobs.

Uses the machine's normal AWS credential chain (profiles, SSO, env vars).
Nothing here stores credentials. Every real action is preceded by a fresh
live check, and every step is written to the audit log.
"""
from __future__ import annotations

import json
import threading
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, TokenRetrievalError

from . import clusters, compute
from .store import Store, now

PROTECT_TAGS = {"donotdelete", "do-not-delete", "do_not_delete", "protected", "aws-cleanup:keep", "keep"}
BOTO_CFG = Config(retries={"max_attempts": 8, "mode": "adaptive"})


def _err(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        e = exc.response.get("Error", {})
        return f"{e.get('Code', 'Error')}: {e.get('Message', str(exc))}"
    if isinstance(exc, (NoCredentialsError, TokenRetrievalError)):
        return f"{exc}. Sign in first, for example: aws sso login --profile <name>"
    return str(exc)


class Aws:
    def __init__(self) -> None:
        self.profile: str | None = None
        self._session: boto3.Session | None = None
        self._lock = threading.Lock()

    # identity -------------------------------------------------------------
    def session(self) -> boto3.Session:
        with self._lock:
            if self._session is None:
                self._session = boto3.Session(profile_name=self.profile) if self.profile else boto3.Session()
            return self._session

    def set_profile(self, profile: str | None) -> None:
        with self._lock:
            self.profile = profile or None
            self._session = None

    def profiles(self) -> list[str]:
        try:
            return sorted(boto3.Session().available_profiles)
        except Exception:  # noqa: BLE001
            return []

    def identity(self) -> dict[str, Any]:
        out: dict[str, Any] = {"profile": self.profile or "", "profiles": self.profiles()}
        try:
            ident = self.session().client("sts", config=BOTO_CFG).get_caller_identity()
            out.update(ok=True, account=ident["Account"], arn=ident["Arn"])
        except (BotoCoreError, ClientError, Exception) as exc:  # noqa: BLE001
            out.update(ok=False, error=_err(exc))
        return out

    def ec2(self, region: str):
        return self.session().client("ec2", region_name=region, config=BOTO_CFG)

    def client(self, service: str, region: str):
        return self.session().client(service, region_name=region, config=BOTO_CFG)

    # live check -------------------------------------------------------------
    def check_volumes(self, items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """Describe the volumes behind the given items. Returns item id -> live info."""
        by_region: dict[str, list[dict]] = defaultdict(list)
        for it in items:
            by_region[it["region"]].append(it)
        results: dict[str, dict[str, Any]] = {}

        def one_region(region: str, its: list[dict]) -> None:
            ec2 = self.ec2(region)
            found: dict[str, dict] = {}
            ids = [i["resource_id"] for i in its]
            for start in range(0, len(ids), 200):
                chunk = ids[start:start + 200]
                try:
                    resp = ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": chunk}])
                    for v in resp.get("Volumes", []):
                        found[v["VolumeId"]] = v
                except Exception as exc:  # noqa: BLE001
                    for i in its:
                        if i["resource_id"] in chunk:
                            results[i["id"]] = {"live": "error", "detail": _err(exc), "checked_at": now()}
            instance_ids = {a["InstanceId"] for v in found.values() for a in v.get("Attachments", [])}
            inst_state: dict[str, str] = {}
            if instance_ids:
                try:
                    for res in ec2.describe_instances(InstanceIds=sorted(instance_ids)).get("Reservations", []):
                        for inst in res.get("Instances", []):
                            inst_state[inst["InstanceId"]] = inst["State"]["Name"]
                except Exception:  # noqa: BLE001
                    pass
            for i in its:
                if i["id"] in results:
                    continue
                v = found.get(i["resource_id"])
                results[i["id"]] = self._volume_info(v, inst_state)

        with ThreadPoolExecutor(max_workers=8) as pool:
            for f in [pool.submit(one_region, r, its) for r, its in by_region.items()]:
                f.result()
        return results

    @staticmethod
    def _volume_info(v: dict | None, inst_state: dict[str, str]) -> dict[str, Any]:
        if v is None:
            return {"live": "gone", "detail": "Volume no longer exists", "checked_at": now()}
        tags = {t["Key"]: t["Value"] for t in v.get("Tags", [])}
        info: dict[str, Any] = {
            "checked_at": now(),
            "size_gb": v.get("Size"),
            "volume_type": v.get("VolumeType"),
            "state": v.get("State"),
            "name": tags.get("Name", ""),
            "tags": tags,
            "attachments": [
                {"instance_id": a["InstanceId"], "device": a.get("Device"), "instance_state": inst_state.get(a["InstanceId"], "unknown")}
                for a in v.get("Attachments", [])
            ],
        }
        protected = [k for k in tags if k.lower() in PROTECT_TAGS and str(tags[k]).lower() not in ("false", "no", "0")]
        if protected:
            info.update(live="protected", detail=f"Has protection tag {protected[0]}")
        elif v.get("State") == "available":
            info.update(live="ready", detail="Unattached and can be deleted")
        elif v.get("State") == "in-use":
            att = info["attachments"][0] if info["attachments"] else {}
            info.update(live="attached", detail=f"Attached to {att.get('instance_id')} ({att.get('instance_state')})")
        else:
            info.update(live="busy", detail=f"Volume state is {v.get('State')}")
        return info


WORLD = {"0.0.0.0/0", "::/0"}
WEB_PORTS = {80, 443}


def _world_open_rules(rules: list[dict], keep_web_ports: bool = True) -> list[dict]:
    out = []
    for r in rules:
        if r.get("IsEgress"):
            continue
        if (r.get("CidrIpv4") or r.get("CidrIpv6")) not in WORLD:
            continue
        frm, to = r.get("FromPort"), r.get("ToPort")
        if keep_web_ports and r.get("IpProtocol") == "tcp" and frm == to and frm in WEB_PORTS:
            continue
        out.append(r)
    return out


def _rule_text(r: dict) -> str:
    proto = r.get("IpProtocol")
    frm, to = r.get("FromPort"), r.get("ToPort")
    if proto == "-1":
        ports = "all traffic"
    else:
        ports = f"{proto} {frm}" if frm == to else f"{proto} {frm}-{to}"
    return f"{ports} from {r.get('CidrIpv4') or r.get('CidrIpv6')}"


def _restore_cmd(group_id: str, region: str, rules: list[dict]) -> str:
    perms = []
    for r in rules:
        p: dict[str, Any] = {"IpProtocol": r["IpProtocol"]}
        if r["IpProtocol"] != "-1":
            p.update(FromPort=r["FromPort"], ToPort=r["ToPort"])
        rng = {"Description": r["Description"]} if r.get("Description") else {}
        if r.get("CidrIpv4"):
            p["IpRanges"] = [{"CidrIp": r["CidrIpv4"], **rng}]
        else:
            p["Ipv6Ranges"] = [{"CidrIpv6": r["CidrIpv6"], **rng}]
        perms.append(p)
    return (f"aws ec2 authorize-security-group-ingress --region {region} --group-id {group_id} "
            f"--ip-permissions '{json.dumps(perms)}'")


def check_security_groups(aws: "Aws", items: list[dict[str, Any]], keep_web_ports: bool = True) -> dict[str, dict[str, Any]]:
    by_region: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        by_region[it["region"]].append(it)
    results: dict[str, dict[str, Any]] = {}

    def one_region(region: str, its: list[dict]) -> None:
        ec2 = aws.ec2(region)
        ids = sorted({i["resource_id"] for i in its})
        groups: dict[str, dict] = {}
        rules: dict[str, list[dict]] = defaultdict(list)
        try:
            for start in range(0, len(ids), 200):
                chunk = ids[start:start + 200]
                for g in ec2.describe_security_groups(Filters=[{"Name": "group-id", "Values": chunk}]).get("SecurityGroups", []):
                    groups[g["GroupId"]] = g
                paginator = ec2.get_paginator("describe_security_group_rules")
                for page in paginator.paginate(Filters=[{"Name": "group-id", "Values": chunk}]):
                    for r in page.get("SecurityGroupRules", []):
                        rules[r["GroupId"]].append(r)
        except Exception as exc:  # noqa: BLE001
            for i in its:
                results[i["id"]] = {"live": "error", "detail": _err(exc), "checked_at": now()}
            return
        for i in its:
            g = groups.get(i["resource_id"])
            if g is None:
                results[i["id"]] = {"live": "gone", "detail": "Security group no longer exists", "checked_at": now()}
                continue
            tags = {t["Key"]: t["Value"] for t in g.get("Tags", [])}
            open_rules = _world_open_rules(rules[g["GroupId"]], keep_web_ports)
            info: dict[str, Any] = {
                "checked_at": now(), "name": g.get("GroupName", ""), "vpc_id": g.get("VpcId", ""),
                "tags": tags, "open_rules": [_rule_text(r) for r in open_rules],
                "rule_ids": [r["SecurityGroupRuleId"] for r in open_rules],
            }
            protected = [k for k in tags if k.lower() in PROTECT_TAGS and str(tags[k]).lower() not in ("false", "no", "0")]
            if protected:
                info.update(live="protected", detail=f"Has protection tag {protected[0]}")
            elif open_rules:
                info.update(live="ready", detail=f"{len(open_rules)} internet-open rule(s): " + "; ".join(info["open_rules"]))
            else:
                info.update(live="clean", detail="No internet-open inbound rules left")
            results[i["id"]] = info

    with ThreadPoolExecutor(max_workers=8) as pool:
        for f in [pool.submit(one_region, r, its) for r, its in by_region.items()]:
            f.result()
    return results


def check_items(aws: "Aws", items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    vols = [i for i in items if i.get("fix") == "delete-volume"]
    sgs = [i for i in items if i.get("fix") == "revoke-open-ingress"]
    if vols:
        out.update(aws.check_volumes(vols))
    if sgs:
        out.update(check_security_groups(aws, sgs))
    for i in items:
        if i.get("fix") in ("terminate-instance", "delete-ecs-service"):
            try:
                if i["fix"] == "terminate-instance":
                    info = compute.instance_inspect(aws.ec2(i["region"]), i["resource_id"])
                else:
                    info = compute.service_inspect(aws.client("ecs", i["region"]), *compute.service_parts(i["resource_arn"], i["resource_id"]))
            except Exception as exc:  # noqa: BLE001
                info = {"live": "error", "detail": _err(exc)}
            out[i["id"]] = {**info, "checked_at": now()}
        if i.get("fix") in ("delete-eks-cluster", "delete-ecs-cluster"):
            try:
                if i["fix"] == "delete-eks-cluster":
                    info = clusters.eks_inspect(aws.client("eks", i["region"]), i["resource_id"])
                else:
                    info = clusters.ecs_inspect(aws.client("ecs", i["region"]), i["resource_id"])
            except Exception as exc:  # noqa: BLE001
                info = {"live": "error", "detail": _err(exc)}
            out[i["id"]] = {**info, "checked_at": now()}
    return out


class Jobs:
    """Runs delete jobs in the background and keeps their progress in memory."""

    def __init__(self, aws: Aws, store: Store):
        self.aws, self.store = aws, store
        self.jobs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self.jobs.get(job_id)
            return None if job is None else {**job, "items": [dict(x) for x in job["items"]]}

    def start(self, report_id: int, items: list[dict[str, Any]], opts: dict[str, Any]) -> str:
        job_id = uuid.uuid4().hex[:10]
        job = {
            "id": job_id, "report_id": report_id, "dry_run": bool(opts.get("dry_run", True)),
            "opts": opts, "started_at": now(), "finished_at": None, "state": "running",
            "items": [{"id": i["id"], "resource_id": i["resource_id"], "region": i["region"],
                       "savings": i.get("savings", 0), "status": "queued", "steps": []} for i in items],
        }
        with self._lock:
            self.jobs[job_id] = job
        threading.Thread(target=self._run, args=(job, items), daemon=True).start()
        return job_id

    def _run(self, job: dict[str, Any], items: list[dict[str, Any]]) -> None:
        ident = self.aws.identity()
        progress = {p["id"]: p for p in job["items"]}

        def log(item: dict, action: str, result: str, detail: str = "") -> None:
            with self._lock:
                progress[item["id"]]["steps"].append({"ts": now(), "action": action, "result": result, "detail": detail})
            self.store.audit(
                job_id=job["id"], report_id=job["report_id"], identity=ident.get("arn", ""),
                account_id=item["account_id"], region=item["region"], resource=item["resource_arn"],
                action=action, dry_run=job["dry_run"], result=result, detail=detail,
            )

        def set_status(item: dict, status: str, detail: str = "") -> None:
            with self._lock:
                progress[item["id"]]["status"] = status
                progress[item["id"]]["detail"] = detail

        if not ident.get("ok"):
            for it in items:
                set_status(it, "failed", ident.get("error", "Not signed in to AWS"))
                log(it, "preflight", "failed", ident.get("error", ""))
            self._finish(job)
            return

        # One security group can be flagged by several controls; fix it once.
        groups: dict[tuple, list[dict]] = defaultdict(list)
        for it in items:
            groups[(it.get("fix"), it["region"], it["resource_arn"])].append(it)

        def work(group: list[dict]) -> None:
            it = group[0]
            for g in group:
                set_status(g, "running")
            try:
                if it.get("fix") == "delete-volume":
                    status, detail = self._delete_volume(it, job, ident, log)
                elif it.get("fix") == "revoke-open-ingress":
                    status, detail = self._revoke_open_ingress(it, job, ident, log)
                elif it.get("fix") in ("delete-eks-cluster", "delete-ecs-cluster"):
                    status, detail = self._delete_cluster(it, job, ident, log)
                elif it.get("fix") in ("terminate-instance", "delete-ecs-service"):
                    status, detail = self._delete_compute(it, job, ident, log)
                else:
                    status, detail = "blocked", "Not a supported action"
                    log(it, "preflight", "blocked", detail)
            except Exception as exc:  # noqa: BLE001
                status, detail = "failed", _err(exc)
                log(it, "error", "failed", detail)
            for g in group:
                set_status(g, status, detail if g is it else f"{detail} (same resource as another selected finding)")
            if status in ("deleted", "fixed"):
                self.store.set_state([it["resource_arn"]], status, f"{status.capitalize()} by job {job['id']}")
                with self._lock:
                    p = progress[it["id"]]
                    snap, restore = p.get("snapshot_id"), p.get("restore_command")
                cb = it.get("created_by") or {}
                self.store.add_change(
                    job_id=job["id"], report_id=job["report_id"], identity=ident.get("arn", ""),
                    account_id=it["account_id"], account_name=it.get("account_name", ""), region=it["region"],
                    resource_arn=it["resource_arn"], resource_id=it["resource_id"], fix=it.get("fix"),
                    result=status, detail=detail,
                    savings=(it.get("monthly_cost") if it.get("beyond_report") else it.get("savings")) or 0, snapshot_id=snap,
                    restore_command=restore, created_by=cb.get("user", ""), owner=it.get("owner", ""))

        with ThreadPoolExecutor(max_workers=int(job["opts"].get("parallel", 6))) as pool:
            list(pool.map(work, groups.values()))
        self._finish(job)

    def _finish(self, job: dict[str, Any]) -> None:
        with self._lock:
            job["state"] = "done"
            job["finished_at"] = now()

    # the actual EBS volume flow ---------------------------------------------
    def _delete_volume(self, it: dict, job: dict, ident: dict, log: Callable) -> tuple[str, str]:
        dry = job["dry_run"]
        opts = job["opts"]
        vol = it["resource_id"]

        # 1. Guard rails: only report items, only supported actions, right account.
        blocked = self._guard(it, ident, log)
        if blocked:
            return blocked
        if it.get("beyond_report") and not opts.get("allow_beyond_report"):
            msg = "Not a delete recommendation; confirm deleting beyond the report to include it"
            log(it, "preflight", "blocked", msg)
            return "blocked", msg

        # 2. Fresh live check right before acting.
        info = self.aws.check_volumes([it])[it["id"]]
        log(it, "live-check", info["live"], info.get("detail", ""))
        if info["live"] == "gone":
            return "gone", info["detail"]
        if info["live"] in ("protected", "busy", "error"):
            return "blocked", info["detail"]

        ec2 = self.aws.ec2(it["region"])

        # 3. Attached volumes: only detach when allowed and the instance is stopped.
        if info["live"] == "attached":
            att = info["attachments"][0]
            if not opts.get("detach_stopped"):
                msg = f"{info['detail']}. Enable 'Detach from stopped instances' to include it."
                log(it, "detach", "blocked", msg)
                return "blocked", msg
            if att["instance_state"] != "stopped":
                msg = f"Instance {att['instance_id']} is {att['instance_state']}; only stopped instances are detached"
                log(it, "detach", "blocked", msg)
                return "blocked", msg
            ok, detail = self._call(ec2.detach_volume, dry, VolumeId=vol, InstanceId=att["instance_id"])
            log(it, "detach", ok, detail)
            if ok == "failed":
                return "failed", detail
            if not dry:
                ec2.get_waiter("volume_available").wait(VolumeIds=[vol], WaiterConfig={"Delay": 5, "MaxAttempts": 60})

        # 4. Snapshot first, and wait for it, so the data can be restored.
        if opts.get("snapshot", True):
            tags = [
                {"Key": "Name", "Value": f"aws-cleanup backup of {vol}"},
                {"Key": "aws-cleanup:source-volume", "Value": vol},
                {"Key": "aws-cleanup:job", "Value": job["id"]},
            ]
            if info.get("name"):
                tags.append({"Key": "aws-cleanup:volume-name", "Value": info["name"][:255]})
            ok, detail, resp = self._call(ec2.create_snapshot, dry, want_resp=True, VolumeId=vol,
                                          Description=f"Backup before deletion by aws-cleanup job {job['id']}",
                                          TagSpecifications=[{"ResourceType": "snapshot", "Tags": tags}])
            if ok == "failed":
                log(it, "snapshot", ok, detail)
                return "failed", f"Snapshot failed, volume kept: {detail}"
            if not dry:
                snap = resp["SnapshotId"]
                log(it, "snapshot", "started", snap)
                minutes = int(opts.get("snapshot_timeout_min", 60))
                try:
                    ec2.get_waiter("snapshot_completed").wait(
                        SnapshotIds=[snap], WaiterConfig={"Delay": 15, "MaxAttempts": max(1, minutes * 4)})
                except Exception as exc:  # noqa: BLE001
                    msg = f"Snapshot {snap} did not complete, volume kept: {_err(exc)}"
                    log(it, "snapshot", "failed", msg)
                    return "failed", msg
                log(it, "snapshot", "completed", snap)
                with self._lock:
                    for p in job["items"]:
                        if p["id"] == it["id"]:
                            p["snapshot_id"] = snap
            else:
                log(it, "snapshot", ok, detail)

        # 5. Delete.
        ok, detail = self._call(ec2.delete_volume, dry, VolumeId=vol)
        log(it, "delete", ok, detail)
        if ok == "failed":
            return "failed", detail
        return ("would-delete", "Dry run passed: permissions and state look good") if dry else ("deleted", "Volume deleted")

    def _guard(self, it: dict, ident: dict, log: Callable) -> tuple[str, str] | None:
        if not it.get("actionable"):
            log(it, "preflight", "blocked", "Not a supported action")
            return "blocked", "Not a supported action"
        if ident["account"] != it["account_id"]:
            msg = f"Signed in to account {ident['account']} but the resource is in {it['account_id']}"
            log(it, "preflight", "blocked", msg)
            return "blocked", msg
        if it.get("app_state") == "kept":
            log(it, "preflight", "blocked", "Marked as keep")
            return "blocked", "Marked as keep"
        return None

    def _delete_compute(self, it: dict, job: dict, ident: dict, log: Callable) -> tuple[str, str]:
        blocked = self._guard(it, ident, log)
        if blocked:
            return blocked
        if it.get("beyond_report") and not job["opts"].get("allow_beyond_report"):
            msg = "Not a delete recommendation; confirm deleting beyond the report to include it"
            log(it, "preflight", "blocked", msg)
            return "blocked", msg
        step = lambda action, result, detail="": log(it, action, result, detail)  # noqa: E731
        if it["fix"] == "terminate-instance":
            status, detail, snaps = compute.instance_terminate(
                self.aws.ec2(it["region"]), it["resource_id"], job["dry_run"], bool(job["opts"].get("snapshot", True)),
                job["id"], step, self._call)
            if snaps:
                with self._lock:
                    for p in job["items"]:
                        if p["id"] == it["id"]:
                            p["snapshot_id"] = ", ".join(snaps)
            return status, detail
        cluster, name = compute.service_parts(it["resource_arn"], it["resource_id"])
        return compute.service_delete(self.aws.client("ecs", it["region"]), cluster, name, job["dry_run"], step)

    def _delete_cluster(self, it: dict, job: dict, ident: dict, log: Callable) -> tuple[str, str]:
        blocked = self._guard(it, ident, log)
        if blocked:
            return blocked
        step = lambda action, result, detail="": log(it, action, result, detail)  # noqa: E731
        if it["fix"] == "delete-eks-cluster":
            return clusters.eks_delete(self.aws.client("eks", it["region"]), it["resource_id"], job["dry_run"], step)
        return clusters.ecs_delete(self.aws.client("ecs", it["region"]), it["resource_id"], job["dry_run"], step)

    def _revoke_open_ingress(self, it: dict, job: dict, ident: dict, log: Callable) -> tuple[str, str]:
        dry = job["dry_run"]
        blocked = self._guard(it, ident, log)
        if blocked:
            return blocked
        keep_web = bool(job["opts"].get("keep_web_ports", True))
        info = check_security_groups(self.aws, [it], keep_web)[it["id"]]
        log(it, "live-check", info["live"], info.get("detail", ""))
        if info["live"] == "gone":
            return "gone", info["detail"]
        if info["live"] == "clean":
            return "fixed" if not dry else "would-fix", info["detail"]
        if info["live"] in ("protected", "error"):
            return "blocked", info["detail"]

        ec2 = self.aws.ec2(it["region"])
        gid = it["resource_id"]
        # Keep an exact copy of what is removed so it can be put back.
        rules = [r for r in ec2.describe_security_group_rules(
            Filters=[{"Name": "group-id", "Values": [gid]}]).get("SecurityGroupRules", [])
            if r["SecurityGroupRuleId"] in set(info["rule_ids"])]
        backup = {"group_id": gid, "rules": rules, "restore_command": _restore_cmd(gid, it["region"], rules)}
        log(it, "backup-rules", "saved", json.dumps(backup, default=str))
        ok, detail = self._call(ec2.revoke_security_group_ingress, dry, GroupId=gid,
                                SecurityGroupRuleIds=info["rule_ids"])
        log(it, "revoke-ingress", ok, detail or "; ".join(info["open_rules"]))
        if ok == "failed":
            return "failed", detail
        with self._lock:
            for p in job["items"]:
                if p["id"] == it["id"]:
                    p["restore_command"] = backup["restore_command"]
        n = len(info["rule_ids"])
        if dry:
            return "would-fix", f"Dry run passed: would remove {n} rule(s): " + "; ".join(info["open_rules"])
        return "fixed", f"Removed {n} rule(s): " + "; ".join(info["open_rules"])

    @staticmethod
    def _call(fn: Callable, dry: bool, want_resp: bool = False, **kw):
        """Call an EC2 API. In dry run, AWS answers DryRunOperation when the call would succeed."""
        try:
            resp = fn(DryRun=dry, **kw)
            result = ("would-succeed", "Dry run") if dry else ("ok", "")
            return (*result, resp) if want_resp else result
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if dry and code == "DryRunOperation":
                result = ("would-succeed", "Dry run: request would have succeeded")
            else:
                result = ("failed", _err(exc))
            return (*result, None) if want_resp else result


def verify_change(aws: Aws, ch: dict[str, Any]) -> tuple[str, str]:
    """Check in AWS that a recorded deletion or fix is still in effect."""
    region, rid, fix = ch["region"], ch["resource_id"], ch["fix"]
    try:
        if fix == "delete-volume":
            ec2 = aws.ec2(region)
            vols = ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": [rid]}]).get("Volumes", [])
            if vols:
                return "still-exists", f"Volume still exists (state {vols[0].get('State')})"
            msg = "Volume is gone"
            if ch.get("snapshot_id"):
                snaps = ec2.describe_snapshots(Filters=[{"Name": "snapshot-id", "Values": [ch["snapshot_id"]]}]).get("Snapshots", [])
                msg += f"; backup snapshot {ch['snapshot_id']} " + (f"is {snaps[0].get('State')}" if snaps else "no longer exists")
            return "verified", msg
        if fix == "revoke-open-ingress":
            info = check_security_groups(aws, [{"id": "x", "region": region, "resource_id": rid}], keep_web_ports=True)["x"]
            if info["live"] == "gone":
                return "verified", "Security group no longer exists"
            if info["live"] == "clean":
                return "verified", "No internet-open inbound rules"
            if info["live"] == "ready":
                return "still-exists", "Internet-open rules are back: " + "; ".join(info["open_rules"])
            return "error", info.get("detail", "")
        if fix == "terminate-instance":
            info = compute.instance_inspect(aws.ec2(region), rid)
            return ("verified", "Instance is terminated") if info["live"] == "gone" else ("still-exists", f"Instance still exists ({info.get('state')})")
        if fix == "delete-ecs-service":
            info = compute.service_inspect(aws.client("ecs", region), *compute.service_parts(ch["resource_arn"], rid))
            return ("verified", "Service is gone") if info["live"] == "gone" else ("still-exists", f"Service still exists ({info.get('state')})")
        if fix == "delete-eks-cluster":
            info = clusters.eks_inspect(aws.client("eks", region), rid)
            return ("verified", "Cluster is gone") if info["live"] == "gone" else ("still-exists", f"Cluster still exists ({info.get('state')})")
        if fix == "delete-ecs-cluster":
            info = clusters.ecs_inspect(aws.client("ecs", region), rid)
            return ("verified", "Cluster is gone") if info["live"] == "gone" else ("still-exists", "Cluster still exists")
    except Exception as exc:  # noqa: BLE001
        return "error", _err(exc)
    return "error", f"Unknown change type {fix}"
