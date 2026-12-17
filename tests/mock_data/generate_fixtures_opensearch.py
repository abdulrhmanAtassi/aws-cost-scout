"""
Writes the OpenSearch inventory fixture (raw boto3 response shapes):

    tests/mock_data/opensearch_domains.json   DescribeDomains (+ tags), Serverless collections,
                                              account settings, Reserved Instances

    python tests/mock_data/generate_fixtures_opensearch.py

`_CreatedAt` is a mock-only field (DescribeDomains has no creation time); relative
times such as "-3d" are resolved when the collector loads the file, so the "new"
domain stays new. The CloudWatch data comes from scripts/make_mock_metrics_opensearch.py
(one scenario per rule).

Scenarios (expected kept rules in tests/test_pipeline_mock_opensearch.py):
  os-dev-sandbox   O1 idle (delete)                 os-search-prod  O2 + O3 (O5 generation as alternative)
  os-logs-prod     O6 tiering + O8 (2 nodes reserved) os-staging-app O4 remove masters + O5 gp2 + O5 generation
  os-orders-prod   O8 Reserved Instances            os-throttled    control: rejections guard O2; fully reserved
  os-new-domain    control: too new
  vectors-poc      O7 unused collection             product-search  control: busy
  serverless-ocu   O7 OCU floor (configured minimum 4, default 2)
"""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent / "opensearch_domains.json"
ACCT, REGION = "111122223333", "us-east-1"


def domain(name, itype, count, *, version="OpenSearch_2.11", volume=("gp3", 100), masters=None, azs=1,
           warm=None, tags=None, created="-400d"):
    vt, size = volume
    cc = {"InstanceType": itype, "InstanceCount": count, "DedicatedMasterEnabled": bool(masters),
          "ZoneAwarenessEnabled": azs > 1, "WarmEnabled": bool(warm), "ColdStorageOptions": {"Enabled": False}}
    if azs > 1:
        cc["ZoneAwarenessConfig"] = {"AvailabilityZoneCount": azs}
    if masters:
        cc["DedicatedMasterType"], cc["DedicatedMasterCount"] = masters
    if warm:
        cc["WarmType"], cc["WarmCount"] = warm
    ebs = {"EBSEnabled": True, "VolumeType": vt, "VolumeSize": size}
    if vt == "gp3":
        ebs.update({"Iops": 3000, "Throughput": 125})
    return {"DomainName": name, "DomainId": f"{ACCT}/{name}",
            "ARN": f"arn:aws:es:{REGION}:{ACCT}:domain/{name}", "Created": True, "Deleted": False,
            "Processing": False, "EngineVersion": version, "ClusterConfig": cc, "EBSOptions": ebs,
            "TagList": [{"Key": k, "Value": v} for k, v in (tags or {}).items()], "_CreatedAt": created}


def collection(name, cid, ctype, standby, tags, created_ms=1_735_689_600_000):
    return {"id": cid, "name": name, "type": ctype, "status": "ACTIVE",
            "arn": f"arn:aws:aoss:{REGION}:{ACCT}:collection/{cid}",
            "standbyReplicas": "ENABLED" if standby else "DISABLED", "createdDate": created_ms,
            "tags": [{"key": k, "value": v} for k, v in tags.items()]}


DOMAINS = [
    domain("os-dev-sandbox", "r5.large.search", 2, volume=("gp2", 50), tags={"env": "dev"}),
    domain("os-search-prod", "r5.2xlarge.search", 4, volume=("gp3", 500), azs=2,
           masters=("m6g.large.search", 3), tags={"env": "prod", "team": "search"}),
    domain("os-logs-prod", "r6g.2xlarge.search", 6, volume=("gp3", 2000), azs=3,
           masters=("m6g.large.search", 3), tags={"env": "prod", "workload": "logs"}),
    domain("os-staging-app", "m5.large.search", 2, version="Elasticsearch_7.10", volume=("gp2", 100),
           masters=("m5.large.search", 3), tags={"env": "staging"}),
    domain("os-orders-prod", "r6g.xlarge.search", 3, version="OpenSearch_2.13", volume=("gp3", 200), azs=3,
           tags={"env": "prod"}),
    domain("os-throttled", "r6g.large.search", 2, volume=("gp3", 100), azs=2, tags={"env": "prod"}),
    domain("os-new-domain", "r6g.large.search", 1, volume=("gp3", 20), tags={"env": "dev"}, created="-3d"),
]

DATA = {
    "DomainStatusList": DOMAINS,
    "Collections": [
        collection("vectors-poc", "vpoc1a2b3c4d5e6f7g8h", "VECTORSEARCH", True, {"env": "dev"}),
        collection("product-search", "psrch9i8h7g6f5e4d3c2", "SEARCH", True, {"env": "prod"}),
    ],
    "AccountSettings": {"capacityLimits": {"minIndexingCapacityInOCU": 2, "minSearchCapacityInOCU": 2,
                                           "maxIndexingCapacityInOCU": 20, "maxSearchCapacityInOCU": 20}},
    "ReservedInstances": [
        {"ReservationName": "logs-prod-ri", "ReservedInstanceId": "ri-logs-0001", "InstanceType": "r6g.2xlarge.search",
         "InstanceCount": 2, "State": "active", "PaymentOption": "NO_UPFRONT", "Duration": 31536000},
        {"ReservationName": "throttled-ri", "ReservedInstanceId": "ri-thr-0002", "InstanceType": "r6g.large.search",
         "InstanceCount": 2, "State": "active", "PaymentOption": "ALL_UPFRONT", "Duration": 31536000},
    ],
}


def main():
    OUT.write_text(json.dumps(DATA, indent=2), encoding="utf-8")
    print(f"wrote {len(DOMAINS)} domains, {len(DATA['Collections'])} collections -> {OUT}")


if __name__ == "__main__":
    main()
