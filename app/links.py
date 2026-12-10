"""AWS console links and manual steps for report items."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote


def _con(region: str, service: str, frag: str, path: str = "home") -> str:
    return f"https://{region}.console.aws.amazon.com/{service}/{path}?region={region}#{frag}"


def console_url(it: dict[str, Any]) -> str:
    arn, rid, region = it.get("resource_arn", ""), it.get("resource_id", ""), it.get("region") or "us-east-1"
    rtype = it.get("resource_type", "")
    if it.get("fix") == "delete-volume" or rid.startswith("vol-"):
        return _con(region, "ec2", f"VolumeDetails:volumeId={rid}")
    if rid.startswith("sg-"):
        return _con(region, "ec2", f"SecurityGroup:groupId={rid}")
    if rid.startswith("i-"):
        return _con(region, "ec2", f"InstanceDetails:instanceId={rid}")
    if rid.startswith("eipalloc-"):
        return _con(region, "ec2", f"ElasticIpDetails:AllocationId={rid}")
    if rid.startswith("vpc-"):
        return _con(region, "vpcconsole", f"VpcDetails:VpcId={rid}")
    if rid.startswith("subnet-"):
        return _con(region, "vpcconsole", f"SubnetDetails:subnetId={rid}")
    if rid.startswith("vpn-"):
        return _con(region, "vpcconsole", f"VpnConnectionDetails:VpnConnectionId={rid}")
    if rid.startswith("tgw-"):
        return _con(region, "vpcconsole", f"TransitGatewayDetails:transitGatewayId={rid}")
    if rtype in ("Ec2Instance",):
        return _con(region, "ec2", f"InstanceDetails:instanceId={rid}")
    if not arn.startswith("arn:"):
        if arn.startswith("AWS::IAM::AccessKey"):
            return "https://us-east-1.console.aws.amazon.com/iam/home#/users"
        return ""
    service = arn.split(":")[2]
    tail = arn.split(":", 5)[-1]
    if service == "lambda":
        return f"https://{region}.console.aws.amazon.com/lambda/home?region={region}#/functions/{quote(rid)}"
    if service == "cloudformation":
        return _con(region, "cloudformation", f"/stacks/stackinfo?stackId={quote(arn, safe='')}")
    if service == "s3":
        return f"https://s3.console.aws.amazon.com/s3/buckets/{quote(rid)}"
    if service == "eks":
        parts = tail.split("/")
        if parts[0] == "cluster":
            return _con(region, "eks", f"/clusters/{parts[1]}")
        if parts[0] == "nodegroup" and len(parts) > 2:
            return _con(region, "eks", f"/clusters/{parts[1]}/nodegroups/{parts[2]}")
    if service == "ecr":
        return f"https://{region}.console.aws.amazon.com/ecr/repositories/private/{it.get('account_id')}/{rid}?region={region}"
    if service == "acm":
        return _con(region, "acm", f"/certificates/{rid}")
    if service == "ecs":
        parts = tail.split("/")
        if parts[0] == "cluster":
            return f"https://{region}.console.aws.amazon.com/ecs/v2/clusters/{parts[1]}?region={region}"
        if parts[0] == "service" and len(parts) > 2:
            return f"https://{region}.console.aws.amazon.com/ecs/v2/clusters/{parts[1]}/services/{parts[2]}?region={region}"
        if parts[0] == "task-definition":
            name, _, rev = parts[1].partition(":")
            return f"https://{region}.console.aws.amazon.com/ecs/v2/task-definitions/{name}/{rev}?region={region}"
    if service == "sns":
        return _con(region, "sns", f"/topic/{arn}", "v3/home")
    if service == "athena":
        return _con(region, "athena", f"/workgroups/details/{rid}")
    if service == "elasticache":
        return _con(region, "elasticache", f"/redis/{rid}")
    if service == "autoscaling":
        name = tail.split("autoScalingGroupName/")[-1]
        return _con(region, "ec2", f"AutoScalingGroupDetails:id={name}")
    if service == "elasticloadbalancing":
        return _con(region, "ec2", "TargetGroups:")
    if service == "route53":
        return f"https://us-east-1.console.aws.amazon.com/route53/v2/hostedzones#ListRecordSets/{rid}"
    if service == "apigateway":
        return _con(region, "apigateway", "/apis", "main")
    return ""


def cloudtrail_url(it: dict[str, Any]) -> str:
    rid = it.get("resource_id", "")
    if not rid or it.get("resource_arn", "").startswith("AWS::::Account"):
        return ""
    arn = it.get("resource_arn", "")
    region = "us-east-1" if arn.startswith("arn:aws:iam") or arn.startswith("arn:aws:s3") else (it.get("region") or "us-east-1")
    if rid.startswith(("AKIA", "ASIA")):
        return _con(region, "cloudtrailv2", f"/events?AccessKeyId={quote(rid)}")
    return _con(region, "cloudtrailv2", f"/events?ResourceName={quote(rid)}")


def manual_steps(it: dict[str, Any]) -> dict[str, Any] | None:
    """Step-by-step instructions for doing the app's fix by hand in the console, plus CLI."""
    rid, region = it["resource_id"], it["region"]
    acct = f"{it.get('account_name') or ''} ({it['account_id']})".strip()
    sign_in = f"Sign in to the AWS console for account {acct} and switch to region {region} (top right)."
    if it.get("fix") == "delete-volume":
        return {
            "title": "Find and delete this volume yourself",
            "steps": [
                sign_in,
                f"Open EC2, then Elastic Block Store > Volumes, and search for {rid}. The link above goes straight to it.",
                "Check it: Volume state should be Available (not In-use). Look at the Tags tab for a Name or owner, "
                "and the Monitoring tab to confirm there has been no read or write activity.",
                "If it is In-use, note the instance in Attached resources. Stop that instance first, then Actions > Detach volume.",
                "Actions > Create snapshot. Add a description such as 'Backup before deletion', then create it.",
                "Open Elastic Block Store > Snapshots and wait until the new snapshot's status is Completed.",
                "Back in Volumes, select the volume, Actions > Delete volume, and confirm.",
            ],
            "cli": "\n".join([
                f"aws ec2 describe-volumes --region {region} --volume-ids {rid}",
                f"SNAP=$(aws ec2 create-snapshot --region {region} --volume-id {rid} "
                f"--description 'Backup before deletion' --query SnapshotId --output text)",
                f"aws ec2 wait snapshot-completed --region {region} --snapshot-ids $SNAP",
                f"aws ec2 delete-volume --region {region} --volume-id {rid}",
            ]),
        }
    if it.get("fix") == "revoke-open-ingress":
        return {
            "title": "Find and close this security group yourself",
            "steps": [
                sign_in,
                f"Open EC2, then Network & Security > Security Groups, and search for {rid}. The link above goes straight to it.",
                "Open the Inbound rules tab. Look for rules whose Source is 0.0.0.0/0 or ::/0 (open to the whole internet).",
                "Before changing anything, note or screenshot those rules so you can put them back.",
                "Check what uses the group: the Network interfaces filter in EC2 (search the group ID) shows attached instances and load balancers.",
                "Edit inbound rules, delete the 0.0.0.0/0 and ::/0 rules (keep 80 and 443 if this serves a public website), "
                "or replace them with your office or VPN range, then Save rules.",
            ],
            "cli": "\n".join([
                f"aws ec2 describe-security-group-rules --region {region} --filters Name=group-id,Values={rid} "
                "--query \"SecurityGroupRules[?!IsEgress && (CidrIpv4=='0.0.0.0/0' || CidrIpv6=='::/0')]\"",
                f"aws ec2 revoke-security-group-ingress --region {region} --group-id {rid} --security-group-rule-ids <rule ids from above>",
            ]),
        }
    if it.get("fix") == "terminate-instance":
        return {
            "title": "Find and terminate this instance yourself",
            "steps": [
                sign_in,
                f"Open EC2 > Instances and search for {rid}. The link above goes straight to it.",
                "Check it: look at Instance state, the Tags tab for a Name or owner, and the Monitoring tab for CPU and network use. "
                "Make sure nobody still needs it. The report only recommends resizing it, not removing it.",
                "If it belongs to an Auto Scaling group (Details tab), change or delete the group instead; otherwise it is replaced.",
                "Storage tab: note the volumes. To keep their data, select each one and Actions > Create snapshot, and wait until Completed.",
                "Back in Instances, select it, Instance state > Terminate (delete) instance, and confirm. "
                "If termination protection is on, turn it off first under Actions > Instance settings.",
            ],
            "cli": "\n".join([
                f"aws ec2 describe-instances --region {region} --instance-ids {rid}",
                f"aws ec2 create-snapshots --region {region} --instance-specification InstanceId={rid} --description 'Backup before termination'",
                f"aws ec2 terminate-instances --region {region} --instance-ids {rid}",
            ]),
        }
    if it.get("fix") == "delete-ecs-service":
        arn = it.get("resource_arn", "")
        parts = arn.split(":", 5)[-1].split("/")
        cluster = parts[1] if len(parts) >= 3 else "default"
        return {
            "title": "Find and delete this ECS service yourself",
            "steps": [
                sign_in,
                f"Open Elastic Container Service > Clusters > {cluster} > Services and select {rid}. The link above goes straight to it.",
                "Check it: the Health and Tasks tabs show what is running, and the Tags tab may name an owner. "
                "The report only recommends giving it less CPU and memory, not removing it.",
                "Choose Delete service, tick Force delete, and type the confirmation text.",
                "Load balancers or target groups used by the service are not removed; check EC2 > Load Balancers afterwards.",
            ],
            "cli": "\n".join([
                f"aws ecs describe-services --region {region} --cluster {cluster} --services {rid}",
                f"aws ecs update-service --region {region} --cluster {cluster} --service {rid} --desired-count 0",
                f"aws ecs delete-service --region {region} --cluster {cluster} --service {rid} --force",
            ]),
        }
    if it.get("fix") == "delete-eks-cluster":
        return {
            "title": "Find and delete this EKS cluster yourself",
            "steps": [
                sign_in,
                f"Open Elastic Kubernetes Service > Clusters and select {rid}. The link above goes straight to it.",
                "Check it: the Overview tab shows status and version; the Resources tab shows what still runs on it. "
                "Make sure nobody still needs the workloads, and check the Tags tab for an owner.",
                "Compute tab: select each node group, Delete, type its name to confirm. Wait until every node group is gone (often 5 to 15 minutes).",
                "Compute tab: delete each Fargate profile the same way, one at a time.",
                "Back at the top of the cluster page, choose Delete cluster and type the cluster name to confirm.",
                "Load balancers or volumes created by Kubernetes (Services, PersistentVolumes) may remain; check EC2 > Load Balancers and Volumes afterwards.",
            ],
            "cli": "\n".join([
                f"aws eks list-nodegroups --region {region} --cluster-name {rid}",
                f"aws eks delete-nodegroup --region {region} --cluster-name {rid} --nodegroup-name <name>   # for each",
                f"aws eks wait nodegroup-deleted --region {region} --cluster-name {rid} --nodegroup-name <name>",
                f"aws eks list-fargate-profiles --region {region} --cluster-name {rid}",
                f"aws eks delete-fargate-profile --region {region} --cluster-name {rid} --fargate-profile-name <name>   # for each, one at a time",
                f"aws eks delete-cluster --region {region} --name {rid}",
            ]),
        }
    if it.get("fix") == "delete-ecs-cluster":
        return {
            "title": "Find and delete this ECS cluster yourself",
            "steps": [
                sign_in,
                f"Open Elastic Container Service > Clusters and select {rid}. The link above goes straight to it.",
                "Check it: the Services and Tasks tabs show what still runs. Check the Tags tab for an owner.",
                "Services tab: select each service, Delete service, tick Force delete, and confirm.",
                "Tasks tab: select any tasks still running and choose Stop.",
                "Infrastructure tab: deregister any container instances.",
                "Choose Delete cluster and type the confirmation text.",
                "EC2 instances or Auto Scaling groups that served the cluster are not removed; delete them in EC2 if they are no longer needed.",
            ],
            "cli": "\n".join([
                f"aws ecs list-services --region {region} --cluster {rid}",
                f"aws ecs delete-service --region {region} --cluster {rid} --service <name> --force   # for each",
                f"aws ecs list-tasks --region {region} --cluster {rid}",
                f"aws ecs stop-task --region {region} --cluster {rid} --task <task arn>   # for each",
                f"aws ecs delete-cluster --region {region} --cluster {rid}",
            ]),
        }
    return None


def enrich(it: dict[str, Any]) -> dict[str, Any]:
    it["console_url"] = console_url(it)
    it["cloudtrail_url"] = cloudtrail_url(it)
    it["manual"] = manual_steps(it) if it.get("actionable") else None
    return it
