from aws_cost_scout.collectors.rds import RDSCollector
from aws_cost_scout.collectors.dynamodb import DynamoDBCollector
from aws_cost_scout.collectors.cloudwatch import CloudWatchCollector

collectors = [RDSCollector(use_mock=True), DynamoDBCollector(use_mock=True)]

# Stage 1: inventory
resources, requests = [], []
for c in collectors:
    for res in c.collect():
        resources.append(res)
        requests += [(res.arn, spec) for spec in c.metric_specs(res)]

print(f"{len(resources)} resources, {len(requests)} metric requests")

# Stage 2: metrics
series = CloudWatchCollector(use_mock=True).collect(requests)

# Stage 3: look at what came back
for s in series:
    vals = s.values()
    print(f"{s.spec.dimensions[0][1]:<24} {s.spec.metric:<28} {s.spec.statistic:<8} "
          f"points={len(vals):<5} coverage={s.coverage:.2f} max={max(vals, default=None)}")

breakpoint()   # pauses here: inspect resources, requests, series