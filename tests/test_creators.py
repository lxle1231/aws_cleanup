import json
from datetime import datetime, timedelta, timezone

from app.creators import CreatorScan, find_creator, lookup_targets
from app.links import console_url, enrich
from app.store import Store

T0 = datetime(2026, 11, 1, tzinfo=timezone.utc)


class FakeTrail:
    """Stands in for the CloudTrail client (moto does not implement LookupEvents)."""

    def __init__(self, events_by_value):
        self.events = events_by_value
        self.calls = 0

    def lookup_events(self, LookupAttributes, MaxResults=50, NextToken=None):
        self.calls += 1
        value = LookupAttributes[0]["AttributeValue"]
        evs = sorted(self.events.get(value, []), key=lambda e: e["EventTime"], reverse=True)
        start = int(NextToken or 0)
        page = evs[start:start + MaxResults]
        out = {"Events": page}
        if start + MaxResults < len(evs):
            out["NextToken"] = str(start + MaxResults)
        return out


def ev(name, user, days):
    return {"EventName": name, "Username": user, "EventTime": T0 + timedelta(days=days),
            "CloudTrailEvent": json.dumps({"userIdentity": {"arn": f"arn:aws:sts::1:assumed-role/R/{user}"}})}


def test_picks_create_event_even_past_first_page():
    noise = [ev("AttachVolume", "bot", d) for d in range(1, 80)]
    trail = FakeTrail({"vol-1": [ev("CreateVolume", "ivan@example.com", 0)] + noise})
    res = find_creator(trail, [("ResourceName", "vol-1")], lambda: None)
    assert res["status"] == "found" and res["user"] == "ivan@example.com" and res["event"] == "CreateVolume"


def test_falls_back_to_arn_then_earliest_then_unknown():
    arn = "arn:aws:lambda:us-east-1:1:function:fn"
    trail = FakeTrail({arn: [ev("UpdateFunctionCode20150331v2", "ann", 3), ev("GetFunction", "bob", 1)]})
    res = find_creator(trail, [("ResourceName", "fn"), ("ResourceName", arn)], lambda: None)
    assert res["status"] == "earliest" and res["user"] == "bob"
    assert find_creator(FakeTrail({}), [("ResourceName", "x")], lambda: None)["status"] == "unknown"


def test_access_keys_report_who_used_them():
    it = {"resource_arn": "AWS::IAM::AccessKey:ASIAXYZ", "resource_id": "ASIAXYZ", "region": "us-east-2"}
    key, region, attrs = lookup_targets(it)
    assert attrs == [("AccessKeyId", "ASIAXYZ")] and region == "us-east-2"
    res = find_creator(FakeTrail({"ASIAXYZ": [ev("DescribeInstances", "ivan", 2)]}), attrs, lambda: None)
    assert res == {"status": "used-by", "user": "ivan", "event": "DescribeInstances", "time": "2026-11-03T00:00:00Z"}
    assert lookup_targets({"resource_arn": "AWS::::Account:1", "resource_id": "1"}) is None
    assert lookup_targets({"resource_arn": "arn:aws:s3:::bucket", "resource_id": "bucket", "region": "eu-west-1"})[1] == "us-east-1"


def test_scan_caches_results(tmp_path):
    store = Store(tmp_path / "t.db")
    trail = FakeTrail({"sg-1": [ev("CreateSecurityGroup", "logan", 0)]})
    scan = CreatorScan(store, lambda region: trail)
    items = [{"resource_arn": "arn:aws:ec2:us-east-1:1:security-group/sg-1", "resource_id": "sg-1", "region": "us-east-1"}]
    scan.start(items)
    for _ in range(50):
        if not scan.status()["running"]:
            break
        import time
        time.sleep(0.05)
    assert store.creators()["us-east-1:sg-1"]["user"] == "logan"
    calls = trail.calls
    assert scan.start(items)["total"] == 0 and trail.calls == calls


def test_console_links():
    vol = {"resource_arn": "arn:aws:ec2:us-east-2:1:volume/vol-9", "resource_id": "vol-9", "region": "us-east-2",
           "account_id": "1", "fix": "delete-volume", "actionable": True}
    e = enrich(dict(vol))
    assert e["console_url"] == "https://us-east-2.console.aws.amazon.com/ec2/home?region=us-east-2#VolumeDetails:volumeId=vol-9"
    assert "ResourceName=vol-9" in e["cloudtrail_url"]
    assert e["manual"]["steps"] and "delete-volume" in e["manual"]["cli"]
    sg = {"resource_arn": "arn:aws:ec2:us-east-1:1:security-group/sg-1", "resource_id": "sg-1", "region": "us-east-1"}
    assert console_url(sg).endswith("#SecurityGroup:groupId=sg-1")
    eks = {"resource_arn": "arn:aws:eks:us-east-1:1:cluster/demo", "resource_id": "demo", "region": "us-east-1"}
    assert console_url(eks).endswith("#/clusters/demo")
