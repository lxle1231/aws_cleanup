"""End-to-end API tests against a mocked AWS (moto). No real AWS calls."""
import io
import time
from pathlib import Path

import boto3
import openpyxl
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from app.aws import Aws
from app.server import create_app
from app.store import Store

H = {"X-AWS-Cleanup": "1"}
ACCOUNT = "123456789012"  # moto's default account


def make_report(rows_cost, rows_sh):
    wb = openpyxl.Workbook()
    wb.active.title = "Overview"
    wb.active.append(["Weekly AWS report: test"])
    wb.active.append(["Generated 2026-12-07 11:31 UTC for 1 accounts"])
    ws = wb.create_sheet("Cost Optimization - all")
    ws.append(["Cost Optimization Hub recommendations (verbose report)"]); ws.append(["n rows"]); ws.append([])
    ws.append(["Status", "FirstReported", "Account", "AccountName", "Region", "ActionType", "ResourceType", "Resource",
               "CurrentResource", "RecommendedResource", "EstimatedMonthlySavings", "EstimatedMonthlyCost", "Owner", "RecommendationId"])
    for r in rows_cost:
        ws.append(r)
    ws = wb.create_sheet("Security Hub - all")
    ws.append(["Security Hub findings"]); ws.append(["n rows"]); ws.append([])
    ws.append(["Account", "AccountName", "Region", "Severity", "Status", "Standard", "Resource", "Owner", "Title", "Description"])
    for r in rows_sh:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def cost_row(vol, region="us-east-1", account=ACCOUNT):
    return ["Existing", "2026-11-30", account, "sbx", region, "Delete", "EbsVolume",
            f"arn:aws:ec2:{region}:{account}:volume/{vol}", vol, "Create a snapshot and delete.", 4, 4, "owner_not_set", "r1"]


def sh_row(sg, control="EC2.19", region="us-east-1"):
    return [ACCOUNT, "sbx", region, "CRITICAL", "NOTIFIED", f"security-control/{control}",
            f"arn:aws:ec2:{region}:{ACCOUNT}:security-group/{sg}", "owner_not_set", "SG open", "desc"]


@pytest.fixture
def env(tmp_path):
    with mock_aws():
        ec2 = boto3.client("ec2", region_name="us-east-1")
        client = TestClient(create_app(store=Store(tmp_path / "t.db"), aws=Aws()), base_url="http://127.0.0.1")
        yield client, ec2


def upload(client, data):
    r = client.post("/api/reports", files={"file": ("r.xlsx", data)}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["id"]


def wait_job(client, job_id):
    for _ in range(100):
        j = client.get(f"/api/jobs/{job_id}").json()
        if j["state"] == "done":
            return j
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_requires_header_and_local_host(env):
    client, _ = env
    assert client.post("/api/reports/1/check", json={"ids": []}).status_code == 403
    evil = TestClient(client.app, base_url="http://evil.example")
    assert evil.get("/api/reports").status_code == 403


def test_dry_run_changes_nothing_then_real_run_snapshots_and_deletes(env):
    client, ec2 = env
    free = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    rid = upload(client, make_report([cost_row(free), cost_row("vol-00000000000000000")], []))
    items = client.get(f"/api/reports/{rid}/items").json()
    ids = [i["id"] for i in items]

    live = client.post(f"/api/reports/{rid}/check", json={"ids": ids}, headers=H).json()
    assert sorted(v["live"] for v in live.values()) == ["gone", "ready"]

    job = wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": True}, headers=H).json()["job_id"])
    assert sorted(i["status"] for i in job["items"]) == ["gone", "would-delete"]
    assert ec2.describe_volumes(VolumeIds=[free])["Volumes"]
    mine = lambda: ec2.describe_snapshots(Filters=[{"Name": "volume-id", "Values": [free]}])["Snapshots"]  # noqa: E731
    assert not mine()

    # A real run needs the confirmation word.
    r = client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": False}, headers=H)
    assert r.status_code == 400
    job = wait_job(client, client.post(f"/api/reports/{rid}/execute",
                                       json={"ids": ids, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    st = {i["resource_id"]: i["status"] for i in job["items"]}
    assert st[free] == "deleted"
    snaps = mine()
    assert len(snaps) == 1 and any(t["Key"] == "aws-cleanup:source-volume" for t in snaps[0]["Tags"])
    assert not ec2.describe_volumes(Filters=[{"Name": "volume-id", "Values": [free]}])["Volumes"]

    items = client.get(f"/api/reports/{rid}/items").json()
    assert {i["resource_id"]: i["app_state"] for i in items}[free] == "deleted"
    audit = client.get("/api/audit").json()
    assert any(a["action"] == "delete" and a["result"] == "ok" and not a["dry_run"] for a in audit)
    assert client.get("/api/audit.csv").text.startswith("ts,job_id")


def test_attached_protected_kept_and_wrong_account_are_never_deleted(env):
    client, ec2 = env
    inst = ec2.run_instances(ImageId="ami-12c6146b", MinCount=1, MaxCount=1, Placement={"AvailabilityZone": "us-east-1a"})["Instances"][0]["InstanceId"]
    att = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    ec2.attach_volume(VolumeId=att, InstanceId=inst, Device="/dev/sdf")
    prot = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8,
                             TagSpecifications=[{"ResourceType": "volume", "Tags": [{"Key": "DoNotDelete", "Value": "true"}]}])["VolumeId"]
    kept = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    other = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    rid = upload(client, make_report([cost_row(att), cost_row(prot), cost_row(kept), cost_row(other, account="999999999999")], []))
    items = {i["resource_id"]: i for i in client.get(f"/api/reports/{rid}/items").json()}
    client.post(f"/api/reports/{rid}/state", json={"ids": [items[kept]["id"]], "state": "kept"}, headers=H)

    ids = [i["id"] for i in items.values()]
    job = wait_job(client, client.post(f"/api/reports/{rid}/execute",
                                       json={"ids": ids, "dry_run": False, "confirm": "DELETE", "detach_stopped": True}, headers=H).json()["job_id"])
    st = {i["resource_id"]: i["status"] for i in job["items"]}
    assert st == {att: "blocked", prot: "blocked", kept: "blocked", other: "blocked"}
    remaining = {v["VolumeId"] for v in ec2.describe_volumes()["Volumes"]}
    assert {att, prot, kept, other} <= remaining


def test_only_report_items_can_be_acted_on(env):
    client, ec2 = env
    vol = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    rid = upload(client, make_report([cost_row("vol-0aaaaaaaaaaaaaaaa")], []))
    r = client.post(f"/api/reports/{rid}/execute", json={"ids": ["made-up-id", vol], "dry_run": False, "confirm": "DELETE"}, headers=H)
    assert r.status_code == 400
    assert ec2.describe_volumes(VolumeIds=[vol])["Volumes"]


def test_revoke_open_security_group_rules(env):
    client, ec2 = env
    vpc = ec2.describe_vpcs()["Vpcs"][0]["VpcId"]
    sg = ec2.create_security_group(GroupName="open", Description="d", VpcId=vpc)["GroupId"]
    ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=[
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
        {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
        {"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "IpRanges": [{"CidrIp": "10.0.0.0/8"}]},
    ])
    rid = upload(client, make_report([], [sh_row(sg, "EC2.19"), sh_row(sg, "EC2.13"), sh_row(sg, "Lambda.3")]))
    items = client.get(f"/api/reports/{rid}/items").json()
    fixable = [i["id"] for i in items if i["fix"] == "revoke-open-ingress"]
    assert len(fixable) == 2

    live = client.post(f"/api/reports/{rid}/check", json={"ids": fixable}, headers=H).json()
    assert all(v["live"] == "ready" and v["open_rules"] == ["tcp 22 from 0.0.0.0/0"] for v in live.values())

    job = wait_job(client, client.post(f"/api/reports/{rid}/execute",
                                       json={"ids": fixable, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    assert {i["status"] for i in job["items"]} == {"fixed"}
    rules = ec2.describe_security_group_rules(Filters=[{"Name": "group-id", "Values": [sg]}])["SecurityGroupRules"]
    ingress = sorted((r["FromPort"], r.get("CidrIpv4")) for r in rules if not r["IsEgress"])
    assert ingress == [(443, "0.0.0.0/0"), (5432, "10.0.0.0/8")]
    audit = client.get("/api/audit").json()
    backup = [a for a in audit if a["action"] == "backup-rules"]
    assert len(backup) == 1 and "authorize-security-group-ingress" in backup[0]["detail"]


def test_detaches_only_from_stopped_instances(env):
    client, ec2 = env
    inst = ec2.run_instances(ImageId="ami-12c6146b", MinCount=1, MaxCount=1, Placement={"AvailabilityZone": "us-east-1a"})["Instances"][0]["InstanceId"]
    vol = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    ec2.attach_volume(VolumeId=vol, InstanceId=inst, Device="/dev/sdf")
    ec2.stop_instances(InstanceIds=[inst])
    rid = upload(client, make_report([cost_row(vol)], []))
    ids = [i["id"] for i in client.get(f"/api/reports/{rid}/items").json()]
    # Without the option: blocked.
    job = wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    assert job["items"][0]["status"] == "blocked"
    job = wait_job(client, client.post(f"/api/reports/{rid}/execute",
                                       json={"ids": ids, "dry_run": False, "confirm": "DELETE", "detach_stopped": True}, headers=H).json()["job_id"])
    assert job["items"][0]["status"] == "deleted", job["items"][0]


def sh_cluster_row(arn, region="us-east-1"):
    return [ACCOUNT, "sbx", region, "HIGH", "NOTIFIED", "security-control/EKS.1", arn, "owner_not_set", "Cluster finding", "desc"]


def test_delete_eks_and_ecs_clusters(env):
    client, _ = env
    eks = boto3.client("eks", region_name="us-east-1")
    ecs = boto3.client("ecs", region_name="us-east-1")
    eks.create_cluster(name="demo", roleArn=f"arn:aws:iam::{ACCOUNT}:role/r", resourcesVpcConfig={"subnetIds": ["subnet-1"]})
    eks.create_nodegroup(clusterName="demo", nodegroupName="ng1", subnets=["subnet-1"], nodeRole=f"arn:aws:iam::{ACCOUNT}:role/n")
    eks.create_nodegroup(clusterName="demo", nodegroupName="ng2", subnets=["subnet-1"], nodeRole=f"arn:aws:iam::{ACCOUNT}:role/n")
    eks.create_cluster(name="keepme", roleArn=f"arn:aws:iam::{ACCOUNT}:role/r", resourcesVpcConfig={"subnetIds": ["subnet-1"]},
                       tags={"DoNotDelete": "true"})
    ecs.create_cluster(clusterName="apps")
    ecs.register_task_definition(family="web", containerDefinitions=[{"name": "c", "image": "nginx", "memory": 128}])
    ecs.create_service(cluster="apps", serviceName="web", taskDefinition="web", desiredCount=1)

    rid = upload(client, make_report([], [
        sh_cluster_row(f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/demo"),
        sh_cluster_row(f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/keepme"),
        sh_cluster_row(f"arn:aws:ecs:us-east-1:{ACCOUNT}:cluster/apps"),
    ]))
    items = client.get(f"/api/reports/{rid}/items").json()
    assert sorted(i["fix"] for i in items) == ["delete-ecs-cluster", "delete-eks-cluster", "delete-eks-cluster"]
    ids = [i["id"] for i in items]
    live = client.post(f"/api/reports/{rid}/check", json={"ids": ids}, headers=H).json()
    by_name = {i["resource_id"]: live[i["id"]] for i in items}
    assert by_name["demo"]["live"] == "ready" and sorted(by_name["demo"]["nodegroups"]) == ["ng1", "ng2"]
    assert by_name["keepme"]["live"] == "protected"
    assert by_name["apps"]["services"] == ["web"]

    dry = wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": True}, headers=H).json()["job_id"])
    assert {i["resource_id"]: i["status"] for i in dry["items"]} == {"demo": "would-delete", "keepme": "blocked", "apps": "would-delete"}
    assert eks.describe_cluster(name="demo")["cluster"]["name"] == "demo"

    job = wait_job(client, client.post(f"/api/reports/{rid}/execute",
                                       json={"ids": ids, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    st = {i["resource_id"]: i["status"] for i in job["items"]}
    assert st == {"demo": "deleted", "keepme": "blocked", "apps": "deleted"}, job["items"]
    assert eks.list_clusters()["clusters"] == ["keepme"]
    assert [c["status"] for c in ecs.describe_clusters(clusters=["apps"])["clusters"]] in ([], ["INACTIVE"])
    steps = [a["action"] for a in client.get("/api/audit").json() if a["resource"].endswith("cluster/demo") and not a["dry_run"]]
    assert steps.count("delete-nodegroup") >= 2 and "delete-cluster" in steps
    assert steps.index("delete-cluster") < min(i for i, s in enumerate(steps) if s == "delete-nodegroup")  # audit is newest first


def test_history_records_changes_and_verifies_them(env):
    client, ec2 = env
    vol = ec2.create_volume(AvailabilityZone="us-east-1a", Size=8)["VolumeId"]
    vpc = ec2.describe_vpcs()["Vpcs"][0]["VpcId"]
    sg = ec2.create_security_group(GroupName="open2", Description="d", VpcId=vpc)["GroupId"]
    ssh = [{"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]
    ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=ssh)
    rid = upload(client, make_report([cost_row(vol)], [sh_row(sg)]))
    ids = [i["id"] for i in client.get(f"/api/reports/{rid}/items").json()]

    # Dry runs are not history.
    wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": True}, headers=H).json()["job_id"])
    assert client.get("/api/history").json() == []

    wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    hist = {h["fix"]: h for h in client.get("/api/history").json()}
    assert set(hist) == {"delete-volume", "revoke-open-ingress"}
    assert hist["delete-volume"]["snapshot_id"].startswith("snap-") and hist["delete-volume"]["savings"] == 4
    assert "authorize-security-group-ingress" in hist["revoke-open-ingress"]["restore_command"]

    res = client.post("/api/history/verify", json={}, headers=H).json()
    assert {v["verify_status"] for v in res.values()} == {"verified"}

    # Someone re-opens the security group: verification flags it.
    ec2.authorize_security_group_ingress(GroupId=sg, IpPermissions=ssh)
    sg_id = str(hist["revoke-open-ingress"]["id"])
    res = client.post("/api/history/verify", json={"ids": [int(sg_id)]}, headers=H).json()
    assert res[sg_id]["verify_status"] == "still-exists"
    row = [h for h in client.get("/api/history").json() if h["fix"] == "revoke-open-ingress"][0]
    assert row["verify_status"] == "still-exists" and "22" in row["verify_detail"]


def cost_row_any(arn, rid, action, rtype, rec, region="us-east-1", savings=80, cost=140):
    return ["Existing", "2026-11-30", ACCOUNT, "sbx", region, action, rtype, arn, rid, rec, savings, cost, "owner_not_set", "r9"]


def test_resize_only_instances_and_services_need_extra_confirmation(env):
    client, ec2 = env
    def run(**kw):
        return ec2.run_instances(ImageId="ami-12c6146b", MinCount=1, MaxCount=1, Placement={"AvailabilityZone": "us-east-1a"}, **kw)["Instances"][0]["InstanceId"]
    inst = run()
    prot = run()
    ec2.modify_instance_attribute(InstanceId=prot, DisableApiTermination={"Value": True})
    asg = run(TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "aws:autoscaling:groupName", "Value": "web-asg"}]}])
    ecs = boto3.client("ecs", region_name="us-east-1")
    ecs.create_cluster(clusterName="testing")
    ecs.register_task_definition(family="web", containerDefinitions=[{"name": "c", "image": "nginx", "memory": 128}], cpu="256", memory="512")
    ecs.create_service(cluster="testing", serviceName="svc", taskDefinition="web", desiredCount=1)
    arn = lambda i: f"arn:aws:ec2:us-east-1:{ACCOUNT}:instance/{i}"  # noqa: E731
    rid = upload(client, make_report([
        cost_row_any(arn(inst), "m5.2xlarge", "Rightsize", "Ec2Instance", "x8i.large"),
        cost_row_any(arn(inst), "m5.2xlarge", "MigrateToGraviton", "Ec2Instance", "x8g.large"),
        cost_row_any(arn(prot), "t3.medium", "MigrateToGraviton", "Ec2Instance", "t4g.medium"),
        cost_row_any(arn(asg), "t3.medium", "Rightsize", "Ec2Instance", "t3.small"),
        cost_row_any(f"arn:aws:ecs:us-east-1:{ACCOUNT}:service/testing/svc", "4096 vCPU", "Rightsize", "EcsService", "512 vCPU"),
    ], []))
    items = client.get(f"/api/reports/{rid}/items").json()
    assert all(i["actionable"] and i["beyond_report"] for i in items)
    assert {i["fix"] for i in items} == {"terminate-instance", "delete-ecs-service"}
    ids = [i["id"] for i in items]

    live = client.post(f"/api/reports/{rid}/check", json={"ids": ids}, headers=H).json()
    by = {(i["resource_id"], i["action"]): live[i["id"]] for i in items}
    assert by[(inst, "Rightsize")]["live"] == "ready" and by[(inst, "Rightsize")]["state"] == "running"
    assert by[(prot, "MigrateToGraviton")]["live"] == "protected"
    assert by[(asg, "Rightsize")]["live"] == "managed"
    assert by[("svc", "Rightsize")]["live"] == "ready" and by[("svc", "Rightsize")]["desired"] == 1

    # Without the extra confirmation, nothing beyond the report is touched.
    job = wait_job(client, client.post(f"/api/reports/{rid}/execute", json={"ids": ids, "dry_run": False, "confirm": "DELETE"}, headers=H).json()["job_id"])
    assert {i["status"] for i in job["items"]} == {"blocked"}
    assert ec2.describe_instances(InstanceIds=[inst])["Reservations"][0]["Instances"][0]["State"]["Name"] == "running"

    job = wait_job(client, client.post(f"/api/reports/{rid}/execute", json={
        "ids": ids, "dry_run": False, "confirm": "DELETE", "allow_beyond_report": True}, headers=H).json()["job_id"])
    st = {}
    for i in job["items"]:
        st.setdefault(i["resource_id"], set()).add(i["status"])
    assert st == {inst: {"deleted"}, prot: {"blocked"}, asg: {"blocked"}, "svc": {"deleted"}}, job["items"]
    assert ec2.describe_instances(InstanceIds=[inst])["Reservations"][0]["Instances"][0]["State"]["Name"] == "terminated"
    assert ec2.describe_snapshots(Filters=[{"Name": "tag:aws-cleanup:source-instance", "Values": [inst]}])["Snapshots"]

    hist = client.get("/api/history").json()
    assert sorted(h["fix"] for h in hist) == ["delete-ecs-service", "terminate-instance"]  # one row per instance, not per finding
    inst_row = [h for h in hist if h["fix"] == "terminate-instance"][0]
    assert inst_row["savings"] == 140 and inst_row["snapshot_id"].startswith("snap-")
    res = client.post("/api/history/verify", json={}, headers=H).json()
    assert {v["verify_status"] for v in res.values()} == {"verified"}
