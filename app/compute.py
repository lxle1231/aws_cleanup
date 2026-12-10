"""EC2 instances and ECS services from Rightsize / MigrateToGraviton rows.

The report recommends resizing these, not deleting them. The app can still
check them live and, if the user insists, terminate or delete them.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from botocore.exceptions import ClientError

from .clusters import WAIT, _protected

ASG_TAGS = ("aws:autoscaling:groupName", "eks:nodegroup-name")


# ---------------------------------------------------------------- EC2 instances
def instance_inspect(ec2: Any, instance_id: str) -> dict[str, Any]:
    res = ec2.describe_instances(Filters=[{"Name": "instance-id", "Values": [instance_id]}]).get("Reservations", [])
    insts = [i for r in res for i in r.get("Instances", [])]
    if not insts or insts[0]["State"]["Name"] in ("terminated", "shutting-down"):
        return {"live": "gone", "detail": "Instance no longer exists or is terminated"}
    i = insts[0]
    tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
    vols = [b["Ebs"]["VolumeId"] for b in i.get("BlockDeviceMappings", []) if "Ebs" in b]
    info: dict[str, Any] = {
        "name": tags.get("Name", ""), "state": i["State"]["Name"], "instance_type": i.get("InstanceType"),
        "launch_time": str(i.get("LaunchTime", "")), "tags": tags, "volumes": vols,
    }
    try:
        tp = ec2.describe_instance_attribute(InstanceId=instance_id, Attribute="disableApiTermination")
        info["termination_protection"] = bool(tp.get("DisableApiTermination", {}).get("Value"))
    except ClientError:
        info["termination_protection"] = False
    prot = _protected(tags)
    managed = next((f"{k}={tags[k]}" for k in ASG_TAGS if k in tags), "")
    summary = f"{info['instance_type']}, {info['state']}, {len(vols)} volume(s)"
    if prot:
        info.update(live="protected", detail=f"Has protection tag {prot}")
    elif info["termination_protection"]:
        info.update(live="protected", detail="Termination protection is on")
    elif managed:
        info.update(live="managed", detail=f"Managed by {managed}; it would be replaced. Change the group instead. ({summary})")
    else:
        info.update(live="ready", detail=summary)
    return info


def instance_terminate(ec2: Any, instance_id: str, dry: bool, snapshot: bool, job_id: str,
                       log: Callable[[str, str, str], None], call: Callable) -> tuple[str, str, list[str]]:
    info = instance_inspect(ec2, instance_id)
    log("live-check", info["live"], info.get("detail", ""))
    if info["live"] == "gone":
        return "gone", info["detail"], []
    if info["live"] != "ready":
        return "blocked", info["detail"], []
    log("backup-config", "saved", json.dumps({k: info[k] for k in ("name", "instance_type", "state", "tags", "volumes")}, default=str))
    snaps: list[str] = []
    if snapshot and info["volumes"]:
        ok, detail, resp = call(ec2.create_snapshots, dry, want_resp=True,
                                InstanceSpecification={"InstanceId": instance_id, "ExcludeBootVolume": False},
                                Description=f"Backup before termination by aws-cleanup job {job_id}",
                                TagSpecifications=[{"ResourceType": "snapshot", "Tags": [
                                    {"Key": "aws-cleanup:source-instance", "Value": instance_id},
                                    {"Key": "aws-cleanup:job", "Value": job_id}]}],
                                CopyTagsFromSource="volume")
        if ok == "failed":
            log("snapshot", ok, detail)
            return "failed", f"Snapshot failed, instance kept: {detail}", []
        if not dry:
            snaps = [s["SnapshotId"] for s in resp.get("Snapshots", [])]
            log("snapshot", "started", ", ".join(snaps))
            try:
                ec2.get_waiter("snapshot_completed").wait(SnapshotIds=snaps, WaiterConfig={"Delay": 15, "MaxAttempts": 240})
            except Exception as exc:  # noqa: BLE001
                log("snapshot", "failed", str(exc))
                return "failed", f"Snapshots did not complete, instance kept: {exc}", snaps
            log("snapshot", "completed", ", ".join(snaps))
        else:
            log("snapshot", ok, detail)
    ok, detail = call(ec2.terminate_instances, dry, InstanceIds=[instance_id])
    log("terminate", ok, detail)
    if ok == "failed":
        return "failed", detail, snaps
    if dry:
        return "would-delete", "Dry run passed: permissions and state look good", []
    ec2.get_waiter("instance_terminated").wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 15, "MaxAttempts": 40})
    log("terminate", "completed", instance_id)
    return "deleted", "Instance terminated" + (f"; {len(snaps)} volume snapshot(s) kept" if snaps else ""), snaps


# ---------------------------------------------------------------- ECS services
def service_parts(arn: str, rid: str) -> tuple[str, str]:
    """arn:...:service/<cluster>/<name> (or old style service/<name> in the default cluster)."""
    tail = arn.split(":", 5)[-1] if arn.startswith("arn:") else ""
    parts = tail.split("/")
    if len(parts) >= 3:
        return parts[1], parts[2]
    return "default", rid


def service_inspect(ecs: Any, cluster: str, name: str) -> dict[str, Any]:
    try:
        resp = ecs.describe_services(cluster=cluster, services=[name], include=["TAGS"])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ClusterNotFoundException":
            return {"live": "gone", "detail": f"Cluster {cluster} no longer exists"}
        raise
    svcs = [s for s in resp.get("services", []) if s.get("status") != "INACTIVE"]
    if not svcs:
        return {"live": "gone", "detail": "Service no longer exists"}
    s = svcs[0]
    tags = {t["key"]: t["value"] for t in s.get("tags", [])}
    info: dict[str, Any] = {
        "name": name, "cluster": cluster, "state": s.get("status"), "tags": tags,
        "desired": s.get("desiredCount"), "running": s.get("runningCount"),
        "launch_type": s.get("launchType") or "capacity provider", "task_definition": s.get("taskDefinition", "").rsplit("/", 1)[-1],
    }
    try:
        td = ecs.describe_task_definition(taskDefinition=s["taskDefinition"])["taskDefinition"]
        info["size"] = f"{td.get('cpu', '?')} CPU units / {td.get('memory', '?')} MB"
    except Exception:  # noqa: BLE001
        info["size"] = ""
    prot = _protected(tags)
    summary = f"{info['running']}/{info['desired']} task(s) running, {info['launch_type']}" + (f", {info['size']}" if info["size"] else "")
    if prot:
        info.update(live="protected", detail=f"Has protection tag {prot}")
    elif s.get("status") == "DRAINING":
        info.update(live="busy", detail="Service is already being deleted")
    else:
        info.update(live="ready", detail=summary)
    return info


def service_delete(ecs: Any, cluster: str, name: str, dry: bool, log: Callable[[str, str, str], None]) -> tuple[str, str]:
    info = service_inspect(ecs, cluster, name)
    log("live-check", info["live"], info.get("detail", ""))
    if info["live"] == "gone":
        return "gone", info["detail"]
    if info["live"] != "ready":
        return "blocked", info["detail"]
    log("backup-config", "saved", json.dumps({k: info.get(k) for k in ("cluster", "name", "desired", "launch_type", "task_definition", "size", "tags")}, default=str))
    if dry:
        plan = f"scale {name} to 0 and delete it from cluster {cluster}"
        log("plan", "would-succeed", plan)
        return "would-delete", f"Plan: {plan}. ECS has no AWS dry run, so permissions are checked during the real run."
    try:
        ecs.update_service(cluster=cluster, service=name, desiredCount=0)
    except ClientError:
        pass
    ecs.delete_service(cluster=cluster, service=name, force=True)
    log("delete-service", "ok", name)
    ecs.get_waiter("services_inactive").wait(cluster=cluster, services=[name], WaiterConfig=WAIT)
    return "deleted", f"Service deleted (task definition {info['task_definition']} is kept)"
