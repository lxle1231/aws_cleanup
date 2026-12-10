"""EKS and ECS cluster deletion.

EKS: delete every node group and Fargate profile, wait for them to go, then
delete the cluster. ECS: scale down and delete every service, stop remaining
tasks, deregister container instances, then delete the cluster.

Neither API supports DryRun, so a dry run inspects the cluster and reports the
plan without calling any delete API.
"""
from __future__ import annotations

import json
from typing import Any, Callable

from botocore.exceptions import ClientError

WAIT = {"Delay": 20, "MaxAttempts": 120}   # up to 40 minutes per step
PROTECT_TAGS = {"donotdelete", "do-not-delete", "do_not_delete", "protected", "aws-cleanup:keep", "keep"}


def _protected(tags: dict[str, str]) -> str:
    for k, v in (tags or {}).items():
        if k.lower() in PROTECT_TAGS and str(v).lower() not in ("false", "no", "0"):
            return k
    return ""


def _not_found(exc: Exception) -> bool:
    return isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") in (
        "ResourceNotFoundException", "ClusterNotFoundException")


# ---------------------------------------------------------------- EKS
def eks_inspect(eks: Any, name: str) -> dict[str, Any]:
    try:
        c = eks.describe_cluster(name=name)["cluster"]
    except ClientError as exc:
        if _not_found(exc):
            return {"live": "gone", "detail": "Cluster no longer exists"}
        raise
    ngs = eks.list_nodegroups(clusterName=name).get("nodegroups", [])
    fps = eks.list_fargate_profiles(clusterName=name).get("fargateProfileNames", [])
    info: dict[str, Any] = {
        "name": name, "state": c.get("status"), "version": c.get("version"), "tags": c.get("tags", {}),
        "nodegroups": ngs, "fargate_profiles": fps, "created_at": str(c.get("createdAt", "")),
    }
    parts = [f"{len(ngs)} node group(s)", f"{len(fps)} Fargate profile(s)"]
    prot = _protected(info["tags"])
    if prot:
        info.update(live="protected", detail=f"Has protection tag {prot}")
    elif c.get("status") in ("DELETING", "CREATING", "UPDATING"):
        info.update(live="busy", detail=f"Cluster is {c.get('status')}")
    else:
        info.update(live="ready", detail=f"EKS {c.get('version')}, {', '.join(parts)}")
    return info


def eks_delete(eks: Any, name: str, dry: bool, log: Callable[[str, str, str], None]) -> tuple[str, str]:
    info = eks_inspect(eks, name)
    log("live-check", info["live"], info.get("detail", ""))
    if info["live"] == "gone":
        return "gone", info["detail"]
    if info["live"] != "ready":
        return "blocked", info["detail"]
    backup = {"cluster": name, "nodegroups": {}, "fargate_profiles": info["fargate_profiles"]}
    for ng in info["nodegroups"]:
        d = eks.describe_nodegroup(clusterName=name, nodegroupName=ng)["nodegroup"]
        backup["nodegroups"][ng] = {k: d.get(k) for k in ("scalingConfig", "instanceTypes", "amiType", "capacityType", "diskSize", "subnets", "labels", "tags", "nodeRole")}
    log("backup-config", "saved", json.dumps(backup, default=str))
    plan = [f"delete node group {n}" for n in info["nodegroups"]] + \
           [f"delete Fargate profile {p}" for p in info["fargate_profiles"]] + [f"delete cluster {name}"]
    if dry:
        log("plan", "would-succeed", "; ".join(plan))
        return "would-delete", "Plan: " + "; ".join(plan) + ". EKS has no AWS dry run, so permissions are checked during the real run."

    for ng in info["nodegroups"]:
        eks.delete_nodegroup(clusterName=name, nodegroupName=ng)
        log("delete-nodegroup", "started", ng)
    for ng in info["nodegroups"]:
        eks.get_waiter("nodegroup_deleted").wait(clusterName=name, nodegroupName=ng, WaiterConfig=WAIT)
        log("delete-nodegroup", "ok", ng)
    # Fargate profiles must be deleted one at a time.
    for fp in info["fargate_profiles"]:
        eks.delete_fargate_profile(clusterName=name, fargateProfileName=fp)
        eks.get_waiter("fargate_profile_deleted").wait(clusterName=name, fargateProfileName=fp, WaiterConfig=WAIT)
        log("delete-fargate-profile", "ok", fp)
    eks.delete_cluster(name=name)
    log("delete-cluster", "started", name)
    eks.get_waiter("cluster_deleted").wait(name=name, WaiterConfig=WAIT)
    log("delete-cluster", "ok", name)
    return "deleted", f"Deleted {len(info['nodegroups'])} node group(s), {len(info['fargate_profiles'])} Fargate profile(s) and the cluster"


# ---------------------------------------------------------------- ECS
def _all(fn: Callable, key: str, **kw: Any) -> list:
    out, token = [], None
    while True:
        resp = fn(**kw, **({"nextToken": token} if token else {}))
        out += resp.get(key, [])
        token = resp.get("nextToken")
        if not token:
            return out


def ecs_inspect(ecs: Any, name: str) -> dict[str, Any]:
    resp = ecs.describe_clusters(clusters=[name], include=["TAGS"])
    cl = [c for c in resp.get("clusters", []) if c.get("status") != "INACTIVE"]
    if not cl:
        return {"live": "gone", "detail": "Cluster no longer exists"}
    c = cl[0]
    tags = {t["key"]: t["value"] for t in c.get("tags", [])}
    services = _all(ecs.list_services, "serviceArns", cluster=name)
    tasks = _all(ecs.list_tasks, "taskArns", cluster=name)
    instances = _all(ecs.list_container_instances, "containerInstanceArns", cluster=name)
    info: dict[str, Any] = {
        "name": name, "state": c.get("status"), "tags": tags,
        "services": [s.rsplit("/", 1)[-1] for s in services], "running_tasks": len(tasks),
        "container_instances": len(instances), "capacity_providers": c.get("capacityProviders", []),
    }
    prot = _protected(tags)
    if prot:
        info.update(live="protected", detail=f"Has protection tag {prot}")
    else:
        info.update(live="ready", detail=f"{len(services)} service(s), {len(tasks)} running task(s), {len(instances)} container instance(s)")
    return info


def ecs_delete(ecs: Any, name: str, dry: bool, log: Callable[[str, str, str], None]) -> tuple[str, str]:
    info = ecs_inspect(ecs, name)
    log("live-check", info["live"], info.get("detail", ""))
    if info["live"] == "gone":
        return "gone", info["detail"]
    if info["live"] != "ready":
        return "blocked", info["detail"]
    plan = [f"delete service {s}" for s in info["services"]]
    if info["running_tasks"]:
        plan.append(f"stop {info['running_tasks']} task(s)")
    if info["container_instances"]:
        plan.append(f"deregister {info['container_instances']} container instance(s)")
    plan.append(f"delete cluster {name}")
    log("backup-config", "saved", json.dumps(info, default=str))
    note = ""
    if info["capacity_providers"] or info["container_instances"]:
        note = " EC2 instances and Auto Scaling groups behind the cluster are not deleted; remove them separately."
    if dry:
        log("plan", "would-succeed", "; ".join(plan))
        return "would-delete", "Plan: " + "; ".join(plan) + ". ECS has no AWS dry run, so permissions are checked during the real run." + note

    arns = _all(ecs.list_services, "serviceArns", cluster=name)
    for arn in arns:
        try:
            ecs.update_service(cluster=name, service=arn, desiredCount=0)
        except ClientError:
            pass  # e.g. DAEMON services; force delete below still works
        ecs.delete_service(cluster=name, service=arn, force=True)
        log("delete-service", "ok", arn.rsplit("/", 1)[-1])
    for start in range(0, len(arns), 10):
        ecs.get_waiter("services_inactive").wait(cluster=name, services=arns[start:start + 10], WaiterConfig=WAIT)
    for t in _all(ecs.list_tasks, "taskArns", cluster=name):
        ecs.stop_task(cluster=name, task=t, reason="Cluster deleted by aws-cleanup")
        log("stop-task", "ok", t.rsplit("/", 1)[-1])
    for ci in _all(ecs.list_container_instances, "containerInstanceArns", cluster=name):
        ecs.deregister_container_instance(cluster=name, containerInstance=ci, force=True)
        log("deregister-instance", "ok", ci.rsplit("/", 1)[-1])
    ecs.delete_cluster(cluster=name)
    log("delete-cluster", "ok", name)
    return "deleted", f"Deleted {len(arns)} service(s) and the cluster.{note}"
