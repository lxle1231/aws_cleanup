# AWS Cleanup

A local web app for working through the weekly CloudOps AWS report. Import the
report spreadsheet, review cost savings and security findings in one place, and
clean up the resources you choose, safely.

## What it does

- **Import** the weekly `.xlsx` report (drag it onto the window). It reads the
  `Cost Optimization - all`, `Security Hub - all` and `GuardDuty - all` sheets.
  Each import is kept, and items that are new since the last import are marked **NEW**.
- **Review** an overview of savings and findings, then filterable, sortable tables
  for cost recommendations, open security groups, Security Hub and GuardDuty.
- **Check live** before anything changes: the app looks up each selected
  resource in AWS and shows whether it still exists, is attached, is protected, and so on.
- **Act** on two kinds of report items:
  - *Cost Optimization "Delete" recommendations for EBS volumes*: snapshot the
    volume, wait for the snapshot to complete, then delete the volume.
  - *Security Hub findings for security groups open to the internet*
    (EC2.13, EC2.14, EC2.18, EC2.19, EC2.53, EC2.54): remove the `0.0.0.0/0`
    and `::/0` inbound rules. Ports 80 and 443 are kept by default.
  - *EKS and ECS clusters* listed in the Security Hub findings: for EKS, delete
    every node group and Fargate profile, wait for them, then delete the cluster.
    For ECS, scale down and delete every service, stop remaining tasks,
    deregister container instances, then delete the cluster. EC2 instances and
    Auto Scaling groups behind an ECS cluster are not deleted.
  - *Cost rows that only recommend resizing* (Rightsize, MigrateToGraviton,
    Upgrade) for EC2 instances, ECS services and EBS volumes: the app checks
    them live (state, size, running tasks) and can terminate or delete them,
    but only after you tick a separate "I understand, include them anyway"
    box in the run dialog, which lists what the report actually recommended.
    Instances have their volumes snapshotted first; instances with
    termination protection or managed by an Auto Scaling group / EKS node
    group are skipped. An instance listed twice (Rightsize and Graviton) is
    handled once.
  Other Security Hub controls and GuardDuty findings are review only.
- **Created by**: every table has a *Created by* column, looked up from
  CloudTrail event history in the background after import (cached, so each
  resource is looked up once). CloudTrail only keeps 90 days of history, so:
  a plain name means the create event was found; a name with `*` is the
  earliest activity CloudTrail still has (the resource is older than 90 days);
  *Unknown* means no events at all in 90 days. For IAM access keys it shows
  who used the key.
- **Console links and manual steps**: each resource links to its page in the
  AWS console (↗) and to its CloudTrail history. For resources the app can
  delete or fix, the details panel lists step-by-step console instructions and
  the equivalent AWS CLI commands, so you can inspect and delete it yourself.
- **Cleanup history**: a page listing everything deleted or fixed, with when,
  who ran it, who created the resource, savings, backup snapshot and restore
  command. **Verify in AWS** (all or selected) checks that each deleted resource
  is really gone, or that a closed security group has not been reopened, and
  flags anything that came back.
- **Adjustable columns**: drag a column's right edge to resize it (double-click
  to reset), and use **Columns** to show or hide columns. Your layout is
  remembered in the browser.
- **Audit**: every dry run and change is logged with time, AWS identity,
  resource and result. Export it as CSV from the Activity log.

## Safety rails

- **Dry run is the default.** A dry run sends every request to AWS with
  `DryRun=true`, so AWS confirms permissions and state without changing anything.
- A real run needs you to type `DELETE`.
- **Only resources in the imported report** can be acted on. The server rejects anything else.
- The signed-in AWS account must match the account in the report.
- Each resource is checked again in AWS right before it is changed.
- Before a cluster is deleted, its node group and service configuration is saved in the activity log.
- Volumes are snapshotted first (tagged `aws-cleanup:source-volume`) and only
  deleted after the snapshot completes. If the snapshot fails, the volume is kept.
- Attached volumes are skipped. You can opt in to detaching them, and even then
  only from **stopped** instances.
- Resources tagged `DoNotDelete`, `do-not-delete`, `Protected`, `keep` or
  `aws-cleanup:keep` are never changed.
- **Mark keep** excludes a resource now and in future reports, with an optional note.
- Before removing security group rules, the exact rules are saved in the
  activity log with a ready-to-run `aws ec2 authorize-security-group-ingress`
  command to restore them.
- The server listens on `127.0.0.1` only and rejects requests from other sites.
- No AWS credentials are stored. The app uses your normal AWS sign-in
  (profiles, SSO or environment variables).

## Run it

Requires Python 3.9 or newer.

```bash
aws sso login --profile <your-profile>   # or however you normally sign in
./run.sh                                 # Windows: run.bat
```

The app opens at <http://127.0.0.1:8765>. Pick the AWS profile in the top bar
(or start with `./run.sh --profile <name>`). Options: `--port`, `--no-browser`.

App data (imported reports, keep decisions, activity log) is stored in
`~/.aws-cleanup/aws-cleanup.db`. Set `AWS_CLEANUP_HOME` to use another folder.

## AWS permissions needed

```
sts:GetCallerIdentity
ec2:DescribeVolumes, ec2:DescribeInstances, ec2:DescribeSnapshots
ec2:CreateSnapshot, ec2:CreateTags, ec2:DeleteVolume, ec2:DetachVolume
ec2:DescribeSecurityGroups, ec2:DescribeSecurityGroupRules
ec2:RevokeSecurityGroupIngress
cloudtrail:LookupEvents
eks:DescribeCluster, eks:ListNodegroups, eks:DescribeNodegroup, eks:ListFargateProfiles
eks:DeleteNodegroup, eks:DeleteFargateProfile, eks:DeleteCluster
ecs:DescribeClusters, ecs:ListServices, ecs:ListTasks, ecs:ListContainerInstances
ecs:UpdateService, ecs:DeleteService, ecs:DescribeServices, ecs:StopTask
ecs:DeregisterContainerInstance, ecs:DeleteCluster
```

EKS and ECS have no AWS dry run. A dry run of a cluster deletion shows the plan
(node groups, services and so on) but cannot confirm permissions.

A dry run tells you up front if any of these are missing.

## Develop

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

Tests run against a mocked AWS (moto) and generated reports. To also test a
real report, set `AWS_CLEANUP_SAMPLE=/path/to/report.xlsx`. Do not commit real
reports: this repository is public and they contain account data.
No real AWS calls are made.

Layout: `app/parser.py` reads the report, `app/aws.py` does live checks and
jobs, `app/clusters.py` handles EKS and ECS, `app/creators.py` does the
CloudTrail lookups, `app/links.py` builds console links and manual steps, `app/store.py` is the SQLite store, `app/server.py` is the API, and
`app/static/` is the UI (plain HTML, CSS and JavaScript, no build step).
