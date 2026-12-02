# aws-cost-scout: Data Foundations and Rule Catalog for Cost-Waste Detection on AWS Managed Databases

Scope: Amazon RDS, Amazon Aurora, Amazon DynamoDB, Amazon OpenSearch Service (managed domains and Serverless), Amazon DocumentDB. Access model: a single read-only IAM principal; no agents inside the databases. Research date: November 2026. Prices quoted are examples published on AWS pricing pages for US East (N. Virginia) at research time and must be re-read from the Price List API at run time.

How to read provenance labels used throughout this document:

- **[AWS]** — Official AWS documentation or an AWS-operated recommendation service (Compute Optimizer, Cost Optimization Hub, Trusted Advisor, Well-Architected). Thresholds labelled [AWS] are published by AWS.
- **[Convention]** — Industry practice from established open-source or FinOps tooling (Cloud Custodian, FinOps Foundation Framework) or a widely used heuristic that AWS does not publish as a numeric rule. Treat these as defaults that must be configurable.
- **[Academic]** — Peer-reviewed research supporting a method (for example percentile-based sizing, seasonality-aware anomaly detection). These papers study VMs and containers, not AWS database services; cite them for method, not for thresholds.
- **"Not stated in AWS docs"** — I could not find the claim in official documentation; the tool should not present it as an AWS fact.

Where two authoritative sources disagree (for example the 7-day Trusted Advisor idle window versus the 14-day Compute Optimizer window), both values are shown and the disagreement is called out explicitly.

---

## PART 1 — THE DATA

### 1. Data sources available through read-only access

Nine classes of data are reachable with read-only IAM permissions. The AWS managed policy `ReadOnlyAccess` covers the describe/list/get calls below, but the tool should ship a least-privilege policy listing only the actions it uses; the action names are given per source.

#### 1.1 CloudWatch Metrics (time series)

What it provides: all utilization and activity time series for the five services, in the namespaces `AWS/RDS` (RDS, Aurora), `AWS/DynamoDB`, `AWS/ES` (OpenSearch managed domains), `AWS/AOSS` (OpenSearch Serverless), and `AWS/DocDB` (DocumentDB). A metric is identified by namespace, name, and a set of dimensions; a data point has a timestamp, unit, and one or more statistics ([CloudWatch concepts](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html)).

APIs: `cloudwatch:ListMetrics` (discover which metric/dimension combinations exist; also a cheap way to detect resources that have emitted nothing), `cloudwatch:GetMetricData` (bulk retrieval, up to 500 metric queries and 100,800 data points per call, supports metric math expressions), and `cloudwatch:GetMetricStatistics` (one metric per call, max 1,440 data points per call) ([GetMetricData](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html), [GetMetricStatistics](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html)).

Retention and roll-up (this governs how far back any rule can look): data points with a period under 60 seconds are available for 3 hours; 1-minute data for 15 days; 5-minute data for 63 days; 1-hour data for 455 days (15 months). Data is rolled up as it ages, so a 1-minute point is still retrievable as part of a 5-minute aggregate after 15 days and as a 1-hour aggregate after 63 days ([CloudWatch concepts](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html)). `GetMetricStatistics` enforces matching period rules: for start times 3 hours to 15 days ago the period must be a multiple of 60 s, 15 to 63 days ago a multiple of 300 s, and beyond 63 days a multiple of 3,600 s ([GetMetricStatistics](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html)).

Statistics available: `SampleCount`, `Sum`, `Average`, `Minimum`, `Maximum`, percentiles `p0`–`p100` (not supported if any value is negative), plus trimmed mean (TM), interquartile mean (IQM), trimmed count/sum (TC/TS) and percentile rank (PR) ([Statistics definitions](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Statistics-definitions.html)). Percentile statistics require the raw samples to still be available; for most AWS-published database metrics, percentile queries are supported only when the service publishes raw samples (DynamoDB documents `Percentile` for `SuccessfulRequestLatency`, for example) ([DynamoDB metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)).

Cost and delay: metrics published by these services are "basic monitoring" and free to store; `GetMetricData` is billed at $0.01 per 1,000 metrics requested and is excluded from the 1 million free API requests per month, while `GetMetricStatistics` counts against that free allotment ([CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/), [Retrieve metric data](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-classic-getdata.html)). Practical consequence: use `GetMetricData` with batched queries for scanning hundreds of resources (fewer calls, metric math available) and `GetMetricStatistics` for small accounts where the free tier suffices. Most of these metrics are published at 1-minute resolution (RDS, DocumentDB, OpenSearch, DynamoDB consumed-capacity metrics) and a few at 5 minutes (DynamoDB provisioned-capacity metrics, Aurora/DocumentDB `VolumeRead/WriteIOPs`, RDS CPU credit metrics, OpenSearch EBS metrics); details are in the per-service catalog.

Nothing has to be enabled first for the service-published metrics. CloudWatch anomaly detection (a model that learns hourly, daily and weekly seasonality from up to two weeks of history) is optional and useful for seasonality-aware baselines, but it is configured per metric and is not required by the rule engine ([CloudWatch anomaly detection](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Anomaly_Detection.html)).

#### 1.2 Resource configuration (Describe/List APIs)

What it provides: the static (slowly changing) description of each resource: instance class, engine, storage type and size, capacity mode, node counts, serverless capacity ranges, backup settings, creation time, tags. This is the "provisioned" side of every utilization ratio and the input to every cost baseline.

APIs and permissions:

- RDS and Aurora: `rds:DescribeDBInstances`, `rds:DescribeDBClusters`, `rds:DescribeDBSnapshots`/`DescribeDBClusterSnapshots` (manual snapshot inventory), `rds:DescribeReservedDBInstances`, `rds:ListTagsForResource`. Key fields are enumerated in the [DBInstance](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html) and [DBCluster](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBCluster.html) data types.
- DynamoDB: `dynamodb:ListTables`, `dynamodb:DescribeTable`, `dynamodb:DescribeTimeToLive`, `dynamodb:DescribeContinuousBackups`, `dynamodb:ListBackups`, `dynamodb:DescribeTableReplicaAutoScaling`, `dynamodb:DescribeReservedCapacity`, `dynamodb:ListTagsOfResource` ([DescribeTable](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_DescribeTable.html), [DynamoDB read-level actions](https://docs.aws.amazon.com/online-register/latest/data-formats/amazondynamodb.html)). Auto scaling settings live in Application Auto Scaling: `application-autoscaling:DescribeScalableTargets` and `DescribeScalingPolicies` ([DynamoDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html)).
- OpenSearch managed domains: `es:ListDomainNames`, `es:DescribeDomain`/`DescribeDomains`, `es:DescribeReservedInstances`, `es:ListTags`; cost-relevant fields are in `ClusterConfig` (instance type/count, dedicated master settings, warm/cold options, zone awareness) and `EBSOptions` ([ClusterConfig](https://docs.aws.amazon.com/opensearch-service/latest/APIReference/API_ClusterConfig.html)).
- OpenSearch Serverless: `aoss:ListCollections`, `aoss:BatchGetCollection`, `aoss:GetAccountSettings` (returns `capacityLimits.maxIndexingCapacityInOCU` / `maxSearchCapacityInOCU`), and collection-group APIs for min/max OCU limits ([GetAccountSettings](https://docs.aws.amazon.com/opensearch-service/latest/ServerlessAPIReference/API_GetAccountSettings.html), [Collection group capacity limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html)).
- DocumentDB: `rds:DescribeDBClusters` and `rds:DescribeDBInstances` filtered to `engine=docdb` (DocumentDB shares the RDS control-plane API), `rds:DescribeDBClusterSnapshots`; fields include `StorageType` (`standard` | `iopt1`), `DBClusterMembers`, `BackupRetentionPeriod`, `ClusterCreateTime` ([DocumentDB DBCluster](https://docs.aws.amazon.com/documentdb/latest/developerguide/API_DBCluster.html)).

Limits: these calls are free, paginated (typically 100 records per page), and rate-limited per account; they return the current state only. History of configuration changes is not available from Describe calls; use CloudTrail (1.8) for change history. Describe calls are regional, so the collector must iterate every enabled Region.

#### 1.3 Billing and cost data

Cost Explorer API. `ce:GetCostAndUsage` returns cost and usage for a date range at `DAILY`, `MONTHLY` or `HOURLY` granularity, with metrics `BlendedCost`, `UnblendedCost`, `AmortizedCost`, `NetAmortizedCost`, `NetUnblendedCost`, `UsageQuantity`, `NormalizedUsageAmount`, grouped by dimensions such as `SERVICE`, `USAGE_TYPE`, `INSTANCE_TYPE`, `LINKED_ACCOUNT`, `PURCHASE_TYPE`, `RECORD_TYPE`, `REGION`, `TAG` or `COST_CATEGORY` ([GetCostAndUsage](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetCostAndUsage.html)). Each API request costs $0.01; hourly granularity is an opt-in paid feature ([Cost Explorer pricing](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/)). Cost Explorer must be enabled from the console by the management/payer account (there is no API to enable it); data appears about 24 hours after enabling, covers the trailing 13 months, and is refreshed at least once every 24 hours ([Enabling Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html)). Resource-level data is available only at daily granularity for the past 14 days, for the services the account owner has opted in ([Resource-level daily granularity](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-resource-daily.html), [Granular data](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-granular-data.html)); it is retrieved with `ce:GetCostAndUsageWithResources`. Important consequence for the tool: Cost Explorer gives reliable service- and usage-type-level actuals, but per-resource actuals for only 14 days; per-resource cost baselines must therefore usually be computed from configuration × price list (section 4.2).

Cost Explorer commitment recommendations. `ce:GetReservationPurchaseRecommendation` returns RI recommendations for RDS, OpenSearch (`ESInstanceDetails`) and DynamoDB reserved capacity (`DynamoDBCapacityDetails`), using a `SEVEN_DAYS`, `THIRTY_DAYS` or `SIXTY_DAYS` lookback and `ONE_YEAR` or `THREE_YEARS` terms, with `EstimatedMonthlySavingsAmount` and `EstimatedBreakEvenInMonths` ([GetReservationPurchaseRecommendation](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetReservationPurchaseRecommendation.html)). `ce:GetReservationUtilization` and `ce:GetReservationCoverage` provide existing-commitment utilization and coverage.

Cost and Usage Report (CUR) / Data Exports. The most detailed billing source: line items at hourly, daily or monthly granularity, delivered to an S3 bucket, with the first report arriving up to 24 hours after setup and updates up to three times a day ([What is CUR](https://docs.aws.amazon.com/cur/latest/userguide/what-is-cur.html)). CUR 2.0 has 125 columns; selecting `INCLUDE_RESOURCES` adds `line_item_resource_id`, which is what makes per-resource cost joins possible for the full history; reservation, savings-plan and `resource_tags` column groups are included ([CUR 2.0 data dictionary](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html), [Data Exports](https://docs.aws.amazon.com/cur/latest/userguide/what-is-data-exports.html)). Permissions: `s3:GetObject` on the export bucket plus `cur:DescribeReportDefinitions` / `bcm-data-exports:ListExports`. Limits: must be set up by the account owner beforehand; no retroactive data; the report itself is free but the S3 storage and any Athena queries are billed (the CUR page states no separate report charge).

Usage types for the five services are the join key between billing data and resources. DynamoDB publishes its codes, for example `ReadCapacityUnit-Hrs`, `WriteCapacityUnit-Hrs`, `ReadRequestUnits`, `WriteRequestUnits`, `TimedStorage-ByteHrs`, `IA-TimedStorage-ByteHrs`, `TimedPITRStorage-ByteHrs`, `TimedBackupStorage-ByteHrs`, `HeavyUsage:dynamodb.read/write` for reserved capacity, with a Region prefix ([DynamoDB billing codes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-understanding-billing.html)). The other services do not publish an equivalent code dictionary; the tool should discover their usage types empirically with `GetCostAndUsage` grouped by `USAGE_TYPE` and match them by pattern (for example strings containing `InstanceUsage`, `Multi-AZUsage`, `StorageUsage`, `PIOPS`, `StorageIOUsage`, `ServerlessV2Usage`, `BackupUsage`, `ExtendedSupport`). Mark these patterns as empirically derived, not AWS-documented.

#### 1.4 Pricing data

AWS Price List. Two interfaces: the Query API (`pricing:GetProducts`, `DescribeServices`, `GetAttributeValues`) returns SKU-level price records filtered with up to 50 `TERM_MATCH` filters and up to 100 results per page, and the Bulk API serves full JSON/CSV price files per service and Region ([Price List Query API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html), [GetProducts](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html)). Endpoints are only in `us-east-1`, `eu-central-1` and `ap-south-1`. The price list covers On-Demand and Reserved terms but not Savings Plans prices or negotiated (private) discounts ([Price List overview](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html)). Service codes: `AmazonRDS` (includes Aurora and DocumentDB-style attributes for RDS engines; DocumentDB is `AmazonDocDB`), `AmazonDynamoDB`, `AmazonES` (OpenSearch Service). Pricing attributes that the tool must filter on include `instanceType`, `databaseEngine`, `deploymentOption` (Single-AZ vs Multi-AZ), `location`, `volumeType`, `usagetype`, and `termType`. Rate limits and pricing for the API are not stated on the pages reviewed; the API is generally free to call.

Public pricing pages (for sanity checks, not for runtime): [RDS](https://aws.amazon.com/rds/pricing/), [Aurora](https://aws.amazon.com/rds/aurora/pricing/), [DynamoDB provisioned](https://aws.amazon.com/dynamodb/pricing/provisioned/) and [on-demand](https://aws.amazon.com/dynamodb/pricing/on-demand/), [OpenSearch](https://aws.amazon.com/opensearch-service/pricing/), [DocumentDB](https://aws.amazon.com/documentdb/pricing/), [Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/).

#### 1.5 Tags and cost allocation

`tag:GetResources` (Resource Groups Tagging API) lists tagged resources across services with `ResourceTypeFilters` such as `rds:db`, `rds:cluster`, `dynamodb:table`, `es:domain`, returning up to 100 resources per page with a pagination token valid for 15 minutes; it returns only resources that carry at least one tag ([GetResources](https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html)). Per-service `ListTagsForResource` / `ListTagsOfResource` / `ListTags` calls return tags for untagged-filter cases. Tags become usable in billing only after they are activated as cost allocation tags, which can take up to 24 hours ([Cost allocation tags](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/cost-alloc-tags.html)). Use in the tool: environment classification (`env=dev` lowers the bar for stop/schedule recommendations), ownership for the report, and exclusion lists (`cost-scout:ignore=true`).

#### 1.6 AWS services that already produce recommendations

These are read with API calls and are valuable both as inputs and as validation of the tool's own rules.

AWS Compute Optimizer. Covers RDS for MySQL, RDS for PostgreSQL and Aurora DB instances (not DynamoDB, OpenSearch or DocumentDB). It needs at least 30 hours of CloudWatch data in the past 14 days; the default lookback is 14 days, extendable to 32 or 93 days with paid enhanced infrastructure metrics ($0.0003360215 per resource-hour, roughly $0.25 per resource per month); it uses the maximum utilization within each 5-minute interval; metrics analysed are `CPUUtilization`, `os.swap.in`/`os.swap.out` (RDS, requires Performance Insights), `os.memory.outOfMemoryKillCount` (Aurora, requires Performance Insights), `VolumeReadBytes`/`VolumeWriteBytes`, `VolumeReadOps`/`VolumeWriteOps`, `NetworkIn`/`NetworkOut`, `NetworkThroughput`, `StorageNetworkThroughput`, `ReadIOPSEphemeralStorage`/`WriteIOPSEphemeralStorage`; findings are Under-provisioned, Over-provisioned or Optimized for instances and for storage; over-provisioned instance findings require Performance Insights to be enabled ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html), [Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html), [Enhanced infrastructure metrics](https://docs.aws.amazon.com/compute-optimizer/latest/ug/enhanced-infrastructure-metrics.html), [Compute Optimizer pricing](https://aws.amazon.com/compute-optimizer/pricing/)). Idle recommendations for Aurora/RDS require the instance to be not a read replica (or not in a Global Database secondary cluster) and to have no connections, low CPU and low read/write activity over the lookback; the numeric thresholds for "low" are not published ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)). Aurora I/O-Optimized recommendations require at least 14 days of cost data, no Parallel Query use, and no storage-configuration change in the last 30 days ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)). APIs: `compute-optimizer:GetRDSDatabaseRecommendations`, `GetIdleRecommendations`, `GetRDSDatabaseRecommendationProjectedMetrics`, `GetRecommendationSummaries`; the account must opt in. Recommendations refresh daily and can take up to 12 hours to generate.

AWS Cost Optimization Hub. Consolidates recommendations across accounts and Regions, with API operations (`cost-optimization-hub:ListRecommendations`, `GetRecommendation`, `ListRecommendationSummaries`). Supported database resources include RDS DB instances and DB instance storage, RDS Reserved Instances, Aurora DB cluster storage, DynamoDB tables, DynamoDB reserved capacity, DocumentDB clusters, and OpenSearch Reserved Instances; it aggregates and de-duplicates savings across related opportunities, and must be opted into ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)). Its savings definition is the reference the tool should adopt: the estimated monthly change in the bill over 730 hours (365 × 24 ÷ 12) had the action been implemented 730 hours ago, excluding time when the resource was not running, with other lookbacks normalized to 730 hours ([Estimated monthly savings](https://docs.aws.amazon.com/cost-management/latest/userguide/coh-estimated-monthly-savings.html)).

AWS Trusted Advisor. The only AWS source with a published numeric idle rule for databases: the check "Amazon RDS idle DB instances" (ID `Ti39halfu8`) flags yellow any active DB instance with no connection in the last 7 days and reports Region, DB instance name, Multi-AZ, instance type, storage provisioned (GB), days since last connection and estimated monthly savings (On-Demand) ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). Related checks (`c1z7kmr03n` RDS instances, `c1z7kmr04n` RDS storage, `c1z7kmr11n` RDS RIs, `c1z7kmr14n` OpenSearch RIs, `c1z7kmr15n` DynamoDB reserved capacity, `c1z7kmr17n` Aurora cluster storage) simply surface Cost Optimization Hub results. There is no DocumentDB check. Full checks and the Trusted Advisor API (`trustedadvisor:ListRecommendations`, `support:DescribeTrustedAdvisorCheckResult`) require Business Support or higher; Basic/Developer plans receive only service-quota and some security checks ([Trusted Advisor](https://docs.aws.amazon.com/awssupport/latest/user/trusted-advisor.html), [Trusted Advisor API](https://docs.aws.amazon.com/awssupport/latest/user/get-started-with-aws-trusted-advisor-api.html)). The analogous Redshift check uses "less than 5% cluster-wide average CPU utilization for 99% of the last 7 days", which is the closest AWS-published numeric low-CPU threshold for a database service ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)).

#### 1.7 Performance Insights and Enhanced Monitoring (RDS, Aurora, DocumentDB)

Performance Insights provides `DBLoad` in average active sessions, sampled every second, with the `Max vCPU` reference line determined by the instance's vCPU count; DB load persistently above Max vCPU with CPU as the dominant wait indicates CPU overload ([DB load](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.ActiveSessions.html), [Maximum CPU](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.MaxCPU.html)). It also exposes OS counters (`os.cpuUtilization.*`, `os.memory.*`, `os.swap.in/out`, `os.diskIO.*`, `os.network.rx/tx`) and engine counters (for example `db.SQL.Com_select`, `db.Users.Connections`, `db.User.numbackends`) via `pi:GetResourceMetrics`, `pi:DescribeDimensionKeys`, `pi:ListAvailableResourceMetrics` ([Performance Insights counters](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights_Counters.html), [Performance Insights API](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.API.html)). The free tier retains 7 days and 1 million API requests per month; paid retention is 1 to 24 months ([Performance Insights pricing](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.cost.html)). It must be enabled per instance (`PerformanceInsightsEnabled` in DescribeDBInstances), so the tool must treat it as optional enrichment. DocumentDB has its own Performance Insights with the same `DBLoad` concept ([DocumentDB Performance Insights concepts](https://docs.aws.amazon.com/documentdb/latest/developerguide/performance-insights-concepts.html)).

Enhanced Monitoring writes per-process OS metrics to the CloudWatch Logs group `RDSOSMetrics` at 1 to 60-second intervals, with a default 30-day log retention, billed at CloudWatch Logs rates; it reports CPU from the hypervisor's agent rather than the hypervisor view used by `CPUUtilization`, so values differ ([Enhanced Monitoring](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Monitoring.OS.html)). Requires `logs:FilterLogEvents`/`StartQuery`; optional.

#### 1.8 Commitments inventory and change history

Existing commitments: `rds:DescribeReservedDBInstances` returns `DBInstanceClass`, `DBInstanceCount`, `Duration`, `FixedPrice`, `UsagePrice`, `OfferingType`, `MultiAZ`, `ProductDescription`, `StartTime`, `State` ([DescribeReservedDBInstances](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DescribeReservedDBInstances.html)); `es:DescribeReservedInstances` returns `InstanceType`, `InstanceCount`, `Duration`, `FixedPrice`, `UsagePrice`, `PaymentOption`, `StartTime`, `State` ([OpenSearch DescribeReservedInstances](https://docs.aws.amazon.com/opensearch-service/latest/APIReference/API_DescribeReservedInstances.html)); `dynamodb:DescribeReservedCapacity` lists purchased DynamoDB reserved capacity ([DynamoDB read-level actions](https://docs.aws.amazon.com/online-register/latest/data-formats/amazondynamodb.html)); `savingsplans:DescribeSavingsPlans` lists Database Savings Plans, which cover RDS, Aurora, DocumentDB, OpenSearch and other database services on 1-year terms with up to 35% savings ([Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/)). These are needed to avoid recommending the deletion or downsizing of a resource whose cost is already covered by a commitment (the saving would be zero or negative until the commitment expires).

Change history: CloudTrail event history gives 90 days of management events free, queryable with `cloudtrail:LookupEvents` using one attribute filter per call ([CloudTrail event history](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html)). Use it to find when a resource was last modified (`ModifyDBInstance`, `UpdateTable`, `UpdateDomainConfig`), whether it was recently resized (suppress a recommendation for a resource changed in the last N days), and for the Aurora rule "no storage configuration change in the last 30 days".

#### 1.9 Summary of sources

| Source | Gives | API / permission | Must be enabled? | Retention / granularity / delay | Cost of use |
|---|---|---|---|---|---|
| CloudWatch Metrics | Utilization and activity time series | `cloudwatch:GetMetricData`, `GetMetricStatistics`, `ListMetrics` | No (service metrics are automatic) | 1-min data 15 d, 5-min 63 d, 1-h 455 d ([CloudWatch concepts](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html)) | `GetMetricData` $0.01 per 1,000 metrics; `GetMetricStatistics` in 1M free requests ([CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/)) |
| Describe/List APIs | Current configuration | `rds:Describe*`, `dynamodb:Describe*`, `es:Describe*`, `aoss:*Get*`, `application-autoscaling:Describe*` | No | Current state only, regional, paginated | Free |
| Cost Explorer API | Actual cost and usage, RI recommendations | `ce:GetCostAndUsage`, `GetCostAndUsageWithResources`, `GetReservationPurchaseRecommendation` | Yes, console only, by payer account | 13 months; daily/monthly (hourly paid); resource-level 14 d; ~24 h lag ([Enabling Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html)) | $0.01 per request ([Cost Explorer pricing](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/)) |
| CUR / Data Exports | Line-item billing with resource IDs | `s3:GetObject` on export bucket | Yes, by account owner | Hourly/daily/monthly; up to 3 updates/day; no backfill ([What is CUR](https://docs.aws.amazon.com/cur/latest/userguide/what-is-cur.html)) | S3 storage and query costs |
| Price List | Public On-Demand and RI prices | `pricing:GetProducts` | No | Current prices; endpoints in 3 Regions ([Price List Query API](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html)) | Free |
| Tags | Ownership, environment, exclusions | `tag:GetResources`, per-service list-tags | Cost allocation activation for billing use | Current; 100 per page ([GetResources](https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html)) | Free |
| Compute Optimizer | Rightsizing/idle findings for RDS and Aurora | `compute-optimizer:Get*` | Opt-in | 14 d default, 32/93 d paid; refreshed daily ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)) | Free; enhanced metrics ~$0.25 per resource-month |
| Cost Optimization Hub | Consolidated recommendations incl. DynamoDB, DocumentDB, OpenSearch RIs | `cost-optimization-hub:ListRecommendations` | Opt-in | Refreshed several times daily ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)) | Free |
| Trusted Advisor | RDS idle (7-day) check and COH mirrors | `trustedadvisor:*`, `support:*` | Business Support+ for cost checks | Refreshed on demand/daily ([Trusted Advisor](https://docs.aws.amazon.com/awssupport/latest/user/trusted-advisor.html)) | Support plan fee |
| Performance Insights | `DBLoad`, OS and engine counters | `pi:GetResourceMetrics` | Per instance | 7 d free, up to 24 months paid; 1-s samples ([Performance Insights pricing](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.cost.html)) | Free tier then per vCPU |
| Enhanced Monitoring | OS process metrics | `logs:FilterLogEvents` on `RDSOSMetrics` | Per instance | 30-day default log retention ([Enhanced Monitoring](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Monitoring.OS.html)) | CloudWatch Logs rates |
| Commitments | RIs, reserved capacity, Savings Plans | `rds:DescribeReservedDBInstances`, `es:DescribeReservedInstances`, `dynamodb:DescribeReservedCapacity`, `savingsplans:DescribeSavingsPlans` | No | Current | Free |
| CloudTrail | Last-modified evidence | `cloudtrail:LookupEvents` | No (90-day history is automatic) | 90 d; one attribute filter per call ([CloudTrail event history](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html)) | Free for event history |

### 2. Data catalog per service

Conventions used in the tables: "Gran." is the native publication interval; "Stat." lists the statistics AWS documents as meaningful for the metric (Average unless stated). Retention follows the CloudWatch roll-up schedule in section 1.1 for every metric unless noted. Units are those reported by CloudWatch.

#### 2.1 Amazon RDS (instance-based engines: MySQL, PostgreSQL, MariaDB, Oracle, SQL Server, Db2)

Configuration fields from `rds:DescribeDBInstances` ([DBInstance](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html)):

| Field | Meaning for cost analysis | Unit / type |
|---|---|---|
| `DBInstanceIdentifier`, `DBInstanceArn` | Join key for CloudWatch dimension `DBInstanceIdentifier`, tags, CUR `line_item_resource_id` | string |
| `DBInstanceClass` | Compute SKU; the primary price driver; Graviton classes end in `g` (for example `db.r6g.large`) | string |
| `Engine`, `EngineVersion`, `LicenseModel` | Price list attributes (`databaseEngine`, `licenseModel`); version drives Extended Support charges | string |
| `DBInstanceStatus` | `available`, `stopped`, `storage-optimization`, etc.; stopped instances emit no metrics | string |
| `AllocatedStorage`, `MaxAllocatedStorage` | Provisioned storage and storage-autoscaling ceiling; denominator for storage utilization | GiB |
| `StorageType`, `Iops`, `StorageThroughput` | `gp2`, `gp3`, `io1`, `io2`, `standard`; provisioned IOPS and MiB/s (gp3/io1/io2) | string, IOPS, MiB/s |
| `MultiAZ` | Standby doubles instance and storage billing (price list `deploymentOption=Multi-AZ`) | boolean |
| `ReadReplicaSourceDBInstanceIdentifier`, `ReadReplicaDBInstanceIdentifiers` | Replica topology; replicas cannot be stopped and have no "no connections" idle semantics | string / list |
| `DBClusterIdentifier` | Non-null for Aurora members and Multi-AZ DB clusters | string |
| `InstanceCreateTime` | Age; gate for "too new" handling | timestamp |
| `BackupRetentionPeriod` | Days of automated backups; backup storage beyond 100% of allocated storage is billed | days |
| `PerformanceInsightsEnabled`, `PerformanceInsightsRetentionPeriod`, `MonitoringInterval` | Whether PI/Enhanced Monitoring data exist (and their cost) | boolean, days, seconds |
| `EngineLifecycleSupport` | `open-source-rds-extended-support` vs `...-disabled`; Extended Support eligibility | string |
| `DeletionProtection`, `TagList`, `AvailabilityZone`, `PubliclyAccessible` | Safety flags, classification, public IPv4 charge | mixed |

Storage semantics needed by the rules ([RDS storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html)): gp2 delivers a baseline of 3 IOPS per GiB (minimum 100) and bursts to 3,000 IOPS for volumes under 1,000 GiB; gp3 delivers a 3,000 IOPS / 125 MiB/s baseline (12,000 IOPS / 500 MiB/s for MySQL, PostgreSQL, MariaDB and Db2 volumes of 400 GiB and larger), with extra IOPS and throughput purchasable; Provisioned IOPS (io1/io2) are billed whether used or not. Allocated storage can only be increased, never decreased, and at most four storage modifications are allowed in any 24-hour period ([Settings for DB instances](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.Settings.html)). A stopped instance is not billed for instance hours but continues to be billed for provisioned storage, provisioned IOPS, backup storage and public IPv4 addresses, restarts automatically after 7 days, and cannot be stopped if it has or is a read replica ([Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)). Extended Support is billed per vCPU-hour from the day after standard support ends, applies to Multi-AZ standbys, and is priced per ACU-hour for Serverless v2 ([Extended Support charges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html)).

CloudWatch metrics, namespace `AWS/RDS`, dimensions `DBInstanceIdentifier` (primary), `DatabaseClass`, `EngineName`, `SourceRegion`, and `DbInstanceIdentifier`+`VolumeName` for dedicated log volumes ([RDS dimensions](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/dimensions.html), [RDS instance metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html)):

| Metric | Meaning | Unit | Gran. | Stat. |
|---|---|---|---|---|
| `CPUUtilization` | Percentage of CPU used (hypervisor view) | Percent | 1 min | Average, Maximum, Minimum |
| `DatabaseConnections` | Client sessions connected | Count | 1 min | Average, Maximum, Sum (use Max for "any activity") |
| `FreeableMemory` | Available RAM (`MemAvailable`), includes reclaimable cache | Bytes | 1 min | Average, Minimum |
| `FreeStorageSpace` | Free space on the data volume | Bytes | 1 min | Minimum, Average |
| `ReadIOPS`, `WriteIOPS` | Disk I/O operations per second | Count/Second | 1 min | Average, Maximum |
| `ReadThroughput`, `WriteThroughput` | Disk bytes per second | Bytes/Second | 1 min | Average, Maximum |
| `ReadLatency`, `WriteLatency` | Time per I/O operation | Seconds | 1 min | Average, p99 (if samples available) |
| `DiskQueueDepth` | Outstanding I/O requests | Count | 1 min | Average, Maximum |
| `NetworkReceiveThroughput`, `NetworkTransmitThroughput` | Client network bytes per second | Bytes/Second | 1 min | Average, Maximum |
| `BurstBalance` | gp2 I/O credit balance (volumes under 1,000 GiB) | Percent | 1 min | Minimum |
| `EBSIOBalance%`, `EBSByteBalance%` | I/O and throughput credit balance on Nitro instances; Sum not applicable | Percent | 1 min | Minimum |
| `CPUCreditUsage`, `CPUCreditBalance` | Burstable (`db.t2/t3/t4g`) credit accounting; published at 5-minute intervals only | Credits | 5 min | Average, Minimum |
| `SwapUsage` | Swap in use | Bytes | 1 min | Maximum |
| `BinLogDiskUsage`, `TransactionLogsDiskUsage`, `OldestReplicationSlotLag` | Engine log footprint (MySQL/PostgreSQL) | Bytes | 1 min | Maximum |
| `ReplicaLag` | Replica lag (read replicas) | Seconds | 1 min | Maximum |
| `DBLoad`, `DBLoadCPU`, `DBLoadNonCPU` | Average active sessions; only when Performance Insights is enabled | Count (AAS) | 1 min | Average, Maximum |

Cost fields: from Cost Explorer or CUR, filter `SERVICE = Amazon Relational Database Service` and group by `USAGE_TYPE`; RDS usage-type strings contain the instance class and distinguish Single-AZ (`InstanceUsage:`), Multi-AZ (`Multi-AZUsage:`), storage (`StorageUsage`, `GP3-Storage`), provisioned IOPS (`PIOPS`), backup (`ChargedBackupUsage`) and Extended Support (`ExtendedSupport`) components. These strings are observed in billing exports rather than published in a dictionary; the tool should treat them as pattern matches and fall back to the `INSTANCE_TYPE` and `PURCHASE_TYPE` group-bys documented for [GetCostAndUsage](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetCostAndUsage.html).

#### 2.2 Amazon Aurora (MySQL- and PostgreSQL-compatible; provisioned and Serverless v2)

Configuration from `rds:DescribeDBClusters` ([DBCluster](https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBCluster.html)) and `rds:DescribeDBInstances` for members:

| Field | Meaning for cost analysis | Unit / type |
|---|---|---|
| `DBClusterIdentifier`, `DBClusterArn` | Join key for CloudWatch dimension `DBClusterIdentifier` and cluster-level billing | string |
| `Engine`, `EngineVersion`, `EngineMode` | `aurora-mysql` / `aurora-postgresql`; `provisioned` (includes Serverless v2 instances) | string |
| `StorageType`, `IOOptimizedNextAllowedModificationTime` | `aurora` (Standard, pays per I/O) vs `aurora-iopt1` (I/O-Optimized); next allowed switch date | string, timestamp |
| `ServerlessV2ScalingConfiguration.MinCapacity/MaxCapacity/SecondsUntilAutoPause` | ACU range and auto-pause delay (min 0 ACU enables pause) | ACU, seconds |
| `DBClusterMembers[]` (`DBInstanceIdentifier`, `IsClusterWriter`, `PromotionTier`) | Writer vs readers; tier 0–1 readers share the writer's pause/resume behaviour | list |
| `BackupRetentionPeriod`, `BacktrackWindow` | Backup and backtrack cost drivers | days, seconds |
| `GlobalClusterIdentifier`, `ReplicationSourceIdentifier` | Global Database membership (secondary clusters excluded from idle logic) | string |
| `ClusterCreateTime`, `Status`, `DeletionProtection`, `TagList`, `EngineLifecycleSupport` | Age, state, safety, classification, Extended Support | mixed |
| Member instance `DBInstanceClass` | `db.serverless` for Serverless v2, otherwise a provisioned class | string |

Storage configuration semantics ([Aurora storage](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html), [Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/)): Aurora Standard bills storage per GB-month plus I/O requests per million; I/O-Optimized removes I/O charges but prices storage and instances higher (example US East prices: Standard $0.10 per GB-month and $0.20 per million I/Os, I/O-Optimized $0.225 per GB-month and about 30% higher instance rates; Serverless v2 $0.12 vs $0.156 per ACU-hour). AWS states I/O-Optimized is cost-effective when I/O charges exceed 25% of total Aurora spend, and that a cluster can be switched to I/O-Optimized once every 30 days and back to Standard at any time. Backup storage up to 100% of total cluster storage is free. A stopped cluster is still billed for storage and backups and restarts automatically after 7 days ([Stopping and starting an Aurora cluster](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-cluster-stop-start.html)). Serverless v2 capacity is billed on `ServerlessDatabaseCapacity`; one ACU is roughly 2 GiB of memory with proportional CPU and network; with a minimum of 0 ACU the instance pauses after the configured inactivity period (default 300 s, range 300–86,400 s) when it has no user connections, and is billed nothing for capacity while paused ([Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html), [Automatic pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)).

CloudWatch metrics, namespace `AWS/RDS`, dimensions `DBClusterIdentifier`, `DBClusterIdentifier`+`Role` (`WRITER`/`READER`), `DBInstanceIdentifier`, `EngineName`, `DatabaseClass` ([Aurora metrics](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html)):

| Metric | Level | Meaning | Unit | Gran. | Stat. |
|---|---|---|---|---|---|
| `VolumeBytesUsed` | Cluster | Storage volume used; the quantity billed as storage | Bytes | 5 min | Average/Maximum |
| `VolumeReadIOPs`, `VolumeWriteIOPs` | Cluster | Billed read/write I/O operations, reported as a count per 5-minute interval (divide by 300 for per-second) | Count | 5 min | Sum (per interval) |
| `AuroraVolumeBytesLeftTotal` | Cluster | Remaining headroom to the volume limit | Bytes | 5 min | Minimum |
| `TotalBackupStorageBilled`, `BackupRetentionPeriodStorageUsed`, `SnapshotStorageUsed` | Cluster | Billed backup storage and its components | Bytes | 5 min | Maximum |
| `BacktrackChangeRecordsStored` | Cluster | Backtrack footprint | Count | 5 min | Maximum |
| `ServerlessDatabaseCapacity` | Instance (and cluster average) | Current ACUs; billing quantity for Serverless v2 | Count (ACU) | 1 min | Average, Maximum, Minimum |
| `ACUUtilization` | Instance | `ServerlessDatabaseCapacity` ÷ configured maximum ACU; values near 100 mean the ceiling binds | Percent | 1 min | Average, Maximum |
| `CPUUtilization`, `DatabaseConnections`, `FreeableMemory`, `SwapUsage` | Instance | Same semantics as RDS | Percent, Count, Bytes | 1 min | see RDS |
| `BufferCacheHitRatio` | Instance | Share of reads served from the buffer cache | Percent | 1 min | Average, Minimum |
| `AuroraReplicaLag`, `AuroraReplicaLagMaximum` | Instance / cluster | Replica lag | Milliseconds | 1 min | Maximum |
| `NetworkThroughput`, `StorageNetworkThroughput` | Instance | Client and storage-layer network bytes/s (Compute Optimizer inputs) | Bytes/Second | 1 min | Average, Maximum |
| `ReadIOPS`, `WriteIOPS`, `ReadLatency`, `WriteLatency` | Instance | Instance-level I/O (not the billed quantity) | Count/Second, Seconds | 1 min | Average |
| `Queries`, `SelectThroughput`, `DMLThroughput`, `CommitThroughput` | Instance | Query activity per second (Aurora MySQL/PostgreSQL) | Count/Second | 1 min | Sum, Average |
| `FreeLocalStorage` | Instance | Local temp storage left | Bytes | 1 min | Minimum |

Cost fields: Aurora line items are reported under the RDS service with usage types that distinguish instance hours (per class), `ServerlessV2Usage` (ACU-hours), `StorageUsage` and `StorageIOUsage` (I/O requests), and `BackupUsage`; the I/O-Optimized variants carry an `IO-Optimized` suffix in observed billing data. As with RDS these strings are observed rather than published; confirm them per account from `GetCostAndUsage` grouped by `USAGE_TYPE`.

#### 2.3 Amazon DynamoDB

Configuration from `dynamodb:DescribeTable` and related calls ([DescribeTable](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_DescribeTable.html), [Reserved capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/reserved-capacity.html)):

| Field | Meaning for cost analysis | Unit / type |
|---|---|---|
| `TableName`, `TableArn`, `TableId` | Join key for CloudWatch dimension `TableName`; ARN for tags and CUR | string |
| `BillingModeSummary.BillingMode` | `PROVISIONED` or `PAY_PER_REQUEST` (on-demand); `LastUpdateToPayPerRequestDateTime` | string, timestamp |
| `ProvisionedThroughput.ReadCapacityUnits/WriteCapacityUnits`, `NumberOfDecreasesToday`, `LastIncrease/DecreaseDateTime` | Provisioned capacity and change history | RCU, WCU |
| `OnDemandThroughput.MaxReadRequestUnits/MaxWriteRequestUnits` | Optional on-demand ceilings | RRU, WRU |
| `TableSizeBytes`, `ItemCount` | Storage billed (updated roughly every six hours) | Bytes, Count |
| `TableClassSummary.TableClass` | `STANDARD` or `STANDARD_INFREQUENT_ACCESS` | string |
| `GlobalSecondaryIndexes[]` (`IndexName`, `IndexSizeBytes`, `ItemCount`, `ProvisionedThroughput`, `Projection`, `IndexStatus`) | Each GSI has its own capacity and storage cost | mixed |
| `LocalSecondaryIndexes[]` | Share table capacity; add storage | mixed |
| `StreamSpecification`, `Replicas[]`, `GlobalTableVersion` | Streams and global-table replicas add replicated-write and storage costs | mixed |
| `CreationDateTime` | Age gate | timestamp |
| `DeletionProtectionEnabled`, `WarmThroughput` | Safety; pre-warmed on-demand capacity | mixed |
| `DescribeTimeToLive.TimeToLiveStatus` | Whether expiring data is being purged for free | string |
| `DescribeContinuousBackups.PointInTimeRecoveryStatus` | PITR enabled (billed per GB-month) | string |
| `ListBackups` | On-demand backups (billed per GB-month) | list |
| Application Auto Scaling `ScalableTarget` (`MinCapacity`, `MaxCapacity`) and `TargetTrackingScalingPolicyConfiguration.TargetValue` | Auto scaling floor/ceiling and target utilization (20–90%) | units, percent |
| `DescribeReservedCapacity` | Purchased reserved RCU/WCU (provisioned Standard-class tables only; 100-unit allocations) | units |

CloudWatch metrics, namespace `AWS/DynamoDB`, dimensions `TableName`, `GlobalSecondaryIndexName`, `Operation`, `ReceivingRegion`, `StreamLabel` ([DynamoDB metrics and dimensions](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)):

| Metric | Meaning | Unit | Gran. | Stat. |
|---|---|---|---|---|
| `ConsumedReadCapacityUnits`, `ConsumedWriteCapacityUnits` | Capacity units consumed in the period (table or GSI); `Sum` ÷ seconds in period = average units per second; `SampleCount` is emitted even with zero traffic | Count | 1 min | Sum (most useful), Average, Minimum, Maximum, SampleCount |
| `ProvisionedReadCapacityUnits`, `ProvisionedWriteCapacityUnits` | Provisioned capacity (provisioned mode only) | Count | 5 min | Average, Minimum, Maximum |
| `ReadThrottleEvents`, `WriteThrottleEvents` | Requests exceeding provisioned capacity (per event; a batch of 10 counts 10) | Count | 1 min | Sum, SampleCount |
| `ThrottledRequests` | Requests with at least one throttled event | Count | 1 min | Sum, SampleCount |
| `SuccessfulRequestLatency` | Service-side latency; `SampleCount` = number of successful requests | Milliseconds | 1 min | Average, Maximum, Minimum, Sum, Percentile, SampleCount |
| `ReturnedItemCount` | Items returned by `Query`/`Scan` | Count | 1 min | Sum, Average, Max |
| `TimeToLiveDeletedItemCount` | Items expired by TTL | Count | 1 min | Sum |
| `ReplicationLatency` | Global table replication delay (`ReceivingRegion`) | Milliseconds | 1 min | Average, Maximum |
| `AccountProvisionedReadCapacityUtilization`, `AccountProvisionedWriteCapacityUtilization`, `MaxProvisionedTableReadCapacityUtilization`, `MaxProvisionedTableWriteCapacityUtilization` | Account-level utilization of provisioned quotas | Percent | 1 min | Maximum |
| `OnlineIndexPercentageProgress`, `OnlineIndexConsumedWriteCapacity` | GSI backfill state (exclude periods from analysis) | Percent, Count | 1 min | Average |

Pricing semantics that the rules rely on ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html), [Table capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html), [Table class](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableClass.html), [Provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/), [On-demand pricing](https://aws.amazon.com/dynamodb/pricing/on-demand/)): example US East prices are $0.00065 per WCU-hour and $0.00013 per RCU-hour (Standard-IA $0.00081 / $0.00016), $0.625 per million WRU and $0.125 per million RRU on-demand (Standard-IA $0.78 / $0.155), storage $0.25 per GB-month Standard and $0.10 Standard-IA with the first 25 GB free, PITR $0.20 per GB-month, on-demand backups $0.10 per GB-month. Mode switches provisioned ↔ on-demand are allowed up to four times per 24 hours; table class changes twice per 30 days. Standard-IA storage is about 60% cheaper and its throughput about 25% dearer, so AWS advises it when storage is roughly 50% or more of a table's cost. Auto scaling supports target utilization 20–90%, scales out after two consecutive minutes above target and scales in after 15 consecutive data points below target ([DynamoDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html)).

Cost fields: the documented usage-type codes (section 1.3) map one-to-one onto these cost components: `ReadCapacityUnit-Hrs`/`WriteCapacityUnit-Hrs` (provisioned), `ReadRequestUnits`/`WriteRequestUnits` (on-demand), `IA-` prefixed variants, `TimedStorage-ByteHrs`, `TimedPITRStorage-ByteHrs`, `TimedBackupStorage-ByteHrs`, `ReplWriteCapacityUnit-Hrs`/`ReplWriteRequestUnits` (global tables), `Streams-RequestsCount`, `HeavyUsage:dynamodb.read/write` (reserved capacity) ([DynamoDB billing codes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-understanding-billing.html)).

#### 2.4 Amazon OpenSearch Service (managed domains and Serverless)

Configuration from `es:DescribeDomain` ([ClusterConfig](https://docs.aws.amazon.com/opensearch-service/latest/APIReference/API_ClusterConfig.html), [Dedicated master nodes](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-dedicatedmasternodes.html)):

| Field | Meaning for cost analysis | Unit / type |
|---|---|---|
| `DomainName`, `ARN`, `DomainId` | Join keys (`DomainName` and `ClientId` = account ID are the CloudWatch dimensions) | string |
| `ClusterConfig.InstanceType`, `InstanceCount` | Data node SKU and count (the largest cost component) | string, count |
| `ClusterConfig.DedicatedMasterEnabled/Type/Count` | Dedicated masters (3 recommended, billed per hour, no data) | mixed |
| `ClusterConfig.WarmEnabled/WarmType/WarmCount`, `ColdStorageOptions.Enabled` | UltraWarm and cold tiers | mixed |
| `ClusterConfig.ZoneAwarenessEnabled/ZoneAwarenessConfig.AvailabilityZoneCount`, `MultiAZWithStandbyEnabled` | AZ layout; affects minimum node counts | mixed |
| `EBSOptions.EBSEnabled/VolumeType/VolumeSize/Iops/Throughput` | Storage type (gp2/gp3/io1), size per node, provisioned IOPS/throughput | string, GiB, IOPS, MiB/s |
| `EngineVersion`, `AutoTuneOptions`, `Created`, `Processing` | Version, state; `Processing` true during blue/green changes | mixed |
| `es:DescribeReservedInstances` | Existing RIs by instance type and count | list |

Serverless configuration: `aoss:ListCollections`/`BatchGetCollection` (collection type `SEARCH`, `TIMESERIES`, `VECTORSEARCH`, `standbyReplicas` setting), `aoss:GetAccountSettings` (`maxIndexingCapacityInOCU`, `maxSearchCapacityInOCU`), and collection-group limits (`minIndexingCapacityInOCU`, `minSearchCapacityInOCU`, maxima; NextGen groups accept 0 as a minimum, Classic groups do not; default maximum 96 OCUs) ([GetAccountSettings](https://docs.aws.amazon.com/opensearch-service/latest/ServerlessAPIReference/API_GetAccountSettings.html), [Collection group capacity limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html)). An OCU is 6 GiB of RAM with corresponding vCPU (plus 120 GiB ephemeral storage for Classic collections), maxima go up to 1,700 OCUs for indexing and 1,700 for search per capacity pool, the first Classic collection in an account is billed a minimum of 2 OCUs (1 indexing + 1 search including standbys, or 0.5 + 0.5 for development/test without standby replicas), and NextGen collections have no minimum and scale to zero after 10 minutes of inactivity ([Serverless capacity](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-scaling.html), [OpenSearch pricing](https://aws.amazon.com/opensearch-service/pricing/)).

CloudWatch metrics, namespace `AWS/ES`, dimensions `ClientId`, `DomainName`, and `NodeId` for per-node metrics; most metrics are published every minute, EBS volume metrics every 5 minutes; `FreeStorageSpace` is in MiB ([OpenSearch domain metrics](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-cloudwatchmetrics.html), [Recommended alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html)):

| Metric | Meaning | Unit | Gran. | Stat. |
|---|---|---|---|---|
| `CPUUtilization` | Data node CPU (domain level = across nodes) | Percent | 1 min | Maximum, Average |
| `JVMMemoryPressure` | Share of Java heap in use (old generation) | Percent | 1 min | Maximum |
| `FreeStorageSpace` | Free space across data nodes; at 1-minute period `Sum` gives the domain total, `Minimum` the tightest node | Megabytes (MiB) | 1 min | Sum, Minimum |
| `ClusterUsedSpace` | Used storage on the domain | Megabytes | 1 min | Minimum, Maximum |
| `Nodes` | Node count seen by the cluster | Count | 1 min | Minimum, Maximum |
| `Shards.active`, `Shards.unassigned`, `Shards.activePrimary` | Shard counts | Count | 1 min | Maximum |
| `SearchRate`, `IndexingRate` | Search and indexing operations per minute across nodes | Count | 1 min | Sum, Average |
| `SearchLatency`, `IndexingLatency` | Average latency per operation | Milliseconds | 1 min | Average, p99 |
| `MasterCPUUtilization`, `MasterJVMMemoryPressure`, `MasterReachableFromNode` | Dedicated master health (upgrade masters at sustained 60% CPU / 85% JVM) | Percent | 1 min | Maximum |
| `ReadIOPS`, `WriteIOPS`, `ReadThroughput`, `WriteThroughput`, `DiskQueueDepth`, `BurstBalance` | EBS volume activity and gp2 credit balance | Count/Second, Bytes/Second, Percent | 5 min | Average, Minimum (BurstBalance) |
| `WarmCPUUtilization`, `WarmJVMMemoryPressure`, `WarmFreeStorageSpace`, `WarmSearchRate` | UltraWarm tier | Percent, MiB, Count | 1 min | Maximum, Sum |
| `ColdStorageSpaceUtilization`, `ColdToWarmMigrationQueueSize` | Cold tier | MiB, Count | 1 min | Maximum |
| `ThreadpoolSearchQueue/Rejected`, `ThreadpoolWriteQueue/Rejected` | Saturation signals (guards against downsizing) | Count | 1 min | Maximum, Sum |
| `ClusterIndexWritesBlocked`, `ClusterStatus.red/yellow` | Health guards | Count (0/1) | 1 min | Maximum |

Serverless metrics, namespace `AWS/AOSS` ([Monitoring OpenSearch Serverless](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/monitoring-cloudwatch.html)): `SearchOCU` and `IndexingOCU` (account- and collection-group-level OCUs in use, the billed quantity), `SearchRequestRate`, `IngestionRequestRate`, `IngestionDataRate`, `StorageUsedInS3` (managed storage, billed per GB-month), `SearchRequestLatency`, `IngestionRequestLatency`, `ActiveCollection`, with dimensions `ClientId`, `CollectionName`, `CollectionId`, `IndexName`. Note that there is no per-collection OCU metric and no "OCU utilization" metric; utilization must be derived as `SearchOCU ÷ configured maximum`.

Published cost-optimization guidance that the rules use ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [Operational best practices](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html), [OpenSearch Lens cost optimization](https://docs.aws.amazon.com/wellarchitected/latest/amazon-opensearch-service-lens/cost-optimization.html)): signs of over-provisioning are sustained CPU below 40%, JVM memory pressure below 50% and storage utilization below 50%, with optimal ranges of 60–80% CPU, 65–85% JVM and 70–85% storage; use current-generation instances (Graviton3 up to 25% better price-performance) and gp3 instead of gp2 (9.6% lower cost per GB, example $0.122 vs $0.135 per GB-month); dedicated masters are recommended only for domains with three or more data nodes and should not be oversized; use Index State Management to roll indices hot → UltraWarm → cold → delete (rollover at 50 GB or 30 days as a starting point); shards should be 10–30 GiB for search and 30–50 GiB for log workloads, with no more than 25 shards per GiB of heap and roughly 1.5 vCPU per shard; alarm thresholds are CPU maximum 80% or more for 3 consecutive 15-minute periods, JVM pressure 95% or more for 3 consecutive minutes, `FreeStorageSpace` minimum at or below 20,480 MiB (or 25% of volume) for one 1-minute period, `MasterCPUUtilization` at or above 50%.

Cost fields: OpenSearch billing is under service `Amazon OpenSearch Service` with usage types per instance type and hour (`ESInstance:`), EBS storage (`ES:GP3-Storage`, `ES:GP2-Storage`, `ES:PIOPS`), UltraWarm and cold storage, Serverless `IndexingOCU`/`SearchOCU` and `ServerlessStorage` units (observed strings, confirm per account).

#### 2.5 Amazon DocumentDB (with MongoDB compatibility)

Configuration from `rds:DescribeDBClusters` / `DescribeDBInstances` with `Engine = docdb` ([DocumentDB DBCluster](https://docs.aws.amazon.com/documentdb/latest/developerguide/API_DBCluster.html), [Storage configurations](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-storage-configs.html)):

| Field | Meaning for cost analysis | Unit / type |
|---|---|---|
| `DBClusterIdentifier`, `DBClusterArn` | Join key for CloudWatch dimension `DBClusterIdentifier` | string |
| `EngineVersion`, `Status`, `ClusterCreateTime`, `DeletionProtection`, `MultiAZ` | Version (I/O-Optimized needs 5.0), state, age, safety | mixed |
| `StorageType` | `standard` (pay per I/O) or `iopt1` (I/O-Optimized) | string |
| `DBClusterMembers[]` (`DBInstanceIdentifier`, `IsClusterWriter`, `PromotionTier`) | Primary and replica instances; each billed per hour by class | list |
| `BackupRetentionPeriod` | Backup window (storage beyond 100% of volume billed) | days |
| `ServerlessV2ScalingConfiguration` | Present for DocumentDB serverless clusters (DCU range) | DCU |
| Instance `DBInstanceClass`, `InstanceCreateTime`, `PerformanceInsightsEnabled` | Instance SKU, age, PI availability | mixed |
| `ReplicationSourceIdentifier`, `ReadReplicaIdentifiers` | Global cluster relationships | string / list |

Pricing semantics ([DocumentDB pricing](https://aws.amazon.com/documentdb/pricing/), [Stopping and starting a cluster](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-stop-start.html)): instances are billed per hour by class (example `db.r5.large` $0.277 per hour Standard, $0.3047 I/O-Optimized), storage $0.10 per GB-month Standard versus $0.30 I/O-Optimized, I/O $0.20 per million requests (Standard only), backup storage free up to 100% of cluster storage, elastic clusters per vCPU-hour; AWS states that I/O-Optimized is cost-effective when I/O exceeds 25% of cluster spend and that a cluster can be switched to it once every 30 days; a stopped cluster still pays for storage, snapshots and backups and restarts automatically after 7 days.

CloudWatch metrics, namespace `AWS/DocDB`, dimensions `DBClusterIdentifier`, `DBClusterIdentifier`+`Role` (`WRITER`/`READER`), `DBInstanceIdentifier` ([DocumentDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html)):

| Metric | Level | Meaning | Unit | Gran. | Stat. |
|---|---|---|---|---|---|
| `CPUUtilization` | Instance | CPU used | Percent | 1 min | Average, Maximum |
| `DatabaseConnections`, `DatabaseConnectionsMax`, `DatabaseCursors` | Instance | Open connections (sampled each minute), max connections, open cursors | Count | 1 min | Average, Maximum |
| `FreeableMemory` | Instance | Available RAM; one third of RAM is reserved for the engine, two thirds for the buffer cache | Bytes | 1 min | Minimum, Average |
| `BufferCacheHitRatio`, `IndexBufferCacheHitRatio` | Instance | Share of reads served from cache (should stay near 100%) | Percent | 1 min | Average, Minimum |
| `SwapUsage`, `FreeLocalStorage` | Instance | Swap in use (should be near zero); local temp storage | Bytes | 1 min | Maximum, Minimum |
| `VolumeBytesUsed` | Cluster | Billed storage volume | Bytes | 5 min | Maximum |
| `VolumeReadIOPs`, `VolumeWriteIOPs` | Cluster | Billed I/O, aggregated every 20–30 minutes and reported at 5-minute intervals as a count per interval (divide by 300 for per-second) | Count | 5 min | Sum |
| `ReadIOPS`, `WriteIOPS`, `ReadThroughput`, `WriteThroughput`, `ReadLatency`, `WriteLatency`, `DiskQueueDepth` | Instance | Instance-level I/O | Count/Second, Bytes/Second, ms | 1 min | Average |
| `NetworkReceiveThroughput`, `NetworkTransmitThroughput`, `NetworkThroughput` | Instance | Client network traffic (excludes storage traffic) | Bytes/Second | 1 min | Average, Maximum |
| `DBInstanceReplicaLag`, `DBClusterReplicaLagMaximum` | Replica / cluster | Replication lag | Milliseconds | 1 min | Maximum |
| `OpcountersQuery/Insert/Update/Delete/Command/Getmore` | Instance | Operations per 1-minute period (activity evidence) | Count | 1 min | Sum |
| `DocumentsReturned/Inserted/Updated/Deleted` | Instance | Document throughput per minute | Count | 1 min | Sum |
| `TransactionsOpen` | Instance | Open transactions | Count | 1 min | Maximum |
| `BackupRetentionPeriodStorageUsed`, `SnapshotStorageUsed`, `TotalBackupStorageBilled` | Cluster | Backup storage components and billed total | Bytes | 5 min | Maximum |

Operational guidance the rules rely on ([DocumentDB best practices](https://docs.aws.amazon.com/documentdb/latest/developerguide/best_practices.html)): scale up when CPU is consistently above 80%, when `FreeableMemory` is frequently below 10% of instance memory, or when `BufferCacheHitRatio` is low; keep swap near zero. AWS publishes no "scale down" thresholds for DocumentDB; the downsizing thresholds in Part 2 are conventions derived by inverting these guards.

Cost fields: DocumentDB bills under service `Amazon DocumentDB (with MongoDB compatibility)` with usage types for instance hours per class, `StorageUsage`, `StorageIOUsage`, `BackupUsage`, and I/O-Optimized variants (observed strings; confirm per account).

### 3. Data properties: granularity, retention, and which statistic to use

#### 3.1 Granularity and retention in practice

All service-published metrics follow one retention ladder: 1-minute points survive 15 days, 5-minute aggregates 63 days, 1-hour aggregates 455 days ([CloudWatch concepts](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html)). Three consequences shape the tool:

1. Any rule with a lookback longer than 15 days must be evaluated on 5-minute (up to 63 days) or 1-hour (beyond) data. When points are rolled up, each stored aggregate keeps its own `SampleCount`, `Sum`, `Minimum` and `Maximum`, so `Maximum` over a 1-hour aggregate is still the true 1-minute peak within that hour, but `Average` over the hour smooths out short bursts and percentiles are no longer computable from rolled-up data.
2. Compute Optimizer's documented method, "the maximum utilization point within each 5-minute interval" over 14 days, is exactly reproducible from CloudWatch with `Period=300, Statistic=Maximum` ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)). The tool should default to the same primitive so that its findings can be compared with Compute Optimizer's.
3. Metrics that are natively 5-minute (DynamoDB provisioned-capacity metrics, Aurora/DocumentDB `VolumeRead/WriteIOPs`, RDS CPU credit metrics, OpenSearch EBS metrics) cannot be queried at 60-second periods meaningfully; align every series to the coarsest native period in the join (section 4.5).

Non-CloudWatch data has its own clocks: Cost Explorer is daily (hourly as a paid option) with a lag of up to 24 hours and 13 months of history; CUR is hourly line items refreshed up to three times a day; `DescribeTable.TableSizeBytes` is updated approximately every six hours; Compute Optimizer refreshes daily; Trusted Advisor results refresh on demand or on a schedule depending on the check ([Enabling Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html), [What is CUR](https://docs.aws.amazon.com/cur/latest/userguide/what-is-cur.html), [DescribeTable](https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_DescribeTable.html)).

#### 3.2 Which statistic for which analysis

CloudWatch's statistics are defined as follows: `SampleCount` is the number of samples, `Sum` their total, `Average` = Sum ÷ SampleCount, `Minimum`/`Maximum` the extremes, percentiles `pNN` the value below which NN% of samples fall, and trimmed/interquartile variants exclude outliers ([Statistics definitions](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Statistics-definitions.html)). The appropriate choice depends on what the number is used for:

| Analysis question | Statistic | Why | Provenance |
|---|---|---|---|
| Is the resource idle (any activity at all)? | `Maximum` of gauges (`DatabaseConnections`), `Sum` of counters (`ConsumedReadCapacityUnits`, `OpcountersQuery`, `SearchRate`) | Idle must mean "nothing happened, ever, in the window"; an average hides a single nightly job. AWS's DynamoDB unused-table rule uses `Sum` over 86,400-second periods | [AWS] [DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html); [Convention] Cloud Custodian recommends `Sum` with `missing-value: 0` for "fewer than N requests" rules ([Cloud Custodian common filters](https://cloudcustodian.io/docs/aws/resources/aws-common-filters.html)) |
| Is the resource over-provisioned (can it be smaller)? | `Maximum` per 5-minute interval, then a high percentile (p95–p99) of those maxima across the window, plus the absolute maximum as a safety check | Sizing must cover peaks, not the mean; Compute Optimizer uses per-interval maxima; Autopilot's recommender uses high percentiles of usage histograms with a safety margin and reports slack reduced from 46% to 23% | [AWS] [Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html); [Academic] [Autopilot (Rzadca et al., EuroSys 2020)](https://dl.acm.org/doi/10.1145/3342195.3387524) |
| What is the sustained baseline (for mode or commitment decisions)? | `Average` over 1-hour or 1-day periods, and the distribution of hourly averages | Billing for provisioned capacity and commitments is per hour; the relevant quantity is the hourly mean, and the fraction of hours above a level | [AWS] DynamoDB's 35% on-demand break-even is stated in terms of average provisioned utilization ([Table capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html)); [Convention] FinOps "80% utilization waterline" for resource-based commitments ([FinOps Rate Optimization](https://www.finops.org/framework/capabilities/rate-optimization/)) |
| How much capacity is free (headroom)? | `Minimum` of free-space/free-memory gauges (`FreeStorageSpace`, `FreeableMemory`, `BurstBalance`, `EBSIOBalance%`) | The binding constraint is the worst moment, not the typical one; OpenSearch's storage alarm is on `Minimum` | [AWS] [OpenSearch recommended alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html) |
| How much was consumed (for billing reconstruction)? | `Sum` of per-interval counters (`VolumeReadIOPs`, `ConsumedWriteCapacityUnits`, `ServerlessDatabaseCapacity` × hours) | Billed quantities are totals; divide by seconds for rates | [AWS] [Aurora metrics](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html), [DynamoDB metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html) |
| Was data present at all? | `SampleCount` | Distinguishes "zero" from "no data"; DynamoDB publishes `SampleCount` even at zero traffic, RDS emits nothing while stopped | [AWS] [DynamoDB metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html) |
| Is latency acceptable (guard against downsizing)? | `p99` (where raw samples exist) or `Maximum` | Tail latency, not mean, determines user experience | [Convention] OpenSearch alarms use `Maximum` on latency; [Academic] percentile objectives in autoscaling surveys ([Qu, Calheiros, Buyya](https://arxiv.org/abs/1609.09224)) |
| Is a spike an outlier or a real recurring peak? | Compare `Maximum` with `p99` and with the same hour on previous weeks | A single excursion far above p99 that does not recur weekly is an outlier; a recurring one is seasonality | [AWS] CloudWatch anomaly detection models hourly/daily/weekly seasonality ([CloudWatch anomaly detection](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Anomaly_Detection.html)); [Academic] seasonal decomposition with median/MAD robust statistics ([Hochenbaum et al.](https://arxiv.org/abs/1704.07706)) |

Two statistics are frequently misused and should be avoided: `Average` of `DatabaseConnections` for idle detection (a single busy hour averages away to a non-zero value, while a near-idle resource with one monitoring probe averages to a fraction that passes a "> 0" test), and `Average` of `CPUUtilization` for sizing (a 10% average with 95% hourly peaks is not over-provisioned). Where AWS publishes a rule in terms of a statistic the tool must use that statistic (for example Trusted Advisor's "no connection", which is a `Maximum = 0` test).

### 4. Mixed and combined data

#### 4.1 Time series combined with static configuration (usage relative to provisioned capacity)

Most waste signals are ratios of a measured quantity to a provisioned one. The measured side comes from CloudWatch; the provisioned side comes from Describe calls, or from an instance-class specification table built from the Price List (vCPU, memory, network, EBS bandwidth are attributes on `AmazonRDS` and `AmazonES` price records). Key derived features:

| Feature | Numerator (metric) | Denominator (configuration) | Notes |
|---|---|---|---|
| CPU utilization | `CPUUtilization` | none (already a percentage) | For burstable classes also check `CPUCreditBalance` (a low average CPU with an exhausted credit balance is under-provisioned, not over-provisioned) ([RDS metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html)) |
| Memory utilization | instance RAM − `FreeableMemory` | RAM of `DBInstanceClass` from price list attributes | `FreeableMemory` includes reclaimable cache, so "memory used" overstates pressure; corroborate with `SwapUsage` (RDS) or `os.swap.in/out` via Performance Insights, which is what Compute Optimizer does ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)) |
| Storage utilization (RDS) | `AllocatedStorage` − `FreeStorageSpace` | `AllocatedStorage` (convert GiB to bytes) | Cloud Custodian expresses this as `percent-attr: AllocatedStorage` on `FreeStorageSpace` ([Cloud Custodian RDS](https://cloudcustodian.io/docs/aws/resources/rds.html)) |
| IOPS utilization (RDS) | `ReadIOPS` + `WriteIOPS` | `Iops` (io1/io2/gp3) or gp2 baseline 3 × GiB | Baselines from [RDS storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html) |
| Serverless capacity utilization (Aurora) | `ServerlessDatabaseCapacity` | `MaxCapacity` (`ACUUtilization` already provides this) and `MinCapacity` (fraction of time pinned at the floor) | [Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html) |
| Provisioned-capacity utilization (DynamoDB) | `ConsumedReadCapacityUnits` Sum ÷ period seconds | `ProvisionedReadCapacityUnits` (Average over the same period) | Per table and per GSI; AWS defines the 20% / 80% thresholds on this ratio ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html)) |
| Storage utilization (OpenSearch) | `ClusterUsedSpace` or total − `FreeStorageSpace` Sum | `InstanceCount` × `EBSOptions.VolumeSize` (GiB → MiB) | Reserve 20–25% operating headroom per [Recommended alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html) |
| OCU utilization (OpenSearch Serverless) | `SearchOCU`, `IndexingOCU` | `maxSearchCapacityInOCU`, `maxIndexingCapacityInOCU`, and group minima | No native utilization metric ([Monitoring OpenSearch Serverless](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/monitoring-cloudwatch.html)) |
| Memory headroom (DocumentDB) | `FreeableMemory` | instance RAM | AWS's guard is `FreeableMemory` below 10% ([DocumentDB best practices](https://docs.aws.amazon.com/documentdb/latest/developerguide/best_practices.html)) |

Join procedure: take one configuration snapshot at collection time, then evaluate metrics only for the interval during which that configuration was in force. Use CloudTrail (`ModifyDBInstance`, `UpdateTable`, `UpdateDomainConfig`) or configuration timestamps (`LastIncreaseDateTime`, `LastUpdateToPayPerRequestDateTime`, `IOOptimizedNextAllowedModificationTime` minus 30 days) to truncate the window at the last change; otherwise a table that was resized a week ago is judged against a denominator that was not in effect for most of the window.

#### 4.2 Usage data combined with cost and pricing data to estimate savings

Adopt the Cost Optimization Hub definition: monthly savings = (cost of current configuration − cost of recommended configuration) over 730 hours, counting only hours the resource was running, and normalizing lookbacks of other lengths to 730 hours ([Estimated monthly savings](https://docs.aws.amazon.com/cost-management/latest/userguide/coh-estimated-monthly-savings.html)). The Compute Optimizer and the right-sizing whitepaper express the same idea as running hours × difference in hourly rate ([Tips for right sizing](https://docs.aws.amazon.com/whitepapers/latest/cost-optimization-right-sizing/tips-for-right-sizing-your-workloads.html)).

Two sources of the "current cost" exist, and the tool should compute both and report which was used:

- Modelled cost: configuration × unit price from the Price List (instance-hours × rate, GB-month × rate, IOPS-month × rate, consumed I/O × rate). Always available, per resource, independent of billing permissions; ignores private pricing, credits and commitments.
- Observed cost: Cost Explorer or CUR line items filtered by `line_item_resource_id` (CUR) or resource-level daily data (Cost Explorer, last 14 days). Reflects real discounts but is only available with billing access, lags by a day, and is scoped to 14 days unless CUR is in place ([Resource-level daily granularity](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-resource-daily.html), [CUR 2.0 data dictionary](https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html)).

When observed cost is available, calibrate: `effective_rate = observed_cost ÷ modelled_cost` per usage type; apply it to the recommended configuration as well, so a resource covered by a 40% RI discount yields savings on the discounted basis. Compute Optimizer offers the same choice as "savings estimation mode" (with or without Savings Plans and RI discounts) ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)). Because the Price List excludes Savings Plans rates and negotiated discounts, state the pricing basis ("On-Demand list price, us-east-1, retrieved 2026-11-09") on every savings figure ([Price List overview](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html)).

Consumption-priced components (Aurora/DocumentDB I/O, DynamoDB on-demand requests, Serverless ACU/OCU-hours, backup storage) are estimated from metrics × unit price over the lookback, scaled to 730 hours: for example Aurora monthly I/O cost ≈ (Σ `VolumeReadIOPs` + Σ `VolumeWriteIOPs` over the window ÷ hours in window) × 730 × ($0.20 ÷ 1,000,000).

#### 4.3 Combining several metrics into one decision

Three composition patterns appear in the authoritative sources:

- Conjunctive (all must hold). Compute Optimizer's idle finding requires no connections and low CPU and low read/write IOPS and a topology condition (not a read replica) ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)); OpenSearch over-provisioning is described with CPU, JVM and storage jointly ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html)). Use AND for destructive or high-impact actions (delete, stop) to minimize false positives.
- Disjunctive (any triggers). Compute Optimizer classifies an instance under-provisioned when "at least one specification" is insufficient and over-provisioned only when at least one can be reduced and none is under-provisioned ([Tips for right sizing](https://docs.aws.amazon.com/whitepapers/latest/cost-optimization-right-sizing/tips-for-right-sizing-your-workloads.html)). Use OR for guards: if any dimension (CPU, memory, IOPS, network, latency, throttles) is saturated, suppress downsizing.
- Bottleneck sizing (max over dimensions). When choosing a target size, compute the required size independently per dimension (CPU, memory, network, IOPS) and take the largest; this is implicit in Compute Optimizer's per-dimension finding reasons and explicit in multi-resource VM right-sizing research ([Majd et al., RSR 2025](https://ieeexplore.ieee.org/document/11676874/)).

Weighting and confidence. AWS exposes confidence as a categorical "performance risk" on each Compute Optimizer recommendation rather than a numeric weight ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)). A practical scheme for the tool, labelled as a convention: confidence = f(data coverage, window length, margin, stability), where coverage = observed samples ÷ expected samples (≥ 95% for High), window length ≥ 28 days for High and 14 days for Medium, margin = distance of the observed value from the threshold (p99 CPU of 10% against a 40% threshold is High; 38% is Low), and stability = absence of an upward trend (positive slope of weekly peaks lowers confidence). Conformal-prediction approaches formalize this by attaching a coverage guarantee to the recommended size ([Majd et al., RSR 2025](https://ieeexplore.ieee.org/document/11676874/)); anomaly-aware pipelines first remove anomalous periods before forecasting demand ([Osypanka and Nawrocki, IEEE TCC 2022](https://ieeexplore.ieee.org/document/9165211/)).

#### 4.4 Resources with multiple components and how to aggregate them

| Resource | Components | Billing unit | Metric scope | Aggregation rule |
|---|---|---|---|---|
| Aurora cluster | 1 writer + 0–15 readers (instances); shared cluster volume | Per instance-hour (or ACU-hour) per member; storage, I/O and backup per cluster | Instance metrics per `DBInstanceIdentifier`; `Role` dimension gives writer/reader averages; volume and backup metrics per `DBClusterIdentifier` | Idle: every member must be idle (AND over members); rightsizing: per member (writer and readers can differ); reader-count: compare reader `DatabaseConnections`/`CPUUtilization` individually; storage and I/O decisions: cluster level ([Aurora metrics](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html)) |
| DocumentDB cluster | primary + up to 15 replicas; shared volume | Same pattern as Aurora | Same dimensions (`DBClusterIdentifier`, `Role`, `DBInstanceIdentifier`) | Same as Aurora ([DocumentDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html)) |
| RDS Multi-AZ instance | primary + standby (single identifier) | Instance hours and storage at Multi-AZ rate | One metric set (standby not observable) | Treat as one resource with a Multi-AZ price multiplier; Extended Support charges also apply to the standby ([Extended Support charges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html)) |
| RDS with read replicas | source + replicas (separate identifiers) | Each billed separately | Each has its own metrics | Evaluate each replica separately; exclude replicas from "no connections" idle semantics only if the replica is used for failover rather than reads (tag-driven) |
| DynamoDB table | base table + GSIs (+ LSIs, replicas, streams) | Capacity and storage per table and per GSI; replicated writes per replica | `TableName` alone = base table; `TableName`+`GlobalSecondaryIndexName` = GSI | Evaluate utilization per table and per GSI independently; "unused" GSI uses reads only because writes are replicated from the base table ([DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html)) |
| OpenSearch domain | data nodes × count, dedicated masters, UltraWarm nodes, EBS volumes | Per node-hour by type; EBS per GB-month | Domain-level metrics are aggregated across nodes; `NodeId` dimension for per-node | CPU/JVM: use domain `Maximum` (hottest node) for safety and per-node `Average` distribution to detect imbalance; storage: domain `Sum` of `FreeStorageSpace`; masters: separate metrics ([OpenSearch domain metrics](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-cloudwatchmetrics.html)) |
| OpenSearch Serverless | collections grouped under account or collection-group OCU pools | OCU-hours per pool; storage per GB | `SearchOCU`/`IndexingOCU` at account and group level only | Attribute pool cost to collections by request-rate share; evaluate minimum/maximum limits at the pool level ([Collection group capacity limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html)) |

General aggregation principles: for idle detection aggregate with AND across components (a cluster is idle only if all instances are idle); for sizing evaluate each billable component on its own metrics; for shared components (volumes, backups) evaluate once at the parent; roll savings up to the parent for reporting, de-duplicating overlapping recommendations (if the cluster is to be deleted, do not also count rightsizing of its members), as Cost Optimization Hub does ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)).

#### 4.5 Different billing modes and pricing models

| Dimension | Variants | What changes for the engine |
|---|---|---|
| Capacity model | Provisioned (RDS/Aurora/DocumentDB instance class, DynamoDB provisioned, OpenSearch nodes) vs consumption (Aurora Serverless v2 ACU, DynamoDB on-demand, OpenSearch Serverless OCU, DocumentDB serverless DCU) | Provisioned resources waste money when idle or oversized; consumption resources waste money mainly through floors (min ACU/OCU), ceilings that are too low (throttling, performance), per-request premiums (DynamoDB on-demand costs more per unit than well-utilized provisioned capacity), and baseline charges (first collection 2 OCUs) ([Table capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html), [Serverless capacity](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-scaling.html)) |
| Storage pricing model | Aurora/DocumentDB Standard (pay per I/O) vs I/O-Optimized; RDS gp2/gp3/io1/io2; DynamoDB Standard vs Standard-IA | The decision is a break-even comparison that needs both configuration and consumption data ([Aurora storage](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html), [Table class](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableClass.html)) |
| Purchase model | On-Demand vs RI / reserved capacity vs Database Savings Plans | Savings from deleting or downsizing a committed resource are zero until the commitment expires or is re-used; conversely steady On-Demand usage is a commitment opportunity ([Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/), [FinOps Rate Optimization](https://www.finops.org/framework/capabilities/rate-optimization/)) |
| Availability model | Single-AZ vs Multi-AZ; standby replicas on/off (Serverless) | Price multipliers; also legitimate reasons for apparent "idle" components (standbys) |

The engine therefore needs a per-resource `billing_profile` record (capacity model, storage model, purchase coverage, availability model) before any rule is evaluated, and every rule declares which profiles it applies to.

#### 4.6 Joining, time alignment, normalization, aggregation

- Join keys: resource ARN as the canonical ID; map CloudWatch dimension values (`DBInstanceIdentifier`, `DBClusterIdentifier`, `TableName`, `DomainName`+`ClientId`) and CUR `line_item_resource_id` to ARNs during collection. Tag lookups use ARNs ([GetResources](https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html)).
- Time alignment: all CloudWatch timestamps are UTC; choose one evaluation window `[end − L, end]` with `end` aligned to a period boundary; request each metric with the same `Period` (the coarsest native period among the metrics joined, usually 300 s) and with `StartTime`/`EndTime` respecting the period rules ([GetMetricStatistics](https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html)). Daily billing data is aligned by truncating to UTC days; Cloud Custodian's `period-start: start-of-day` option exists for exactly this reason ([Cloud Custodian common filters](https://cloudcustodian.io/docs/aws/resources/aws-common-filters.html)).
- Normalization: convert counts-per-period to rates per second (DynamoDB consumed units ÷ period; Aurora/DocumentDB volume IOPs ÷ 300), bytes to GiB for configuration comparisons (RDS `AllocatedStorage` is GiB; OpenSearch `FreeStorageSpace` is MiB; DynamoDB `TableSizeBytes` is bytes; pricing is per GB-month), utilization to a 0–100 scale, and money to a single currency with hourly rates expressed per 730-hour month.
- Aggregation: first within a resource over time (percentiles/means of per-period maxima), then across components (section 4.4), then across accounts/Regions for reporting.

### 5. Data quality

#### 5.1 Missing data versus zero

CloudWatch omits data points when nothing is reported; it does not emit zeros. The semantics differ by service: DynamoDB publishes `SampleCount` for consumed-capacity metrics even when traffic is zero, so an absent series is a collection problem rather than idleness ([DynamoDB metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)); an RDS instance that is stopped, or did not exist, publishes nothing, so absence means "not running" ([Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)). Cloud Custodian's rule is a sound default: treat missing as zero only for `Sum`/`SampleCount`-type counters where "no events" is meaningful, never for gauges like CPU or memory, and remember that "periods when a resource is not sending metrics are not included in calculated statistics", so a stopped instance's lack of data does not lower its average ([Cloud Custodian common filters](https://cloudcustodian.io/docs/aws/resources/aws-common-filters.html)). Implementation: for every series store `expected_points`, `observed_points` and `coverage = observed ÷ expected`; rules declare a minimum coverage (recommended 0.9 for idle rules, 0.8 for sizing rules) and otherwise emit "insufficient data" rather than a finding.

#### 5.2 Resources that are too new

Compute Optimizer refuses to recommend until a DB instance has at least 30 hours of CloudWatch data within the past 14 days ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)). DynamoDB guidance asks for at least one month of data before deciding capacity, with three weeks as the minimum to capture weekly cycles ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html)). The Well-Architected cost pillar uses a four-week window for its 40% rightsizing example ([COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html)). Recommended policy: use `InstanceCreateTime`, `ClusterCreateTime`, `CreationDateTime` or `Created` to compute `age`; if `age` is shorter than the rule's window, evaluate over `age` only when `age` ≥ the rule's minimum (7 days for idle, 14 days for sizing) and downgrade confidence; otherwise report "too new". Also re-base the window at the last significant configuration change (section 4.1).

#### 5.3 Gaps

Gaps inside a window arise from stop/start, failovers, maintenance, blue/green changes (OpenSearch `Processing`), or CloudWatch delivery delay for the most recent minutes. Handle them by (a) excluding the trailing 10–15 minutes from `end` to avoid incomplete data, (b) counting coverage as above, (c) never interpolating across a gap for idle rules (an interpolated zero is a fabricated observation), and (d) treating a gap longer than the idle window as "stopped", which is its own rule (R10) rather than idleness.

#### 5.4 Spikes and outliers

Sizing on the single highest sample makes every resource look under-provisioned; sizing on the average makes every resource look over-provisioned. The defensible middle is a high percentile of per-interval maxima with an explicit safety margin, which is how production autoscalers work (Autopilot's recommenders use high percentiles of a decayed usage histogram, with memory sized closer to the peak because out-of-memory is unrecoverable) ([Autopilot](https://dl.acm.org/doi/10.1145/3342195.3387524)). Classify an excursion as an outlier when it is isolated (fewer than k consecutive intervals), does not recur at the same time in other weeks, and sits far above p99; robust statistics (median, MAD) and seasonal decomposition were developed for exactly this on cloud telemetry ([Hochenbaum et al.](https://arxiv.org/abs/1704.07706)), and production anomaly-detection studies show that excluding anomalous windows improves downstream decisions ([Islam et al., ICSE-SEIP 2021](https://ieeexplore.ieee.org/document/9402147/)). Report both the percentile used and the absolute maximum so a reviewer can see what was excluded. Never discount outliers for memory-pressure or throttle signals: a single OOM kill, swap burst, or throttling episode is a legitimate under-provisioning signal (Compute Optimizer uses `os.memory.outOfMemoryKillCount` and swap for that reason) ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)).

#### 5.5 Seasonality (daily, weekly, monthly)

Database load has strong daily and weekly cycles and often month-end or quarter-end peaks (batch jobs, reporting). AWS guidance acknowledges this: DynamoDB recommends at least three weeks to capture weekly seasonality and a month overall ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html)); CloudWatch anomaly detection explicitly models hourly, daily and weekly patterns and lets you exclude known events from training ([CloudWatch anomaly detection](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Anomaly_Detection.html)); the FinOps Framework warns to "examine usage patterns carefully for longer-cycle periods of high utilization (e.g. higher utilization at month-end)" ([FinOps Usage Optimization](https://www.finops.org/framework/capabilities/usage-optimization/)). Practical handling: evaluate sizing rules on at least 4 full weeks (28 days) so each weekday appears four times; when 63 days of 5-minute data are available, compare the last 4 weeks with the previous 4 to detect a trend; for resources tagged as month-end sensitive (or where the 1-hour, 455-day data show a monthly peak), extend to 35 days (one full calendar month plus a week) using hourly maxima; prefer 93 days when Compute Optimizer enhanced metrics are enabled, matching its longer lookback ([Enhanced infrastructure metrics](https://docs.aws.amazon.com/compute-optimizer/latest/ug/enhanced-infrastructure-metrics.html)). Flag any resource whose peak-to-median ratio of hourly CPU exceeds a configurable factor as "bursty" and route it to Serverless/on-demand/auto-scaling recommendations rather than downsizing.

#### 5.6 Stopped or paused resources

- RDS stopped instances: `DBInstanceStatus = stopped`; no metrics while stopped; still billed for storage, IOPS, backups and public IPv4; restart automatically after 7 days ([Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)). They should not enter idle/rightsizing rules; they feed rule R10 ("stopped for N days, still paying for storage").
- Aurora stopped clusters: same 7-day auto-restart and storage/backup billing ([Stopping and starting an Aurora cluster](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-cluster-stop-start.html)); Aurora Serverless v2 auto-paused instances report `ServerlessDatabaseCapacity = 0` and are not billed for capacity, so time at 0 ACU is already optimized and must be excluded from "low utilization" counts ([Automatic pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)).
- DocumentDB stopped clusters: identical semantics ([Stopping and starting a cluster](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-stop-start.html)).
- OpenSearch Serverless at 0 OCU (NextGen groups): no compute charge, storage still billed ([Collection group capacity limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html)).
- CloudTrail `StopDBInstance`/`StartDBInstance` events reveal whether a resource is on a schedule (regular stop/start) and should be treated as intentional rather than idle ([CloudTrail event history](https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html)).

#### 5.7 How much history before a conclusion is reliable

| Decision | Minimum window | Preferred window | Basis |
|---|---|---|---|
| Idle (no connections / no requests) | 7 days | 14–30 days | [AWS] Trusted Advisor 7 days ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)); [AWS] Compute Optimizer 14 days ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)); [AWS] DynamoDB 30 days ([DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html)). These disagree; the tool should expose the window as a parameter with 14 days as default and report "days since last activity" so the reader can apply any threshold. |
| Rightsizing provisioned compute | 14 days (≥ 30 h of data) | 28 days; 93 days where available | [AWS] Compute Optimizer 14/32/93 days ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)); [AWS] Well-Architected four-week example ([COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html)) |
| DynamoDB capacity/mode | 21 days | 30 days or more | [AWS] ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html)) |
| Aurora I/O-Optimized vs Standard | 14 days of cost data | 30 days | [AWS] ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)) |
| Commitment purchase | 7 days (not recommended) | 30–60 days | [AWS] Cost Explorer lookbacks `SEVEN_DAYS`/`THIRTY_DAYS`/`SIXTY_DAYS` ([GetReservationPurchaseRecommendation](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetReservationPurchaseRecommendation.html)) |

The hard ceiling is CloudWatch's own retention: 15 days at 1-minute, 63 days at 5-minute, 455 days at 1-hour ([CloudWatch concepts](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html)).

### 6. Data pipeline

Recommended sequence: collect → validate → clean → aggregate → derive features → apply rules → estimate savings → explain and emit. The governing principle is Well-Architected COST06-BP02, "select resource type, size, and number based on data": every recommendation must trace back to collected metrics, configuration and cost data rather than to assumptions ([COST06-BP02](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_data.html)).

1. Collect (per account, per Region). Inventory first (Describe/List calls, tags, commitments, Compute Optimizer / Cost Optimization Hub recommendations if opted in), then metrics with `GetMetricData` in batches of up to 500 queries, requesting for each resource the metric set declared by the rules that apply to its billing profile, at `Period=300` for the last 63 days (plus `Period=3600` for 455 days when trend or monthly seasonality checks are enabled), with statistics `Maximum`, `Average`, `Sum`, `Minimum`, `SampleCount` as needed; then pricing (Price List per service/Region, cached for 24 hours); then billing (Cost Explorer grouped by usage type for 13 months; resource-level for 14 days; CUR if configured). Persist raw responses with the request parameters and collection timestamp so results are reproducible.
2. Validate. Schema checks (units, dimension values match inventory), range checks (percentages 0–100, no negative counts), coverage per series, timestamp monotonicity, price-list completeness for every SKU in the inventory (missing SKU → modelled cost unavailable → finding emitted without savings).
3. Clean. Drop the incomplete trailing interval; truncate windows at the last configuration change; mark stopped/paused intervals; remove intervals during known maintenance or blue/green operations; label (not delete) outliers using the robust-statistics method in 5.4; carry forward `missing-as-zero` only for counter metrics.
4. Aggregate. Per series: distribution of per-interval maxima (p50, p95, p99, max), mean of per-interval averages, totals of counters, minimum of gauges, hours-at-floor, hours-above-threshold; per week: the same, to detect trend and seasonality; per component → parent roll-ups.
5. Derive features. Utilization ratios (section 4.1), headroom, utilization of commitments, I/O share of spend, storage share of cost, burstiness (peak ÷ median), trend slope of weekly p95, days since last connection/request, age, billing profile.
6. Apply rules. Each rule is a pure function over the normalized record that returns none, insufficient-data, or a finding with evidence (the feature values and the thresholds), confidence, and the applicable profile. Evaluate guard rules (under-provisioned signals) before waste rules and suppress conflicts; de-duplicate (delete beats stop beats rightsize beats storage change for the same resource).
7. Estimate savings. Current cost (modelled and, if available, observed), recommended cost, delta over 730 hours, pricing basis, and commitment adjustment; attach one-time costs or constraints where relevant (snapshot storage after deletion, Extended Support, 30-day switch limits).
8. Explain and emit. Hand the finding record to the AI layer with the evidence table, and serialize both the PDF and JSON from the same record.

A normalized data model that supports this looks like the following (field names illustrative):

```text
Account(account_id, payer_id, support_plan, ce_enabled, cur_location, co_opted_in, coh_opted_in)
Resource(arn, account_id, region, service, resource_type, parent_arn, created_at, status, tags{},
         billing_profile{capacity_model, storage_model, purchase_coverage, availability_model})
ConfigSnapshot(arn, observed_at, attributes{}, last_change_at, change_source)
MetricSeries(arn, namespace, metric, dimensions{}, period_s, unit, statistic, start, end,
             expected_points, observed_points, points[(ts, value)])
MetricAggregate(arn, metric, window_days, p50, p95, p99, max, mean, min, sum, hours_at_floor,
                hours_above[thr], trend_slope, seasonality_flags, coverage)
PriceSKU(service_code, region, attributes{instance_type, engine, deployment_option, volume_type...},
         unit, price, term, retrieved_at)
CostLineItem(arn | usage_type, account_id, day, usage_type, usage_amount, unblended, amortized, purchase_type)
Commitment(id, service, type[RI|ReservedCapacity|SavingsPlan], scope, quantity, start, end, hourly_commit)
Finding(id, arn, rule_id, severity, confidence, evidence{feature: value, threshold}, window, first_seen, suppressed_by)
Recommendation(finding_id, action, target_config{}, steps[], constraints[], risk)
SavingsEstimate(finding_id, current_monthly, recommended_monthly, savings_monthly, basis, calibrated, one_time_costs)
```

Graph-structured variants of this model (resources as nodes, dependencies and cost flows as edges) have been proposed for cloud cost analysis and allow attribution of shared components such as cluster volumes ([Khan et al., COMPSAC 2023](https://ieeexplore.ieee.org/document/10197049/)). The output side should mirror the fields Cost Optimization Hub reports for each recommendation (estimated monthly savings, lookback period, action type, implementation effort, restart needed, rollback possible) so that the tool's JSON can be compared with or merged into AWS's own output ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)).

---

## PART 2 — THE RULES

Notation used in every rule: `L` = lookback window in days (default shown per rule, always configurable); `H` = 730 hours per month; `P_inst(class, engine, deployment)` = hourly On-Demand rate from the Price List; `P_gbm(type)` = storage price per GB-month; `P_iops` = price per provisioned IOPS-month; `P_io` = price per million I/O requests; `run_h` = hours the resource was running inside the window (from metric coverage); every monthly figure is `(delta over window ÷ run_h) × H` per the Cost Optimization Hub convention ([Estimated monthly savings](https://docs.aws.amazon.com/cost-management/latest/userguide/coh-estimated-monthly-savings.html)). "5-min max" means `Period=300, Statistic=Maximum`. Guards are conditions that must be false for a waste rule to fire. Every rule applies only when series coverage meets the minimum from section 5.1 and the resource is older than the window (section 5.2).

### 7. Amazon RDS rules

#### R1 — Idle DB instance

- Checks: an instance that nobody connects to and that does no work.
- Data: `DatabaseConnections` (5-min max), `CPUUtilization` (5-min max), `ReadIOPS` + `WriteIOPS` (5-min average), `DBInstanceStatus`, `ReadReplicaSourceDBInstanceIdentifier`, `InstanceCreateTime`, tags; optional Performance Insights `db.Users.Connections`; CloudTrail `StopDBInstance`/`StartDBInstance` events. Combination of several data points.
- Processing: `max_conn = max(DatabaseConnections)` over L; `days_since_conn` = days since the last interval with `DatabaseConnections > 0` (search back through the 455-day hourly data); `cpu_p99` = p99 of 5-min maxima; `iops_mean` = mean of (Read + Write IOPS).
- Trigger: [AWS] Trusted Advisor: no connection in the last 7 days (`max_conn = 0`, L = 7) ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). [AWS] Compute Optimizer: not a read replica AND no connections AND low CPU AND low read/write activity over 14 days; numeric thresholds not published ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)). [Convention] tool default: `max_conn = 0` for L = 14 AND `cpu_p99 < 5%` (the 5% figure borrows the Trusted Advisor Redshift check) AND `iops_mean` below a small engine-background level (default 5 IOPS, configurable; AWS publishes no value). Disagreement to show in the report: 7 days (Trusted Advisor, single signal) versus 14 days (Compute Optimizer, multi-signal); emit `days_since_conn` so either policy can be applied.
- Guards: status not `available` (stopped instances go to R10); replica (handled by R6); `DeletionProtection` or an `cost-scout:ignore` tag downgrades to informational; scheduled stop/start pattern in CloudTrail → "scheduled, not idle".
- Period: 7 days minimum, 14 days default, 30 days for High confidence.
- Action: [AWS] take a snapshot, then stop or delete the instance ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). Stopping is temporary: the instance restarts after 7 days and storage keeps billing, so recommend delete-with-final-snapshot when `days_since_conn > 30`, stop when shorter ([Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)).
- Savings: delete → `P_inst × H + AllocatedStorage × P_gbm(StorageType) + Iops × P_iops + backup_gb_billed × P_backup − snapshot_gb × P_snapshot`; stop → `P_inst × H` only (storage, IOPS, backups continue). Use the Multi-AZ SKU price when `MultiAZ = true`. Data needed: `DBInstanceClass`, `Engine`, `MultiAZ`, `AllocatedStorage`, `StorageType`, `Iops`, Price List; optionally observed cost from CUR for calibration. Trusted Advisor's own field "Estimated Monthly Savings (On Demand)" provides a cross-check.

#### R2 — Over-provisioned DB instance (CPU, memory, network, I/O)

- Checks: the instance class is larger than the workload needs on every dimension.
- Data: `CPUUtilization` (5-min max), `FreeableMemory` (5-min min), `SwapUsage` (5-min max), `NetworkReceiveThroughput` + `NetworkTransmitThroughput` (5-min max), `ReadIOPS` + `WriteIOPS` and `ReadThroughput` + `WriteThroughput` (5-min max), `DiskQueueDepth`, `ReadLatency`/`WriteLatency`, `DatabaseConnections`, `CPUCreditBalance` (burstable classes), optional Performance Insights `os.swap.in/out` and `DBLoad`; configuration `DBInstanceClass`, `MultiAZ`, `Engine`; class specifications (vCPU, memory GiB, network and EBS bandwidth) from Price List attributes. Combination of several data points.
- Processing: for each dimension compute p99 and max of the 5-min maxima over L; `mem_used_p99 = RAM − p1(FreeableMemory)`; for each candidate class `c` in the same family one or two sizes smaller (and the Graviton equivalent), project `cpu_c = cpu_p99 × vCPU_cur ÷ vCPU_c`, `mem_c = mem_used_p99 ÷ RAM_c`, `net_c = net_p99 ÷ bandwidth_c`, `ebs_c = ebs_p99 ÷ ebs_bandwidth_c`; choose the smallest `c` whose projections all stay under the headroom limit.
- Trigger: [AWS] Well-Architected example: "maximum CPU usage and memory utilization of less than 40% over a four-week period" are rightsizing candidates ([COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html)). [AWS] Compute Optimizer: over-provisioned when at least one of CPU, EBS IOPS, EBS throughput or network bandwidth can be reduced and nothing is under-provisioned, evaluated on per-5-minute maxima over 14 days; thresholds not published ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)). [Convention] Cloud Custodian's shipped example uses `CPUUtilization` average below 30% over 4 days for EC2 ([Cloud Custodian common filters](https://cloudcustodian.io/docs/aws/resources/aws-common-filters.html)). [Academic] high-percentile sizing with margin ([Autopilot](https://dl.acm.org/doi/10.1145/3342195.3387524)). Tool default: `cpu_p99 ≤ 40%` AND `mem_used_p99 ≤ 40%` of RAM over L = 28, AND projected `cpu_c ≤ 80%`, `mem_c ≤ 80%`, `net_c ≤ 80%`, `ebs_c ≤ 80%` on the candidate (80% headroom is a convention; AWS does not publish a projection limit).
- Guards (any suppresses): `SwapUsage` max > 0 sustained or `os.swap.in/out > 0` (memory pressure, the signal Compute Optimizer uses); `CPUCreditBalance` approaching 0 on `db.t*`; `DiskQueueDepth` p99 above a small value with rising latency; `ReadLatency`/`WriteLatency` p99 above the engine's normal; `DBLoad` p99 above vCPU count when PI is available ([Maximum CPU](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.MaxCPU.html)); upward trend of weekly p95; resource modified in the last 14 days.
- Period: 14 days minimum (and ≥ 30 hours of data), 28 days default, 93 days when enhanced metrics are available ([Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)).
- Action: `ModifyDBInstance` to the candidate class (one size step per iteration is the conservative convention), during the maintenance window or with `--apply-immediately` accepting a reboot; prefer the current-generation Graviton class of the target size; re-evaluate after 14 days. If Performance Insights is off, recommend enabling the free 7-day tier first so memory signals exist (this is also a Compute Optimizer prerequisite for over-provisioned findings).
- Savings: `(P_cur − P_c) × H` (rate difference over a 730-hour month, after excluding hours the instance was not running), using Multi-AZ SKUs when applicable, plus the Extended Support delta if the vCPU count falls; subtract nothing for storage (unchanged). If the instance is covered by an RI for the current class, savings until the RI's end date are 0 unless the RI is size-flexible for the family; data: `DescribeReservedDBInstances`. Compute Optimizer and the whitepaper define savings the same way (running hours × rate difference) ([Tips for right sizing](https://docs.aws.amazon.com/whitepapers/latest/cost-optimization-right-sizing/tips-for-right-sizing-your-workloads.html)).

#### R3 — Burstable-class fit (guard and opportunity)

- Checks: whether a `db.t2/t3/t4g` instance is starving for credits (do not downsize; possibly upsize) or whether a non-burstable instance with very low steady CPU could be a burstable class.
- Data: `CPUCreditBalance` and `CPUCreditUsage` (5-min, these are only published at 5-minute intervals), `CPUUtilization`, `DBInstanceClass`, class baseline CPU percentage (from AWS instance specs; not in the Price List, must be a static table in the tool). Combination.
- Processing: `hours_credit_low` = hours with `CPUCreditBalance` min below 10% of the class maximum; `cpu_mean` over L.
- Trigger: [Convention] `hours_credit_low > 0` → under-provisioned guard (suppress R2, suggest the next size or a non-burstable class); non-burstable class with `cpu_p99 < 20%` and dev/test tag → burstable candidate. AWS documents the metrics and their 5-minute cadence but publishes no threshold ([RDS metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html)).
- Period: 14 days.
- Action: change class; savings as in R2.

#### R4 — Over-allocated storage

- Checks: much more storage allocated than used.
- Data: `FreeStorageSpace` (5-min min, bytes), `AllocatedStorage` (GiB), `MaxAllocatedStorage`, `StorageType`, `Iops`, growth trend from the 455-day hourly series. Combination.
- Processing: `used_pct = (AllocatedStorage × 2^30 − min(FreeStorageSpace)) ÷ (AllocatedStorage × 2^30)`; `growth_gb_per_month` from a linear fit of weekly minima.
- Trigger: [Convention] Cloud Custodian's example flags instances with more than 90% free space (under 20% used in its description) ([Cloud Custodian RDS](https://cloudcustodian.io/docs/aws/resources/rds.html)). Compute Optimizer produces RDS storage findings (allocated storage over-/under-provisioned) using `VolumeReadOps`/`VolumeWriteOps` and `VolumeReadBytes`/`VolumeWriteBytes`, thresholds unpublished ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)). Tool default: `used_pct < 20%` AND projected usage after 12 months of growth `< 50%` of allocation.
- Guards: gp2 volumes whose size was chosen for IOPS (3 IOPS per GiB) or burst behaviour; io1/io2 with IOPS-to-GiB ratio requirements; SQL Server and Oracle instances where allocated storage follows license or tempdb needs.
- Period: 28 days for usage, 180+ days for the growth trend.
- Action and disagreement: AWS states allocated storage "can only be increased", so the only ways to reclaim are to restore a snapshot into a new, smaller instance or to migrate with native dump/restore or DMS; Cloud Custodian's documentation nonetheless shows a `resize` action with a negative percent, which conflicts with the AWS constraint and should not be relied on ([Settings for DB instances](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.Settings.html), [Cloud Custodian RDS](https://cloudcustodian.io/docs/aws/resources/rds.html)). Recommend: for gp2 or gp3 with low IOPS needs, migrate to a right-sized gp3 volume on a new instance during a planned window; otherwise report as informational with the growth forecast.
- Savings: `(AllocatedStorage − target_gb) × P_gbm(StorageType) × (MultiAZ ? 2 : 1)`; for io1/io2 add `(Iops − target_iops) × P_iops`. Target = `used_gb × (1 + 12 × growth) ÷ 0.7` (30% headroom, convention), minimum 20 GiB and gp3 size thresholds.

#### R5 — Storage type and provisioned IOPS/throughput mismatch

- Checks: paying for Provisioned IOPS or gp3 extras that the workload never uses, or using gp2 where gp3 gives the same or better baseline.
- Data: `ReadIOPS` + `WriteIOPS` (5-min max), `ReadThroughput` + `WriteThroughput` (5-min max), `BurstBalance`, `EBSIOBalance%`, `EBSByteBalance%` (5-min min), `StorageType`, `Iops`, `StorageThroughput`, `AllocatedStorage`, `Engine`. Combination.
- Processing: `iops_p99`, `iops_max`, `tput_p99` (MiB/s) over L; gp3 baseline for the engine and size (3,000 IOPS/125 MiB/s, or 12,000/500 MiB/s at ≥ 400 GiB for MySQL, PostgreSQL, MariaDB, Db2); gp2 baseline 3 × GiB (min 100, burst 3,000 under 1,000 GiB) ([RDS storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html)).
- Trigger: [AWS-derived] io1/io2 where `iops_max ≤ 0.8 × gp3_baseline` AND `tput_p99 ≤ 0.8 × gp3_tput_baseline` → gp3; gp3 where `Iops > baseline` and `iops_p99 ≤ 0.8 × baseline` → remove extra IOPS (same for `StorageThroughput`); gp2 where `BurstBalance` min never drops below 90% and size exceeds need → gp3 (and shrink via R4 if applicable). Compute Optimizer's RDS storage "IOPS over-provisioned" finding covers the io1/io2 case ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)). The 0.8 factor is a convention.
- Guards: `BurstBalance`, `EBSIOBalance%` or `EBSByteBalance%` minima below 20% (the volume is credit-starved); `DiskQueueDepth`/latency guards from R2; four storage modifications per 24 hours limit ([Settings for DB instances](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.Settings.html)).
- Period: 28 days.
- Action: `ModifyDBInstance --storage-type gp3` with `--iops`/`--storage-throughput` at baseline or at p99 × 1.25; no downtime for IOPS/throughput changes on gp3; storage optimization can take hours.
- Savings: `AllocatedStorage × (P_gbm(cur) − P_gbm(gp3)) + (Iops_cur × P_iops(cur) − extra_gp3_iops × P_iops(gp3)) + extra throughput delta`, Multi-AZ doubled. Prices per Region from the Price List (`volumeType`, `usagetype` attributes).

#### R6 — Idle or surplus read replica

- Checks: a replica that receives no read traffic.
- Data: `DatabaseConnections` (5-min max) on the replica, `ReadReplicaSourceDBInstanceIdentifier`, `ReplicaLag`, source instance's `CPUUtilization`, tags. Combination.
- Processing: `max_conn_replica` over L; number of replicas of the same source; whether the replica is in another Region (DR) or has `MultiAZ`.
- Trigger: [Convention] replica with `max_conn_replica = 0` for L = 14 and no `purpose=dr` tag. AWS's idle logic deliberately excludes replicas (Compute Optimizer) and replicas cannot be stopped ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html), [Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)), so the tool should present this as a policy question: confirm the replica is not a standby.
- Period: 14–30 days.
- Action: delete the replica (optionally promote and snapshot first); for DR replicas consider cross-Region automated backups instead.
- Savings: full replica cost as in R1 (delete), including cross-Region data transfer if applicable (from CUR).

#### R7 — Multi-AZ on non-production instances

- Checks: synchronous standby paid for in environments that do not need it.
- Data: `MultiAZ`, tags (`env`, `environment`, `stage`), identifier naming patterns, optionally CloudTrail creator. Configuration + tags only.
- Trigger: [Convention] `MultiAZ = true` AND environment classified as dev/test/sandbox. The FinOps Framework names pre-production resources as the primary target for schedule and footprint reductions ([FinOps Usage Optimization](https://www.finops.org/framework/capabilities/usage-optimization/)); AWS describes Multi-AZ as a durability/availability feature billed per instance-hour at the Multi-AZ rate ([RDS for PostgreSQL pricing](https://aws.amazon.com/rds/postgresql/pricing/)). No AWS rule exists; the tool must make the environment classification explicit and reviewable.
- Period: configuration-only; evaluate at each run.
- Action: `ModifyDBInstance --no-multi-az` (brief interruption) or document the exception.
- Savings: `(P_inst(class, Multi-AZ) − P_inst(class, Single-AZ)) × H + AllocatedStorage × P_gbm × 1` (Multi-AZ storage is billed for both copies). Data: Price List `deploymentOption` attribute.

#### R8 — Previous-generation or non-Graviton instance class

- Checks: a cheaper current-generation class exists for the same size and engine.
- Data: `DBInstanceClass`, `Engine`, `EngineVersion`, Price List for the equivalent `*g` class in the Region, availability of the class for the engine version (from `rds:DescribeOrderableDBInstanceOptions`). Configuration + pricing.
- Trigger: [AWS] Compute Optimizer may recommend a newer-generation class even for instances classified Optimized ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)); OpenSearch guidance states Graviton3 offers up to 25% better price-performance, which the tool can cite as AWS's general position for Graviton ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html)). [Convention] fire when `P_inst(graviton_equiv) < P_inst(cur)` and the engine version supports it.
- Period: none (configuration).
- Action: modify class (reboot); combine with R2 so the target is both right-sized and current generation.
- Savings: `(P_cur − P_equiv) × H` (Multi-AZ SKU if applicable).

#### R9 — Extended Support charges

- Checks: engine major version past its standard support end date, incurring per-vCPU-hour Extended Support charges.
- Data: `Engine`, `EngineVersion`, `EngineLifecycleSupport`, `MultiAZ`, vCPU count of `DBInstanceClass` (Price List), Cost Explorer usage types containing `ExtendedSupport` (ground truth that the charge is being billed), AWS's published end-of-standard-support calendar (static table shipped with the tool, refreshed from AWS docs). Combination.
- Trigger: [AWS] charges begin the day after standard support ends, are per vCPU-hour (per ACU-hour for Serverless v2), and apply to Multi-AZ standbys; rates rise in year 3 (example PostgreSQL 12 in US East (Ohio): $0.100 per vCPU-hour through February 2027, then $0.200) ([Extended Support charges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html), [RDS for PostgreSQL pricing](https://aws.amazon.com/rds/postgresql/pricing/)). Fire when the version is in Extended Support or enters it within 90 days.
- Period: configuration; billing confirmation from the last 30 days of Cost Explorer.
- Action: plan a major-version upgrade (blue/green deployment), or set `EngineLifecycleSupport` to disabled where policy allows, understanding the instance will be force-upgraded.
- Savings: `vCPU × (MultiAZ ? 2 : 1) × H × P_extended_support(engine, version, year)`; cross-check against the observed `ExtendedSupport` usage type amount.

#### R10 — Stopped instance still paying for storage

- Checks: an instance stopped long ago whose storage, IOPS and backups are still billed; or one caught in the 7-day auto-restart loop.
- Data: `DBInstanceStatus`, CloudTrail `StopDBInstance`/`StartDBInstance` events (90 days), `AllocatedStorage`, `StorageType`, `Iops`, `BackupRetentionPeriod`, Cost Explorer/CUR storage line items. Combination.
- Trigger: [AWS] stopped instances continue to be billed for provisioned storage, IOPS, backups and public IPv4, and restart after 7 days ([Stopping an RDS DB instance](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html)). [Convention] fire when stopped (or repeatedly stop-started with no connections in between) for ≥ 30 days.
- Period: 30 days (CloudTrail limit 90).
- Action: final snapshot and delete; restore when needed. For periodic use, keep a snapshot only.
- Savings: `AllocatedStorage × P_gbm + Iops × P_iops + backup_gb × P_backup − snapshot_gb × P_snapshot`.

#### R11 — Backup and snapshot waste

- Checks: automated backup storage beyond the free allowance, long retention on non-production, and orphaned manual snapshots.
- Data: `BackupRetentionPeriod`, `DescribeDBSnapshots` (`SnapshotType = manual`, `SnapshotCreateTime`, `AllocatedStorage`, `DBInstanceIdentifier` existence), Cost Explorer backup usage types, tags. Combination.
- Trigger: [AWS] backup storage up to 100% of allocated storage is free; beyond that it is billed per GB-month, and snapshots of deleted instances are billed ([RDS pricing](https://aws.amazon.com/rds/pricing/)). [Convention] manual snapshots older than 90 days with no matching instance or with a dev/test tag; `BackupRetentionPeriod > 7` on dev/test; backup usage > allocated storage on any instance.
- Period: configuration plus 30 days of billing.
- Action: delete or archive old manual snapshots (export to S3 for long-term), reduce retention on non-production.
- Savings: `snapshot_gb × P_snapshot` and `(backup_gb_billed_cur − backup_gb_billed_new) × P_backup`, taken from observed billing.

#### R12 — Commitment coverage for steady-state instances

- Checks: On-Demand instances that have run continuously and are not candidates for R1/R2/R8 changes.
- Data: `run_h` over 30–60 days (from coverage), `PURCHASE_TYPE` group-by in Cost Explorer, `DescribeReservedDBInstances`, `savingsplans:DescribeSavingsPlans`, Cost Explorer `GetReservationPurchaseRecommendation` output (`RDSInstanceDetails`, `EstimatedMonthlySavingsAmount`, `EstimatedBreakEvenInMonths`). Combination.
- Trigger: [AWS] Cost Explorer generates RDS RI recommendations from 7/30/60-day lookbacks ([GetReservationPurchaseRecommendation](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetReservationPurchaseRecommendation.html)); Trusted Advisor check `c1z7kmr11n` surfaces the same ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). [Convention] FinOps: maintain about 80% utilization waterline for resource-based commitments and resolve rightsizing before committing to avoid double counting ([FinOps Rate Optimization](https://www.finops.org/framework/capabilities/rate-optimization/)). Tool default: `run_h ≥ 0.8 × window hours` over 60 days AND no open R1/R2/R8 finding AND not already covered.
- Period: 30 days minimum, 60 preferred.
- Action: purchase a 1-year No/Partial Upfront RI for the (post-rightsizing) class, or a Database Savings Plan (1-year term, up to 35% savings, covers RDS, Aurora, DocumentDB, OpenSearch and more) ([Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/)); AWS quotes RI savings up to 69% for RDS ([RDS pricing](https://aws.amazon.com/rds/pricing/)).
- Savings: prefer the AWS-computed `EstimatedMonthlySavingsAmount`; otherwise `(P_od − P_effective_ri) × H` with the effective hourly rate `(FixedPrice ÷ term_hours) + UsagePrice` from the RI offering.

### 8. Amazon Aurora rules

#### A1 — Idle Aurora cluster

- Checks: no member instance has had connections or meaningful work.
- Data: per member `DatabaseConnections` (5-min max), `CPUUtilization` (5-min max); cluster `VolumeReadIOPs` + `VolumeWriteIOPs` (5-min sum); `DBClusterMembers`, `GlobalClusterIdentifier`, `ReplicationSourceIdentifier`, `Status`, `ClusterCreateTime`, `StorageType`, `ServerlessV2ScalingConfiguration`. Combination, aggregated with AND across members.
- Processing: `max_conn_cluster = max over members of max(DatabaseConnections)`; `io_per_hour = Σ(VolumeReadIOPs + VolumeWriteIOPs) ÷ hours`; `cpu_p99` per member.
- Trigger: [AWS] Compute Optimizer idle criteria for Aurora: not in a Global Database secondary cluster, no connections, low CPU, low read/write activity over 14 days ([Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)); [AWS] Trusted Advisor's 7-day no-connection check applies to RDS DB instances, which include Aurora members ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). Tool default: `max_conn_cluster = 0` AND every member `cpu_p99 < 5%` for L = 14; show both the 7- and 14-day verdicts.
- Guards: Serverless v2 members already at 0 ACU (auto-paused) are optimized, not idle; Global Database secondaries; clusters with an RDS Proxy (proxies hold connections, so an idle cluster can still show connections; note in explanation) ([Automatic pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)).
- Period: 7 (minimum) / 14 (default) / 30 days.
- Action: stop the cluster (storage continues; restarts after 7 days), or snapshot and delete; for dev/test clusters that must stay available, convert to Serverless v2 with `MinCapacity = 0` so it pauses itself ([Stopping and starting an Aurora cluster](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-cluster-stop-start.html), [Automatic pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)).
- Savings: stop → `Σ_members P_inst × H` (or `ACU_mean × P_acu × H` for Serverless members); delete → add `VolumeBytesUsed_GB × P_gbm(StorageType) + I/O cost (Standard only) + TotalBackupStorageBilled_GB × P_backup − snapshot cost`. Data: member classes, `StorageType`, `VolumeBytesUsed`, `VolumeRead/WriteIOPs`, `TotalBackupStorageBilled`, Price List.

#### A2 — Over-provisioned writer or reader instance

- Checks: as R2, with Aurora-specific signals.
- Data: `CPUUtilization`, `FreeableMemory`, `SwapUsage`, `NetworkThroughput`, `StorageNetworkThroughput`, `ReadIOPS`/`WriteIOPS` (instance), `BufferCacheHitRatio`, `DatabaseConnections`, `AuroraReplicaLag` (readers), optional Performance Insights `os.memory.outOfMemoryKillCount` and `DBLoad`; `DBInstanceClass`, `IsClusterWriter`, `PromotionTier`. Combination.
- Processing and thresholds: identical to R2 (p99 of 5-min maxima, projection onto a candidate class with 80% headroom, Well-Architected 40%/4-week example).
- Trigger: [AWS] Compute Optimizer over-provisioned finding (uses `CPUUtilization`, `NetworkThroughput`, `StorageNetworkThroughput`, ephemeral-storage IOPS and, with Performance Insights, `os.memory.outOfMemoryKillCount`) ([Compute Optimizer RDS recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html)); tool default thresholds as R2.
- Guards: `BufferCacheHitRatio` p1 below 99% on the candidate projection (less memory → smaller cache → more I/O, which costs money on Standard storage); any OOM kill; `AuroraReplicaLag` growth on readers; writer and tier-0/1 readers should stay the same size so failover does not change capacity (convention).
- Period: 14 minimum, 28 default.
- Action: `ModifyDBInstance` per member; for mixed workloads consider converting readers to `db.serverless`.
- Savings: `(P_cur − P_c) × H` per member; on Standard storage subtract any projected I/O increase `Δio_millions × P_io`.

#### A3 — Surplus reader instances

- Checks: more readers than the read load or availability policy needs.
- Data: per reader `DatabaseConnections` (5-min max), `CPUUtilization`, `SelectThroughput`/`Queries`; `DBClusterMembers` (count, `PromotionTier`); tags for availability requirements. Combination.
- Trigger: [Convention] cluster with ≥ 2 readers where one or more readers have `max_conn = 0` (or `cpu_p99 < 5%`) over L = 14, keeping at least one reader when the cluster is tagged production (Multi-AZ failover target). AWS publishes reader metrics by `Role` but no reader-count rule ([Aurora metrics](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html)).
- Period: 14–30 days.
- Action: delete the idle reader(s); if read load is bursty, replace fixed readers with Aurora Auto Scaling for replicas.
- Savings: `P_inst(reader) × H` per removed reader.

#### A4 — Serverless v2 capacity range mismatch (floor too high, auto-pause unused, ceiling binding)

- Checks: paying for a minimum ACU floor the workload does not use, not using scale-to-zero when the workload is intermittent, or a ceiling that throttles performance.
- Data: `ServerlessDatabaseCapacity` (1-min average, minimum, maximum), `ACUUtilization` (1-min max), `DatabaseConnections` (max), `CPUUtilization`, `FreeableMemory`; `ServerlessV2ScalingConfiguration.MinCapacity/MaxCapacity/SecondsUntilAutoPause`, `EngineVersion`, `PromotionTier`. Combination.
- Processing: `hours_at_floor` = hours where `ServerlessDatabaseCapacity` max = `MinCapacity`; `hours_no_conn` = hours with `DatabaseConnections` max = 0; `acu_p99`; `acuutil_max`.
- Trigger: [AWS] billing is on `ServerlessDatabaseCapacity`; `ACUUtilization` near 100 means the maximum is too low ([Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html)); with `MinCapacity = 0` the instance pauses after the inactivity period (default 300 s, range 300–86,400 s) when it has no user connections and incurs no capacity charge while paused; requires Aurora PostgreSQL 16.3/15.7/14.12/13.15+ or Aurora MySQL 3.08+ ([Automatic pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html)). [Convention] tool defaults: floor finding when `hours_at_floor ≥ 50%` of L AND `acu_p99 ≤ MinCapacity × 1.1` with `MinCapacity > 0.5`; auto-pause finding when `hours_no_conn ≥ 30%` of L, engine version supports pause, and the cluster is not excluded (Global Database, logical replication, zero-ETL, RDS Proxy, mixed provisioned members); ceiling finding (performance guard, no savings) when `acuutil_max ≥ 90%` in ≥ 1% of minutes.
- Period: 14–28 days.
- Action: lower `MinCapacity` (to 0 with an appropriate `SecondsUntilAutoPause` for dev/test; to the observed p1 for production), raise `MaxCapacity` when binding.
- Savings: floor → `(MinCapacity − new_min) × hours_at_floor_per_month × P_acu`; auto-pause → `MinCapacity × hours_no_conn_per_month × P_acu` (minus nothing; storage is unchanged). `P_acu` from Price List (`ServerlessV2Usage`; example $0.12 Standard / $0.156 I/O-Optimized per ACU-hour).

#### A5 — Storage configuration mismatch (Standard vs I/O-Optimized)

- Checks: whether I/O charges justify the I/O-Optimized premium, in either direction.
- Data: `VolumeReadIOPs` + `VolumeWriteIOPs` (5-min sum), `VolumeBytesUsed` (max), member instance classes or ACU-hours, `StorageType`, `IOOptimizedNextAllowedModificationTime`, Cost Explorer usage types for Aurora storage I/O (confirmation), CloudTrail for storage changes in the last 30 days. Combination.
- Processing: `io_monthly = (Σ IOPs over window ÷ run_h) × H`; `cost_std = inst_std × H + VolumeBytesUsed_GB × P_gbm(std) + io_monthly ÷ 1e6 × P_io`; `cost_iopt = inst_iopt × H + VolumeBytesUsed_GB × P_gbm(iopt)` (instance/ACU rates at the I/O-Optimized price, roughly 30% higher); `io_share = io_cost ÷ cost_std`.
- Trigger: [AWS] I/O-Optimized is recommended when I/O spend is 25% or more of total Aurora database spend; Compute Optimizer requires 14 days of cost data, no Parallel Query, and no storage change in 30 days before recommending ([Aurora storage](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html), [Requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html)). Tool: fire "switch to I/O-Optimized" when `StorageType = aurora` AND `cost_iopt < cost_std` (equivalently `io_share` above the break-even, around 25%); fire "revert to Standard" when `StorageType = aurora-iopt1` AND `cost_std < cost_iopt × 0.9` (10% hysteresis, convention).
- Guards: I/O-Optimized can be chosen once every 30 days (`IOOptimizedNextAllowedModificationTime`); reverting is allowed any time; existing RIs cover instances, and I/O-Optimized needs about 30% more RI coverage ([Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/)).
- Period: 14 days minimum, 30 preferred.
- Action: `ModifyDBCluster --storage-type aurora-iopt1` (or `aurora`), no downtime.
- Savings: `|cost_std − cost_iopt|`. Trusted Advisor check `c1z7kmr17n` and Cost Optimization Hub "Aurora DB cluster storage" provide an AWS-computed cross-check ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)).

#### A6 — Provisioned cluster with intermittent load (Serverless v2 candidate)

- Checks: a provisioned cluster that is idle most hours or whose load is very bursty.
- Data: `DatabaseConnections` (hourly max), `CPUUtilization` (hourly max and average), `FreeableMemory`, member classes (memory GiB), tags. Combination.
- Processing: `idle_hours_pct`; `burstiness = p99(hourly max CPU) ÷ median(hourly avg CPU)`; estimated ACU profile `acu_t ≈ clamp(RAM_GiB ÷ 2 × max(cpu_t, mem_used_t) , 0.5, RAM_GiB ÷ 2)` per hour (an approximation: one ACU ≈ 2 GiB memory ([Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html))).
- Trigger: [Convention] `idle_hours_pct ≥ 50%` or `burstiness ≥ 5` on a non-production cluster. AWS positions Serverless v2 for variable workloads and documents scale-to-zero, but gives no numeric trigger.
- Period: 28 days.
- Action: add `db.serverless` members and fail over, then remove provisioned members; set `MinCapacity = 0` where supported.
- Savings: `Σ P_inst × H − Σ_hours acu_t × P_acu`, clearly labelled as an estimate with the ACU model shown.

#### A7 — Backup, snapshot and backtrack storage above allowance

- Checks: billed backup storage that retention policy does not require.
- Data: `TotalBackupStorageBilled`, `BackupRetentionPeriodStorageUsed`, `SnapshotStorageUsed`, `BacktrackChangeRecordsStored` (5-min max), `VolumeBytesUsed`, `BackupRetentionPeriod`, `BacktrackWindow`, `DescribeDBClusterSnapshots` (manual, age), tags. Combination.
- Trigger: [AWS] backup storage up to 100% of cluster storage is free; snapshots outside retention and from deleted clusters are billed per GB-month ([Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/)). [Convention] `TotalBackupStorageBilled > 0` sustained for 30 days with manual snapshots older than 90 days or `BackupRetentionPeriod > 7` on dev/test; backtrack enabled on dev/test.
- Period: 30 days.
- Action: delete or export old snapshots, lower retention, disable backtrack where not needed.
- Savings: `reclaimable_GB × P_backup`, with `P_backup` for the Region from the Price List (not quoted here).

#### A8 — Generation, Extended Support and commitment rules

Apply R8 (Graviton / current generation), R9 (Extended Support; billed per ACU-hour for Serverless v2) and R12 (commitments; Aurora RIs save up to 45% for 1-year and 66% for 3-year terms, RIs do not cover storage or Standard-mode I/O) with Aurora data ([Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/), [Extended Support charges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html)).

### 9. Amazon DynamoDB rules

#### D1 — Unused table

- Checks: a table with no reads and no writes.
- Data: `ConsumedReadCapacityUnits` and `ConsumedWriteCapacityUnits` (`Sum`, `Period = 86400`, dimension `TableName`), `BillingModeSummary`, `ProvisionedThroughput`, `TableSizeBytes`, `ItemCount`, `CreationDateTime`, `GlobalSecondaryIndexes`, `Replicas`, PITR status, tags. Combination (two metrics + configuration).
- Processing: `reads = Σ ConsumedReadCapacityUnits`, `writes = Σ ConsumedWriteCapacityUnits` over L; treat missing data as a collection error (DynamoDB emits `SampleCount` even at zero) ([DynamoDB metrics](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html)).
- Trigger: [AWS] both sums equal 0 over 30 days ([DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html)). [Convention] Cloud Custodian's `delete-empty-tables` example uses `TableSizeBytes: 0` ([Cloud Custodian DynamoDB](https://cloudcustodian.io/docs/aws/resources/dynamodb.html)); the tool can add "empty AND unused" as a higher-confidence sub-case.
- Guards: `DeletionProtectionEnabled`; tables younger than 30 days; tables with Streams consumers or global replicas (check replica Regions' consumption too).
- Period: 30 days (AWS), minimum 14 (convention, Low confidence).
- Action: [AWS] back up (on-demand backup or export to S3) and delete; if the table must be kept, switch to on-demand so provisioned capacity stops billing, and disable PITR ([DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html)).
- Savings: provisioned → `(RCU × P_rcu_h + WCU × P_wcu_h) × H` for the table and each GSI, plus `storage_GB × P_storage` (after the 25 GB free tier at account level) plus `PITR_GB × P_pitr` and replicated-write costs; on-demand → storage and PITR only. Prices: `$0.00013` per RCU-hour, `$0.00065` per WCU-hour, `$0.25` per GB-month Standard, `$0.20` per GB-month PITR (US East examples) ([Provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/)).

#### D2 — Unused global secondary index

- Checks: a GSI that is never queried but costs write capacity and storage.
- Data: `ConsumedReadCapacityUnits` (`Sum`, `Period = 86400`, dimensions `TableName` + `GlobalSecondaryIndexName`), GSI `ProvisionedThroughput`, `IndexSizeBytes`, `Projection`, base-table write consumption. Combination.
- Trigger: [AWS] GSI reads sum to 0 over 30 days; writes are not evidence because every base-table write propagates to the GSI ([DynamoDB unused resources](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html)).
- Period: 30 days.
- Action: delete the GSI (reversible by re-creating, with a backfill cost); for provisioned GSIs that must stay, reduce their capacity.
- Savings: provisioned → `(GSI_RCU × P_rcu_h + GSI_WCU × P_wcu_h) × H + IndexSizeBytes_GB × P_storage`; on-demand → `replicated write units × P_wru + storage`, where GSI write units over the window come from `ConsumedWriteCapacityUnits` on the GSI dimension.

#### D3 — Over-provisioned table or GSI (provisioned mode)

- Checks: provisioned capacity far above consumption.
- Data: `ConsumedReadCapacityUnits`/`ConsumedWriteCapacityUnits` (`Sum`, `Period = 300`, converted to units per second), `ProvisionedReadCapacityUnits`/`ProvisionedWriteCapacityUnits` (`Average`, `Period = 300`), `ReadThrottleEvents`/`WriteThrottleEvents` (`Sum`), auto scaling target (`MinCapacity`, `MaxCapacity`, `TargetValue`), `ProvisionedThroughput.NumberOfDecreasesToday`. Combination, per table and per GSI.
- Processing: `util_t = (Consumed_Sum ÷ 300) ÷ Provisioned_Avg` per 5-minute interval; `util_p99`, `util_mean`, `hours_below_20`; if auto scaling is enabled, note how often provisioned equals `MinCapacity` (the floor binds).
- Trigger: [AWS] utilization below 20% "for several intervals" is over-provisioned and above 80% under-provisioned; evaluate at least one month, three weeks minimum ([Right-sized provisioning](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html)). Tool default: `util_p99 ≤ 20%` over L = 30 with zero throttle events → "reduce capacity"; auto-scaled table with `hours at MinCapacity ≥ 80%` and `util_p99 at floor ≤ 20%` → "lower auto scaling minimum".
- Guards: throttles > 0 (under-provisioned signal); tables younger than 21 days; GSI backfill intervals (`OnlineIndexPercentageProgress`); the four-decreases-per-day quota.
- Period: 30 days (21 minimum).
- Action: set provisioned capacity (or the auto scaling minimum) to `ceil(consumed_p99 ÷ 0.7)` units (the 0.7 implements a 70% target, inside AWS's 20–90% target range) ([DynamoDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html)); enable auto scaling if absent.
- Savings: `((RCU_cur − RCU_new) × P_rcu_h + (WCU_cur − WCU_new) × P_wcu_h) × H` using `Provisioned*CapacityUnits` averages for the current side (which already reflects auto scaling), Standard-IA rates if applicable, and reserved-capacity coverage from `DescribeReservedCapacity` (covered units save nothing).

#### D4 — Capacity mode mismatch

- Checks: provisioned tables that would be cheaper on-demand (spiky or low utilization) and on-demand tables that would be cheaper provisioned (steady, high volume).
- Data: consumed read/write units (`Sum`, hourly), provisioned units (provisioned tables), `BillingMode`, `LastUpdateToPayPerRequestDateTime`, throttle events, auto scaling settings, reserved capacity. Combination.
- Processing: `cost_prov = Σ_hours (RCU_h × P_rcu_h + WCU_h × P_wcu_h)`; for on-demand tables simulate provisioned capacity with auto scaling at 70% target (`RCU_h = ceil(consumed_rate_p99_in_hour ÷ 0.7)`); `cost_ondemand = Σ consumed units × P_rru/P_wru`; `util_mean` for provisioned tables.
- Trigger: [AWS] on-demand becomes cheaper when average provisioned utilization is below about 35%; provisioned is cheaper for steady workloads; switching is limited to four times per 24 hours ([Table capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html)). Note the apparent tension with D3's 20%: the 20% threshold identifies over-provisioning to fix within provisioned mode, while the 35% figure is the break-even against on-demand pricing; the tool should evaluate D3 first and, if utilization would still stay below ~35% after rightsizing (unpredictable or very spiky traffic), recommend on-demand instead. Tool default: provisioned → on-demand when `cost_ondemand < 0.9 × cost_prov` over L = 30; on-demand → provisioned when `cost_prov_simulated < 0.8 × cost_ondemand` and the hourly peak-to-mean ratio is below 3 (convention; the 20% margin covers auto scaling lag and throttling risk).
- Period: 30 days (covers weekly cycles).
- Action: `UpdateTable --billing-mode` with auto scaling configured on the provisioned side; recommended for dev/test and unpredictable workloads to go on-demand.
- Savings: `|cost_prov − cost_ondemand|` scaled to H. Example rates: $0.125 per million RRU, $0.625 per million WRU on-demand; $0.00013/RCU-hour, $0.00065/WCU-hour provisioned ([On-demand pricing](https://aws.amazon.com/dynamodb/pricing/on-demand/), [Provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/)).

#### D5 — Table class mismatch (Standard vs Standard-IA)

- Checks: storage-heavy tables still on Standard, or throughput-heavy tables on Standard-IA.
- Data: `TableSizeBytes` + Σ `IndexSizeBytes`, consumed units (monthly totals), `BillingMode`, `TableClassSummary`, provisioned units, reserved capacity (Standard-IA tables cannot use reserved capacity). Combination.
- Processing: `cost_storage = size_GB × P_storage(class)`; `cost_throughput` as in D4 for the current mode; `storage_share = cost_storage ÷ (cost_storage + cost_throughput)`; recompute both costs under the other class (IA storage about 60% cheaper, IA throughput about 25% dearer).
- Trigger: [AWS] Standard-IA when storage is roughly 50% or more of the table's cost; the class can be changed twice per 30 days ([Table class](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableClass.html)). Tool: fire when the alternative class is cheaper by more than 10% (hysteresis, convention).
- Period: 30 days.
- Action: `UpdateTable --table-class STANDARD_INFREQUENT_ACCESS` (or back); no downtime.
- Savings: `cost(current class) − cost(other class)` per month; example prices $0.25 vs $0.10 per GB-month and $0.00065 vs $0.00081 per WCU-hour ([Provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/)).

#### D6 — Auto scaling misconfiguration

- Checks: provisioned tables without auto scaling, or with a minimum so high that scaling never happens, or a target utilization set very low.
- Data: `DescribeScalableTargets` / `DescribeScalingPolicies` (presence, `MinCapacity`, `MaxCapacity`, `TargetValue`), `ProvisionedRead/WriteCapacityUnits` time series, consumed units. Combination.
- Trigger: [AWS] auto scaling supports target utilization 20–90% and scales in after 15 consecutive data points below target ([DynamoDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html)). [Convention] fire when no policy exists on a provisioned table with variable load (peak-to-mean > 2), when `Provisioned = MinCapacity` for ≥ 80% of the time while utilization at the floor is below 20%, or when `TargetValue < 50`.
- Period: 30 days.
- Action: register scalable targets with a 70% target and a minimum near `consumed_p50 ÷ 0.7`.
- Savings: as D3, estimated by simulating provisioned capacity with the new settings against the observed consumption series.

#### D7 — Global table replicas and streams without consumers

- Checks: replica Regions that are never read, Streams or Kinesis destinations without readers.
- Data: `ConsumedReadCapacityUnits` per replica Region (query each Region's CloudWatch), `ReplicationLatency`, `Replicas[]`, `StreamSpecification`, `DescribeKinesisStreamingDestination`, CloudTrail/Lambda event-source mappings (optional), `Streams-RequestsCount` usage type in billing. Combination.
- Trigger: [Convention] replica with zero reads for 30 days and no DR tag; stream enabled with zero `GetRecords` activity (billing usage type `Streams-RequestsCount = 0`) for 30 days ([DynamoDB billing codes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-understanding-billing.html)). AWS documents the costs (replicated write units, replica storage) but no idle rule.
- Period: 30 days.
- Action: remove the replica (confirm DR policy) or disable the stream.
- Savings: replicated writes `rWCU/rWRU × price` plus replica storage and capacity; stream cost from billing.

#### D8 — Backup and TTL hygiene

- Checks: PITR and on-demand backups on non-production or unused tables; growing tables with time-bound data and TTL disabled.
- Data: `PointInTimeRecoveryStatus`, `ListBackups` (age, size), `TimeToLiveStatus`, `TableSizeBytes` growth trend (daily snapshots of DescribeTable or CUR `TimedStorage-ByteHrs`), tags, `TimeToLiveDeletedItemCount`. Combination.
- Trigger: [Convention] PITR on dev/test or on D1 tables; on-demand backups older than 90 days; TTL disabled on a table whose size grows monotonically and whose item names/tags suggest expiring data (informational only). AWS documents PITR at $0.20 per GB-month and backups at $0.10 per GB-month ([Provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/)).
- Period: 30–90 days.
- Action: disable PITR where policy allows, delete old backups, enable TTL (deletes are free).
- Savings: `PITR_GB × $0.20 + backup_GB × $0.10`; TTL savings = projected storage reduction × `P_storage`.

#### D9 — Reserved capacity for steady provisioned throughput

- Checks: Standard-class provisioned tables with a steady, high baseline not covered by reserved capacity.
- Data: `ProvisionedRead/WriteCapacityUnits` hourly minima across all Standard provisioned tables in the Region, `DescribeReservedCapacity`, Cost Explorer `GetReservationPurchaseRecommendation` (`DynamoDBCapacityDetails`). Combination.
- Trigger: [AWS] reserved capacity applies to provisioned-mode Standard tables, in 100-unit allocations, 1-year (or 3-year in select Regions), Region-scoped, billed whether used or not ([Reserved capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/reserved-capacity.html)); Cost Explorer and Trusted Advisor `c1z7kmr15n` compute recommendations ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). [Convention] purchase the regional p10 of hourly provisioned units over 60 days, after D3/D4 are resolved.
- Period: 60 days.
- Action: purchase reserved RCUs/WCUs (console/API).
- Savings: `EstimatedMonthlySavingsAmount` from Cost Explorer, or `(P_rcu_h − P_rcu_reserved_effective) × units × H` with the effective rate from the offering's upfront ÷ term hours plus hourly.

### 10. Amazon OpenSearch Service rules

#### O1 — Idle domain

- Checks: a domain receiving no searches and no indexing.
- Data: `SearchRate` and `IndexingRate` (`Sum`, `Period = 3600`), `ClusterUsedSpace`, `Nodes`, `ClusterConfig`, `Created`, tags; optional VPC flow or access logs are not needed. Combination.
- Processing: `searches = Σ SearchRate`, `indexing = Σ IndexingRate` over L; `days_since_activity`.
- Trigger: [Convention] `searches = 0 AND indexing = 0` over L = 14 (health checks from the service itself do not count as searches). AWS publishes no idle rule for OpenSearch; the metrics are documented as operations per minute across nodes ([OpenSearch domain metrics](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-cloudwatchmetrics.html)).
- Guards: domains used purely as cold archives (ISM policies with snapshot retention), domains younger than 14 days, dashboards-only usage (dashboard reads register as searches, so this is already covered).
- Period: 14–30 days.
- Action: take a manual snapshot to S3 and delete the domain; or shrink to the minimum (one small node, no masters) if it must exist.
- Savings: `Σ_nodes P_node × H + masters × P_master × H + warm nodes + InstanceCount × VolumeSize_GB × P_gbm(volume)`; manual snapshot storage in S3 is a small offset.

#### O2 — Over-provisioned data nodes (type or count)

- Checks: data nodes with sustained low CPU, low JVM pressure and plenty of storage.
- Data: `CPUUtilization` (5-min max, domain level, and per `NodeId`), `JVMMemoryPressure` (5-min max), `FreeStorageSpace` (`Sum` and `Minimum`), `SearchLatency`/`IndexingLatency` (p99 or max), `ThreadpoolSearchRejected`/`ThreadpoolWriteRejected`, `Shards.active`, `Nodes`, `ClusterStatus.yellow/red`, `ClusterIndexWritesBlocked`; `ClusterConfig.InstanceType/InstanceCount/ZoneAwarenessConfig`, `EBSOptions`, heap size per instance type (static table). Combination.
- Processing: `cpu_p99`, `jvm_p99`, `storage_used_pct = 1 − Σ FreeStorageSpace_min ÷ total_MiB`; shards per node = `Shards.active ÷ Nodes`; shards per GiB heap; projection for candidate (smaller type or fewer nodes): `cpu_c = cpu_p99 × vCPU_total_cur ÷ vCPU_total_c`, `heap_c` similarly, storage per node must keep ≥ 25% free, shards per node must stay within the 25-per-GiB-heap limit.
- Trigger: [AWS] signs of over-provisioning are sustained CPU below 40%, JVM memory pressure below 50% and storage utilization below 50%; optimal ranges are 60–80% CPU, 65–85% JVM, 70–85% storage ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html)). Tool default: all three hold at p99 over L = 28 AND projections on the candidate stay at or below 70% CPU, 75% JVM and 75% storage (the upper parts of AWS's optimal ranges).
- Guards (any suppresses): CPU max ≥ 80% for 3 consecutive 15-minute periods, JVM ≥ 95% for 3 consecutive minutes, `FreeStorageSpace` min ≤ 20,480 MiB or 25%, rejected thread-pool tasks > 0, `ClusterIndexWritesBlocked = 1`, red/yellow status ([Recommended alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html)); node count must remain a multiple of the AZ count with zone awareness and at least 2 (3 with standby); shard-count and ~1.5 vCPU per shard guidance ([Operational best practices](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html)).
- Period: 28 days (14 minimum).
- Action: `UpdateDomainConfig` to a smaller current-generation type (blue/green deployment, no downtime but double capacity during the change) or fewer nodes; prefer reducing size before count when per-node storage allows.
- Savings: `(InstanceCount_cur × P_node(cur) − InstanceCount_new × P_node(new)) × H + (InstanceCount_cur − InstanceCount_new) × VolumeSize_GB × P_gbm`; OpenSearch RIs from `DescribeReservedInstances` reduce the current-side rate for covered nodes.

#### O3 — Over-allocated EBS storage per node

- Checks: volumes far larger than data plus required headroom.
- Data: `FreeStorageSpace` (`Minimum` per node via `NodeId`, `Sum` domain), `ClusterUsedSpace`, `EBSOptions.VolumeSize/VolumeType/Iops/Throughput`, `InstanceCount`, growth trend (hourly series), ISM retention (not an AWS API; informational). Combination.
- Trigger: [AWS] storage utilization below 50% is a sign of over-provisioning; keep free space above 25% / 20,480 MiB ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [Recommended alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html)). Tool: fire when `storage_used_pct_max < 50%` over L = 28 and 12-month projected usage `< 60%`.
- Period: 28 days plus growth trend.
- Action: reduce `VolumeSize` (gp3 volumes can be resized downward only through a blue/green deployment that creates new nodes; plan with the owner), and apply O6 tiering first for log domains.
- Savings: `InstanceCount × (VolumeSize_cur − VolumeSize_new) × P_gbm(type)` plus any provisioned IOPS/throughput reduction.

#### O4 — Dedicated master misconfiguration

- Checks: dedicated masters on tiny domains, or masters that are oversized.
- Data: `ClusterConfig.DedicatedMasterEnabled/Type/Count`, `InstanceCount`, `MasterCPUUtilization` (5-min max), `MasterJVMMemoryPressure` (5-min max), `Shards.active`, `Nodes`. Combination.
- Trigger: [AWS] dedicated masters are recommended only for domains with three or more data nodes and should not be oversized; three masters is the recommended count; upgrade masters when CPU is sustained at 60% or JVM at 85% ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [Dedicated master nodes](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-dedicatedmasternodes.html)). [Convention] fire "remove masters" when `InstanceCount < 3` and dev/test; fire "downsize masters" when `master_cpu_p99 < 20%` and `master_jvm_p99 < 40%` and a smaller master type supports the shard/node count (AWS's master sizing table keyed by instance count and shard count); fire "reduce count" when `DedicatedMasterCount = 5` without a documented need.
- Guards: production domains with > 10 data nodes or > 10,000 shards keep masters; `MasterReachableFromNode` incidents.
- Period: 28 days.
- Action: `UpdateDomainConfig` (blue/green).
- Savings: `(DedicatedMasterCount × P_master(cur) − new_count × P_master(new)) × H`.

#### O5 — gp2 volumes and previous-generation instance types

- Checks: domains on gp2 or on older instance generations where gp3 / Graviton equivalents exist.
- Data: `EBSOptions.VolumeType`, `ClusterConfig.InstanceType`, `EngineVersion`, Price List for `AmazonES` (instance and storage SKUs), `BurstBalance` (gp2). Configuration + pricing.
- Trigger: [AWS] gp3 is 9.6% cheaper per GB than gp2 and offers a 3,000 IOPS / 125 MiB/s baseline (example $0.122 vs $0.135 per GB-month); Graviton (for example `r6g`, `m6g`, `c6g`, and Graviton3-based types where available) delivers up to 25% better price-performance ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html)). Fire when `VolumeType = gp2` and the instance type supports gp3; fire when a cheaper current-generation type of the same size exists.
- Period: configuration.
- Action: change volume type (no downtime for gp2 → gp3 on supported types) and instance type (blue/green).
- Savings: `InstanceCount × VolumeSize_GB × (P_gbm(gp2) − P_gbm(gp3)) × H/H` (per month) and `InstanceCount × (P_node(cur) − P_node(new)) × H`.

#### O6 — Hot-tier data that should be tiered or deleted

- Checks: large, old, rarely searched indices kept on hot nodes.
- Data: `ClusterUsedSpace`, `FreeStorageSpace`, `SearchRate` trend, `WarmEnabled`/`ColdStorageOptions`, storage growth trend; index-level age and size require the OpenSearch `_cat/indices` API (cluster-level read access, not an AWS API) and ISM policy inspection; tags identifying log/observability domains. Combination.
- Trigger: [AWS] use ISM to roll hot → UltraWarm → cold → delete (rollover at 50 GB or 30 days as a starting point); UltraWarm is cost-effective for large read-only data (around 2.5 TiB and above per the cost guidance) ([OpenSearch cost optimization](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [Operational best practices](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html)). [Convention] fire for log-type domains with ≥ 1 TiB hot storage, monotonic growth, no warm tier and no ISM deletion policy; without cluster access, emit as informational with the storage figures.
- Period: 28 days plus trend.
- Action: enable UltraWarm/cold, add ISM policies with retention; shrink hot nodes afterwards (feeds O2/O3).
- Savings: `migrated_GB × (P_gbm(hot EBS + node share) − P_gbm(warm))` plus deleted data × hot cost; present as a range because node-share attribution is approximate.

#### O7 — Serverless OCU floor and baseline

- Checks: Serverless collections whose minimum OCU configuration or baseline exceeds what the workload needs.
- Data: `SearchOCU`, `IndexingOCU` (`Average`/`Maximum`, account and collection-group level), `SearchRequestRate`, `IngestionRequestRate`, `IngestionDataRate`, `StorageUsedInS3`, `ActiveCollection`; `GetAccountSettings.capacityLimits`, collection-group min/max OCUs, collection `standbyReplicas`, collection type. Combination.
- Processing: `ocu_p50`, `ocu_p99`, `hours_at_min`, request rates by hour, `ocu_hours = Σ (SearchOCU + IndexingOCU) × hours`.
- Trigger: [AWS] billing is per OCU-hour (pricing examples use $0.24) with the first Classic collection billed a 2-OCU minimum (0.5 + 0.5 for dev/test without standby replicas), group minima are maintained and billed even when demand is lower, NextGen collections have no minimum and scale to zero after 10 minutes of inactivity, default group maximum 96 ([Serverless capacity](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-scaling.html), [Collection group capacity limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html), [OpenSearch pricing](https://aws.amazon.com/opensearch-service/pricing/)). [Convention] fire when `hours_at_min ≥ 50%` of L and request rates during those hours are near zero → lower the group minimum (to 0 on NextGen) or disable standby replicas for dev/test; fire when `SearchRequestRate + IngestionRequestRate = 0` for 30 days → delete the collection (storage keeps billing).
- Guards: production collections with latency SLOs (scale-up latency from 0), Classic groups cannot go to 0.
- Period: 14–30 days.
- Action: `UpdateCollectionGroup`/`UpdateAccountSettings` limits; `DeleteCollection` for unused ones.
- Savings: `(min_cur − min_new) × hours_at_min_per_month × P_ocu`, and for deletion `ocu_hours_per_month × P_ocu + StorageUsedInS3_GB × P_managed_storage`.

#### O8 — Commitment coverage

Apply R12 with `es:DescribeReservedInstances`, Cost Explorer `ESInstanceDetails` recommendations and Trusted Advisor check `c1z7kmr14n`; OpenSearch offers 1- and 3-year RIs and is covered by Database Savings Plans ([OpenSearch pricing](https://aws.amazon.com/opensearch-service/pricing/), [Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/), [Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html)). Guard: resolve O2/O5 first so the reservation matches the final instance type.

### 11. Amazon DocumentDB rules

There is no AWS-published idle or rightsizing rule for DocumentDB (no Trusted Advisor check, no Compute Optimizer support); Cost Optimization Hub lists "DocumentDB cluster" among supported resources but documents no criteria ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)). The rules below reuse the RDS/Aurora structure and label thresholds as conventions, anchored to the scale-up guards AWS does publish.

#### C1 — Idle cluster

- Checks: no connections and no operations on any instance.
- Data: per instance `DatabaseConnections` (5-min max), `OpcountersQuery/Insert/Update/Delete/Command` (`Sum`), `CPUUtilization`; cluster `VolumeReadIOPs` + `VolumeWriteIOPs`; `DBClusterMembers`, `Status`, `ClusterCreateTime`, tags. Combination, AND across members.
- Trigger: [Convention] `max_conn = 0` on every member AND `Σ opcounters = 0` over L = 14 (7 days as the Trusted Advisor-style strict variant, 30 for High confidence), modelled on the RDS/Aurora idle definitions ([Trusted Advisor cost optimization checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html), [Idle recommendations](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html)). Metrics per [DocumentDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html).
- Guards: Global Cluster secondaries; clusters stopped already (storage still billed; recommend delete after 30 days as in R10).
- Action: [AWS] stop the cluster (storage, snapshots and backups still billed; restarts after 7 days) or snapshot and delete ([Stopping and starting a cluster](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-stop-start.html)).
- Savings: stop → `Σ_members P_inst × H`; delete → add `VolumeBytesUsed_GB × P_gbm(StorageType) + I/O (Standard) + TotalBackupStorageBilled_GB × P_backup − snapshot cost`. Example prices: `db.r5.large` $0.277 per hour Standard, storage $0.10 per GB-month, I/O $0.20 per million, backup beyond allowance from $0.02 per GB-month ([DocumentDB pricing](https://aws.amazon.com/documentdb/pricing/)).

#### C2 — Over-provisioned instance

- Checks: instance class larger than needed while the cache still fits.
- Data: `CPUUtilization` (5-min max), `FreeableMemory` (5-min min), `BufferCacheHitRatio` and `IndexBufferCacheHitRatio` (5-min min), `SwapUsage` (max), `DatabaseConnections`, `DatabaseCursors`, `NetworkThroughput`, `ReadIOPS`/`WriteIOPS`, `DiskQueueDepth`, `ReadLatency`/`WriteLatency`; `DBInstanceClass` with RAM from the Price List (`AmazonDocDB`), `IsClusterWriter`. Combination.
- Processing: as R2; additionally `cache_used ≈ RAM × 2/3 − (FreeableMemory − RAM/3)` is not directly observable, so project memory by requiring `min(FreeableMemory) − (RAM_cur − RAM_c) ≥ 0.25 × RAM_c` on the candidate (keeps at least 25% freeable after the shrink; convention).
- Trigger: [AWS] scale up when CPU is consistently above 80%, when `FreeableMemory` is frequently below 10% of instance memory, when `BufferCacheHitRatio` is low, and keep swap near zero; one third of RAM is reserved for the engine and two thirds for the buffer cache ([DocumentDB best practices](https://docs.aws.amazon.com/documentdb/latest/developerguide/best_practices.html)). [Convention] downsizing trigger: `cpu_p99 ≤ 40%` AND `BufferCacheHitRatio_p1 ≥ 99%` AND `IndexBufferCacheHitRatio_p1 ≥ 99%` AND `SwapUsage_max ≈ 0` AND projected memory condition above, over L = 28, with the 40% borrowed from the Well-Architected example ([COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html)).
- Guards: any of AWS's scale-up signals in the window; `DBInstanceReplicaLag` growth; a shrink that halves memory while the working set (`VolumeBytesUsed`) exceeds two thirds of the candidate's RAM (cache misses will raise I/O cost on Standard storage).
- Period: 28 days.
- Action: modify instance class one step down (apply during maintenance), monitor `BufferCacheHitRatio` for a week; roll back if it drops.
- Savings: `(P_cur − P_c) × H` per instance (I/O-Optimized rates if `StorageType = iopt1`), minus projected I/O increase on Standard.

#### C3 — Surplus replica instances

- Checks: replicas with no read traffic beyond the HA minimum.
- Data: per replica `DatabaseConnections` (max), `OpcountersQuery` (sum), `CPUUtilization`; `DBClusterMembers` count and `PromotionTier`; tags.
- Trigger: [Convention] cluster with ≥ 2 replicas where a replica has `max_conn = 0` for L = 14; keep one replica for production failover. Replica metrics by `Role = READER` are documented ([DocumentDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html)).
- Action: delete the idle replica.
- Savings: `P_inst(replica) × H`.

#### C4 — Storage configuration mismatch (Standard vs I/O-Optimized)

- Checks: whether I/O charges exceed the I/O-Optimized premium.
- Data: `VolumeReadIOPs` + `VolumeWriteIOPs` (5-min sum), `VolumeBytesUsed`, member classes, `StorageType`, `EngineVersion` (I/O-Optimized requires DocumentDB 5.0 instance-based clusters), Cost Explorer confirmation. Combination.
- Processing: identical to A5 with DocumentDB prices (example `db.r5.large` $0.277 vs $0.3047 per hour; storage $0.10 vs $0.30 per GB-month; I/O $0.20 per million).
- Trigger: [AWS] I/O-Optimized is cost-effective when I/O is more than 25% of cluster spend; switching to it is allowed once per 30 days ([Storage configurations](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-storage-configs.html), [DocumentDB pricing](https://aws.amazon.com/documentdb/pricing/)). Tool: fire in either direction when the alternative is cheaper by more than 10% over L = 30.
- Action: `ModifyDBCluster --storage-type iopt1` (or `standard`).
- Savings: `|cost_std − cost_iopt|` per month.

#### C5 — Backup storage above allowance

- Checks: billed backup storage from long retention or old manual snapshots.
- Data: `TotalBackupStorageBilled`, `BackupRetentionPeriodStorageUsed`, `SnapshotStorageUsed`, `VolumeBytesUsed`, `BackupRetentionPeriod`, `DescribeDBClusterSnapshots` (manual, age), tags.
- Trigger: [AWS] backup storage up to 100% of cluster storage is free, additional storage billed from $0.02 per GB-month ([DocumentDB pricing](https://aws.amazon.com/documentdb/pricing/)). [Convention] `TotalBackupStorageBilled > 0` for 30 days with manual snapshots older than 90 days or retention > 7 days on dev/test.
- Action: delete old snapshots, reduce retention.
- Savings: `reclaimable_GB × P_backup`.

#### C6 — Generation and commitment rules

Apply R8 (Graviton classes such as `db.r6g`/`db.r7g` where supported by the engine version; savings `(P_cur − P_equiv) × H`) and R12 (Database Savings Plans cover DocumentDB; no DocumentDB RIs) ([DocumentDB pricing](https://aws.amazon.com/documentdb/pricing/), [Database Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/)).

### 12. Cross-service rules and ordering

- Evaluate guards before waste rules; a resource with any under-provisioned signal gets no downsizing recommendation (Compute Optimizer's definition of over-provisioned includes "no specification is under-provisioned") ([Tips for right sizing](https://docs.aws.amazon.com/whitepapers/latest/cost-optimization-right-sizing/tips-for-right-sizing-your-workloads.html)).
- De-duplicate per resource in the order delete > stop > mode/class change > rightsizing > storage changes > commitments, and report only the top action's savings while listing the others as alternatives, as Cost Optimization Hub aggregates and de-duplicates ([Cost Optimization Hub](https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html)).
- Commitments last: never recommend reservations for resources that have an open idle/rightsizing finding, and net existing commitments out of savings (FinOps double-counting warning) ([FinOps Rate Optimization](https://www.finops.org/framework/capabilities/rate-optimization/)).
- Suppress recommendations for resources changed in the last 14 days (CloudTrail) and for resources already covered by an identical AWS recommendation unless the tool's evidence differs; in that case show both.
- Every finding carries: rule ID, provenance label, window, statistic, observed values, threshold, confidence, pricing basis, and constraints (quotas such as four DynamoDB mode switches per day, two table-class changes per 30 days, one I/O-Optimized switch per 30 days, 7-day auto-restart).

---

## 13. Summary table (a): Rules

Abbreviations: TA = Trusted Advisor, CO = Compute Optimizer, COH = Cost Optimization Hub, WA = Well-Architected, CC = Cloud Custodian, PL = Price List, H = 730 h. "Conv." marks tool-default thresholds that are conventions, not AWS-published numbers.

| Service | Rule | Data required | Processing needed | Trigger condition | Time period | Recommended action | Savings calculation | Source |
|---|---|---|---|---|---|---|---|---|
| RDS | R1 Idle instance | `DatabaseConnections`, `CPUUtilization`, `Read/WriteIOPS`; status, replica flag, age, tags | 5-min max; days since last connection; p99 CPU; mean IOPS | TA: no connection 7 d. CO: not replica, no connections + low CPU + low IOPS 14 d (no numbers). Conv.: max conn = 0 ∧ p99 CPU < 5% ∧ mean IOPS < 5 | 7 / 14 / 30 d | Snapshot, then stop (≤ 7 d) or delete | Delete: `P_inst×H + storage + IOPS + backup − snapshot`; stop: `P_inst×H` | [TA checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html), [CO idle](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html), [RDS stop](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html) |
| RDS | R2 Over-provisioned instance | CPU, `FreeableMemory`, `SwapUsage`, network, IOPS/throughput, latency, `DiskQueueDepth`, PI swap/`DBLoad`; class specs from PL | p99/max of 5-min maxima; memory used; projection onto candidate class with 80% headroom | WA: max CPU and memory < 40% over 4 weeks. CO: any spec reducible, none under-provisioned (no numbers). Conv.: p99 CPU ≤ 40% ∧ mem ≤ 40% ∧ projections ≤ 80%; guards: swap, credits, latency, DBLoad > vCPU | 14 d min, 28 default, 93 with enhanced metrics | Modify to next smaller current-generation class; enable PI | `(P_cur − P_c)×H` (+ Extended Support delta; RI netting) | [WA COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html), [CO RDS](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html), [Autopilot](https://dl.acm.org/doi/10.1145/3342195.3387524) |
| RDS | R3 Burstable fit | `CPUCreditBalance/Usage`, CPU, class | Hours with credit balance < 10% | Conv.: credit-low hours > 0 → under-provisioned guard; non-burstable with p99 CPU < 20% on dev → t-class candidate | 14 d | Change class | As R2 | [RDS metrics](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html) |
| RDS | R4 Over-allocated storage | `FreeStorageSpace` min, `AllocatedStorage`, growth trend | used % = 1 − free/allocated; 12-month growth fit | CC: > 90% free (< 20% used). Conv.: < 20% used ∧ projected < 50% | 28 d + 180 d trend | Migrate to smaller volume on new instance (RDS cannot shrink) | `(alloc − target)×P_gbm` (+ IOPS) | [CC RDS](https://cloudcustodian.io/docs/aws/resources/rds.html), [Modify settings](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.Settings.html), [CO RDS](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html) |
| RDS | R5 Storage type / IOPS mismatch | IOPS, throughput maxima, `BurstBalance`, `EBS*Balance%`, `StorageType`, `Iops`, `StorageThroughput` | p99/max vs gp3 baseline (3,000/125 or 12,000/500) | io1/io2 with max IOPS ≤ 0.8 × gp3 baseline; gp3 extras unused; gp2 never bursting (0.8 = conv.) | 28 d | Convert to gp3 / remove extra IOPS | `alloc×(P_gbm_cur − P_gbm_gp3) + IOPS delta` | [RDS storage](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html), [CO RDS](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html) |
| RDS | R6 Idle read replica | Replica `DatabaseConnections`, source id, tags | 5-min max over window | Conv.: max conn = 0 for 14 d, no DR tag (CO excludes replicas) | 14–30 d | Delete replica | Full replica cost | [CO idle](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html), [RDS stop](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html) |
| RDS | R7 Multi-AZ on non-prod | `MultiAZ`, env tags | Environment classification | Conv.: Multi-AZ ∧ dev/test | Config | Convert to Single-AZ | `(P_multi − P_single)×H + storage` | [FinOps usage](https://www.finops.org/framework/capabilities/usage-optimization/), [RDS PostgreSQL pricing](https://aws.amazon.com/rds/postgresql/pricing/) |
| RDS | R8 Previous-gen / non-Graviton | Class, engine version, PL | Price compare with `*g` equivalent | Equivalent cheaper and supported | Config | Modify class | `(P_cur − P_equiv)×H` | [CO RDS](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html), [OpenSearch cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html) |
| RDS | R9 Extended Support | Engine version, lifecycle flag, vCPU, CE `ExtendedSupport` usage | EOL calendar lookup; vCPU × hours | Version past standard support (or within 90 d) | Config + 30 d billing | Major-version upgrade | `vCPU×(MultiAZ?2:1)×H×rate` | [Extended Support charges](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html) |
| RDS | R10 Stopped, still paying | Status, CloudTrail stop/start, storage config | Days stopped; restart cycles | AWS: storage/IOPS/backup billed while stopped. Conv.: ≥ 30 d | 30 d (90 d CloudTrail) | Final snapshot, delete | `storage + IOPS + backup − snapshot` | [RDS stop](https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html) |
| RDS | R11 Backup/snapshot waste | Retention, manual snapshots, backup usage types, tags | Snapshot age; backup GB vs allocated | AWS: free up to 100% of storage. Conv.: snapshots > 90 d, retention > 7 on dev | Config + 30 d | Delete/export snapshots, lower retention | `GB × P_backup` | [RDS pricing](https://aws.amazon.com/rds/pricing/) |
| RDS | R12 Commitments | Run hours, CE RI recs, existing RIs/SPs | Coverage; break-even | AWS CE recs (7/30/60 d). FinOps: ~80% waterline; rightsize first | 30–60 d | 1-yr RI or Database Savings Plan | CE `EstimatedMonthlySavingsAmount` or `(P_od − P_ri)×H` | [CE RI API](https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetReservationPurchaseRecommendation.html), [FinOps rate](https://www.finops.org/framework/capabilities/rate-optimization/), [DB Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/) |
| Aurora | A1 Idle cluster | Member connections/CPU, cluster `Volume*IOPs`, members, global-db flags | AND across members | CO: no connections + low CPU + low I/O, 14 d, not global secondary. TA: 7 d no connection. Conv.: max conn = 0 ∧ p99 CPU < 5% | 7 / 14 / 30 d | Stop, delete with snapshot, or Serverless v2 min 0 ACU | `Σ P_inst×H` (+ storage/I/O/backup if deleted) | [CO idle](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html), [Aurora stop](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-cluster-stop-start.html) |
| Aurora | A2 Over-provisioned instance | As R2 + `NetworkThroughput`, `StorageNetworkThroughput`, `BufferCacheHitRatio`, PI OOM kills | As R2 | As R2; guards: OOM, cache hit < 99%, replica lag | 14 / 28 d | Modify class per member | `(P_cur − P_c)×H − ΔI/O cost` | [CO RDS](https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html) |
| Aurora | A3 Surplus readers | Reader connections/CPU, member count, tier | Per-reader max | Conv.: ≥ 2 readers, one with max conn = 0 for 14 d | 14–30 d | Delete reader / replica auto scaling | `P_inst×H` per reader | [Aurora metrics](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html) |
| Aurora | A4 Serverless v2 range | `ServerlessDatabaseCapacity`, `ACUUtilization`, connections, min/max ACU, pause setting, engine version | Hours at floor; hours with no connections; p99 ACU | AWS: billing on capacity; ACUUtil ~100 → raise max; min 0 = auto-pause. Conv.: ≥ 50% hours at floor; ≥ 30% hours no connections | 14–28 d | Lower min / enable auto-pause / raise max | `(min_cur − min_new)×hours_at_floor×P_acu`; `min×idle_hours×P_acu` | [Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html), [Auto-pause](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html) |
| Aurora | A5 Standard vs I/O-Optimized | `Volume*IOPs`, `VolumeBytesUsed`, classes/ACU-hours, `StorageType`, next-allowed time | Monthly I/O; cost under both configs; I/O share | AWS: I/O ≥ 25% of spend → I/O-Optimized; 14 d cost data; no change in 30 d. Conv.: 10% hysteresis for revert | 14 / 30 d | Modify cluster storage type | `abs(cost_std − cost_iopt)` | [Aurora storage](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html), [CO requirements](https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html) |
| Aurora | A6 Serverless v2 candidate | Hourly connections/CPU, member memory, tags | Idle-hour %; burstiness; ACU model | Conv.: ≥ 50% idle hours or burstiness ≥ 5 (non-prod) | 28 d | Convert to Serverless v2 | `Σ P_inst×H − Σ acu_t×P_acu` | [Setting capacity](https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html) |
| Aurora | A7 Backup/backtrack | `TotalBackupStorageBilled`, components, retention, snapshots | Billed GB; snapshot ages | AWS: free to 100% of storage. Conv.: billed > 0 for 30 d + old snapshots | 30 d | Delete/export, lower retention, disable backtrack | `GB × P_backup` | [Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/) |
| Aurora | A8 Gen/Extended Support/RI | As R8, R9, R12 | — | — | — | — | — | [Aurora pricing](https://aws.amazon.com/rds/aurora/pricing/) |
| DynamoDB | D1 Unused table | `Consumed*CapacityUnits` Sum (86400 s), table config | Σ reads, Σ writes | AWS: both = 0 over 30 d. CC: `TableSizeBytes = 0` | 30 d | Back up and delete; else on-demand + no PITR | `(RCU×P + WCU×P)×H + storage + PITR` | [DDB unused](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html), [CC DynamoDB](https://cloudcustodian.io/docs/aws/resources/dynamodb.html) |
| DynamoDB | D2 Unused GSI | GSI `ConsumedReadCapacityUnits` Sum, GSI config | Σ reads on GSI | AWS: reads = 0 over 30 d | 30 d | Delete GSI | GSI capacity + storage | [DDB unused](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html) |
| DynamoDB | D3 Over-provisioned capacity | Consumed/provisioned units (300 s), throttles, auto scaling settings | util = consumed/300 ÷ provisioned; p99; hours at floor | AWS: < 20% over-provisioned, > 80% under; evaluate ≥ 1 month (3 weeks min) | 30 d (21 min) | Set capacity/min to p99 ÷ 0.7 | `Δunits × P_unit_h × H` | [DDB right-sizing](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html) |
| DynamoDB | D4 Capacity mode | Hourly consumed units, provisioned units, mode, throttles | Cost under both modes (simulate auto scaling at 70%) | AWS: on-demand cheaper below ~35% average utilization; 4 switches/day. Conv.: 10–20% margins | 30 d | Switch mode | `abs(cost_prov − cost_od)` | [DDB capacity mode](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html) |
| DynamoDB | D5 Table class | Size bytes, consumed units, class, mode | Storage share; cost under both classes | AWS: Standard-IA when storage ≥ ~50% of cost; 2 changes/30 d. Conv.: 10% hysteresis | 30 d | Change table class | `cost_cur − cost_other` | [DDB table class](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableClass.html) |
| DynamoDB | D6 Auto scaling config | Scalable targets/policies, provisioned series | Floor-binding %; target value | AWS: target 20–90%, scale-in after 15 points. Conv.: no policy with variable load; floor binds ≥ 80%; target < 50 | 30 d | Add/adjust auto scaling | Simulated capacity delta | [DDB auto scaling](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html) |
| DynamoDB | D7 Replicas/streams unused | Per-Region consumed reads, replicas, stream config, `Streams-RequestsCount` | Σ per replica; stream reads | Conv.: zero reads 30 d; stream with zero reads | 30 d | Remove replica / disable stream | Replicated writes + storage | [DDB billing codes](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-understanding-billing.html) |
| DynamoDB | D8 Backup/TTL hygiene | PITR status, backups, TTL status, size trend | Backup age; growth | Conv.: PITR on dev/unused; backups > 90 d; TTL off on growing time-bound data | 30–90 d | Disable PITR, delete backups, enable TTL | `PITR_GB×0.20 + backup_GB×0.10` | [DDB provisioned pricing](https://aws.amazon.com/dynamodb/pricing/provisioned/) |
| DynamoDB | D9 Reserved capacity | Hourly provisioned minima (Standard, provisioned), existing reservations, CE recs | Regional p10 of provisioned units | AWS: Standard provisioned only, 100-unit lots, 1/3 yr. Conv.: after D3/D4 | 60 d | Purchase reserved capacity | CE estimate or `(P_h − P_reserved)×units×H` | [DDB reserved capacity](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/reserved-capacity.html), [TA checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html) |
| OpenSearch | O1 Idle domain | `SearchRate`, `IndexingRate` Sum, config | Σ over window | Conv.: both = 0 over 14 d | 14–30 d | Snapshot and delete / shrink | Nodes + masters + EBS | [OS metrics](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-cloudwatchmetrics.html) |
| OpenSearch | O2 Over-provisioned data nodes | CPU, JVM, `FreeStorageSpace`, latency, rejections, shards, config | p99 of 5-min maxima; storage %; projections; shard limits | AWS: CPU < 40%, JVM < 50%, storage < 50% = over-provisioned; optimal 60–80/65–85/70–85. Guards: alarm thresholds (80% CPU, 95% JVM, 25% free) | 28 d | Smaller type or fewer nodes (blue/green) | `(n_cur×P_cur − n_new×P_new)×H + EBS` | [OS cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [OS alarms](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html), [OS best practices](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html) |
| OpenSearch | O3 Over-allocated EBS | `FreeStorageSpace` per node, `ClusterUsedSpace`, volume config, growth | used %; 12-month projection | AWS: storage < 50% over-provisioned; keep ≥ 25% free. Conv.: projected < 60% | 28 d + trend | Reduce volume size (blue/green) | `n×ΔGB×P_gbm` | [OS cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html) |
| OpenSearch | O4 Dedicated masters | Master config, `MasterCPUUtilization`, `MasterJVMMemoryPressure`, node/shard counts | p99 master CPU/JVM | AWS: masters only for ≥ 3 data nodes, not oversized; upgrade at 60% CPU / 85% JVM. Conv.: remove when < 3 nodes dev; downsize when p99 CPU < 20% ∧ JVM < 40% | 28 d | Remove/downsize masters | `(count×P_cur − count×P_new)×H` | [OS dedicated masters](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-dedicatedmasternodes.html), [OS cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html) |
| OpenSearch | O5 gp2 / previous gen | `VolumeType`, `InstanceType`, PL | Price compare | AWS: gp3 9.6% cheaper; Graviton up to 25% better price-performance | Config | Change volume/instance type | `n×GB×ΔP_gbm`; `n×ΔP_node×H` | [OS cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html) |
| OpenSearch | O6 Hot-tier tiering | Used space, growth, warm/cold flags, index ages (cluster API) | Hot GB by age | AWS: ISM hot → warm → cold → delete; rollover 50 GB/30 d. Conv.: ≥ 1 TiB hot logs, no ISM | 28 d + trend | Enable UltraWarm/cold + ISM | `GB×(P_hot − P_warm)` (range) | [OS cost](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html), [OS best practices](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html) |
| OpenSearch | O7 Serverless OCU floor | `SearchOCU`, `IndexingOCU`, request rates, account/group limits, standby setting | Hours at minimum; p99 OCU | AWS: min OCU billed even if unused; first collection 2 OCU (0.5+0.5 dev); NextGen min 0. Conv.: ≥ 50% hours at min with ~0 requests; zero requests 30 d → delete | 14–30 d | Lower minimum / disable standby / delete | `Δmin×hours×P_ocu`; `ocu_h×P_ocu + storage` | [AOSS scaling](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-scaling.html), [AOSS group limits](https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html) |
| OpenSearch | O8 Commitments | As R12 with `es:DescribeReservedInstances` | — | TA `c1z7kmr14n`; CE `ESInstanceDetails` | 30–60 d | RI / Savings Plan | CE estimate | [TA checks](https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html), [OS pricing](https://aws.amazon.com/opensearch-service/pricing/) |
| DocumentDB | C1 Idle cluster | Member connections, opcounters, CPU; cluster I/O; members | AND across members | Conv.: max conn = 0 ∧ Σ opcounters = 0 over 14 d (7/30 variants) | 7 / 14 / 30 d | Stop (7-d restart) or snapshot and delete | `Σ P_inst×H` (+ storage/I/O/backup) | [DocDB stop](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-stop-start.html), [DocDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html) |
| DocumentDB | C2 Over-provisioned instance | CPU, `FreeableMemory`, cache hit ratios, swap, I/O, latency, class RAM | p99 maxima; memory projection (≥ 25% freeable after shrink) | AWS guards: scale up at CPU > 80%, freeable < 10%, low cache hit, swap > 0. Conv.: p99 CPU ≤ 40% ∧ cache hit ≥ 99% ∧ swap ≈ 0 | 28 d | One class step down, monitor cache hit | `(P_cur − P_c)×H − ΔI/O` | [DocDB best practices](https://docs.aws.amazon.com/documentdb/latest/developerguide/best_practices.html), [WA COST06-BP03](https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html) |
| DocumentDB | C3 Surplus replicas | Replica connections/opcounters, member count | Per-replica max | Conv.: ≥ 2 replicas, one idle 14 d | 14 d | Delete replica | `P_inst×H` | [DocDB metrics](https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html) |
| DocumentDB | C4 Standard vs I/O-Optimized | `Volume*IOPs`, `VolumeBytesUsed`, classes, `StorageType`, version 5.0 | Cost under both configs | AWS: I/O > 25% of spend → I/O-Optimized; 1 switch/30 d. Conv.: 10% hysteresis | 30 d | Modify storage type | `abs(cost_std − cost_iopt)` | [DocDB storage configs](https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-storage-configs.html), [DocDB pricing](https://aws.amazon.com/documentdb/pricing/) |
| DocumentDB | C5 Backup above allowance | `TotalBackupStorageBilled`, retention, snapshots | Billed GB; ages | AWS: free to 100% of storage, then from $0.02/GB-month. Conv.: billed > 0 for 30 d + old snapshots | 30 d | Delete snapshots, lower retention | `GB × P_backup` | [DocDB pricing](https://aws.amazon.com/documentdb/pricing/) |
| DocumentDB | C6 Gen/commitments | As R8, R12 (Savings Plans only) | — | — | — | — | — | [DB Savings Plans](https://aws.amazon.com/savingsplans/database-pricing/) |

## 14. Summary table (b): Data points

| Data point | Source / API | Granularity | Retention | Used by which rules |
|---|---|---|---|---|
| `AWS/RDS CPUUtilization` (instance) | CloudWatch `GetMetricData` | 1 min | 15 d / 63 d (5-min) / 455 d (1-h) | R1, R2, R3, R6, A1, A2, A3, A6 |
| `AWS/RDS DatabaseConnections` | CloudWatch | 1 min | same ladder | R1, R2, R6, A1, A2, A3, A4, A6 |
| `AWS/RDS FreeableMemory`, `SwapUsage` | CloudWatch | 1 min | ladder | R2, A2, A4, A6 |
| `AWS/RDS FreeStorageSpace` | CloudWatch | 1 min | ladder | R4 |
| `AWS/RDS Read/WriteIOPS`, `Read/WriteThroughput`, `Read/WriteLatency`, `DiskQueueDepth` | CloudWatch | 1 min | ladder | R1, R2, R5, A2 |
| `AWS/RDS NetworkReceive/TransmitThroughput`; Aurora `NetworkThroughput`, `StorageNetworkThroughput` | CloudWatch | 1 min | ladder | R2, A2 |
| `AWS/RDS BurstBalance`, `EBSIOBalance%`, `EBSByteBalance%` | CloudWatch | 1 min | ladder | R5 |
| `AWS/RDS CPUCreditUsage/Balance` | CloudWatch | 5 min | 63 d / 455 d | R2 (guard), R3 |
| `AWS/RDS DBLoad*` (PI) and PI counters `os.swap.*`, `os.memory.*`, `db.Users.Connections` | CloudWatch (DBLoad) / `pi:GetResourceMetrics` | 1 min / 1 s | ladder / 7 d free, up to 24 months paid | R1, R2, A2 |
| `AWS/RDS ReplicaLag`, `AuroraReplicaLag` | CloudWatch | 1 min | ladder | R6, A2, A3 |
| Aurora `VolumeBytesUsed`, `VolumeRead/WriteIOPs`, `TotalBackupStorageBilled` (+ components), `BacktrackChangeRecordsStored` | CloudWatch (cluster dimension) | 5 min | 63 d / 455 d | A1, A5, A7 |
| Aurora `ServerlessDatabaseCapacity`, `ACUUtilization` | CloudWatch | 1 min | ladder | A1, A4, A6 |
| Aurora `BufferCacheHitRatio`, `Queries`, `SelectThroughput` | CloudWatch | 1 min | ladder | A2, A3 |
| RDS/Aurora configuration (`DBInstanceClass`, `Engine/Version`, `AllocatedStorage`, `StorageType`, `Iops`, `StorageThroughput`, `MultiAZ`, replica ids, `DBInstanceStatus`, `InstanceCreateTime`, `BackupRetentionPeriod`, PI flags, `EngineLifecycleSupport`, cluster `StorageType`, `ServerlessV2ScalingConfiguration`, `DBClusterMembers`, `GlobalClusterIdentifier`, `IOOptimizedNextAllowedModificationTime`) | `rds:DescribeDBInstances`, `rds:DescribeDBClusters` | Current | n/a | All R and A rules |
| RDS/Aurora snapshots | `rds:DescribeDBSnapshots`, `DescribeDBClusterSnapshots` | Current | n/a | R10, R11, A7 |
| RDS RIs | `rds:DescribeReservedDBInstances` | Current | n/a | R2, R12, A2, A8 |
| `AWS/DynamoDB ConsumedRead/WriteCapacityUnits` (table and GSI) | CloudWatch | 1 min | ladder | D1, D2, D3, D4, D5, D6, D7, D9 |
| `AWS/DynamoDB ProvisionedRead/WriteCapacityUnits` | CloudWatch | 5 min | 63 d / 455 d | D3, D4, D6, D9 |
| `AWS/DynamoDB Read/WriteThrottleEvents`, `ThrottledRequests` | CloudWatch | 1 min | ladder | D3, D4 (guards) |
| `AWS/DynamoDB SuccessfulRequestLatency`, `ReturnedItemCount`, `TimeToLiveDeletedItemCount`, `ReplicationLatency` | CloudWatch | 1 min | ladder | D4 (guard), D7, D8 |
| DynamoDB table configuration (`BillingModeSummary`, `ProvisionedThroughput`, `TableSizeBytes`, `ItemCount`, `TableClassSummary`, GSIs, `Replicas`, `StreamSpecification`, `CreationDateTime`, `DeletionProtectionEnabled`) | `dynamodb:DescribeTable` | Current (size ~6-hourly) | n/a | D1–D9 |
| DynamoDB TTL, PITR, backups | `DescribeTimeToLive`, `DescribeContinuousBackups`, `ListBackups` | Current | n/a | D1, D8 |
| DynamoDB auto scaling settings | `application-autoscaling:DescribeScalableTargets/Policies` | Current | n/a | D3, D4, D6 |
| DynamoDB reserved capacity | `dynamodb:DescribeReservedCapacity` | Current | n/a | D3, D5, D9 |
| `AWS/ES CPUUtilization`, `JVMMemoryPressure` | CloudWatch | 1 min | ladder | O1 (guard), O2 |
| `AWS/ES FreeStorageSpace`, `ClusterUsedSpace`, `Nodes`, `Shards.active` | CloudWatch | 1 min | ladder | O2, O3, O4, O6 |
| `AWS/ES SearchRate`, `IndexingRate`, `Search/IndexingLatency`, `Threadpool*Rejected`, `ClusterIndexWritesBlocked`, `ClusterStatus.*` | CloudWatch | 1 min | ladder | O1, O2, O6 |
| `AWS/ES MasterCPUUtilization`, `MasterJVMMemoryPressure` | CloudWatch | 1 min | ladder | O4 |
| `AWS/ES ReadIOPS/WriteIOPS/throughput`, `BurstBalance` (EBS) | CloudWatch | 5 min | 63 d / 455 d | O3, O5 |
| `AWS/ES Warm*`, `Cold*` metrics | CloudWatch | 1 min | ladder | O6 |
| OpenSearch domain configuration (`ClusterConfig.*`, `EBSOptions.*`, `EngineVersion`, `Created`, `Processing`) | `es:DescribeDomain` | Current | n/a | O1–O6, O8 |
| OpenSearch RIs | `es:DescribeReservedInstances` | Current | n/a | O2, O8 |
| `AWS/AOSS SearchOCU`, `IndexingOCU`, `SearchRequestRate`, `IngestionRequestRate`, `IngestionDataRate`, `StorageUsedInS3`, `ActiveCollection` | CloudWatch | 1 min | ladder | O7 |
| OpenSearch Serverless limits and collections | `aoss:GetAccountSettings`, collection-group APIs, `aoss:BatchGetCollection` | Current | n/a | O7 |
| `AWS/DocDB CPUUtilization`, `DatabaseConnections`, `FreeableMemory`, `SwapUsage`, `BufferCacheHitRatio`, `IndexBufferCacheHitRatio`, `Opcounters*`, `Documents*`, I/O and latency metrics, `DBInstanceReplicaLag` | CloudWatch | 1 min | ladder | C1, C2, C3 |
| `AWS/DocDB VolumeBytesUsed`, `VolumeRead/WriteIOPs`, `TotalBackupStorageBilled` (+ components) | CloudWatch (cluster) | 5 min (I/O aggregated every 20–30 min) | 63 d / 455 d | C1, C4, C5 |
| DocumentDB configuration (`StorageType`, `EngineVersion`, `DBClusterMembers`, `BackupRetentionPeriod`, `ClusterCreateTime`, instance classes) | `rds:DescribeDBClusters/DescribeDBInstances` (engine `docdb`) | Current | n/a | C1–C6 |
| Tags | `tag:GetResources`, per-service list-tags | Current | n/a | R1, R6, R7, R11, A3, A6, A7, D1, D7, D8, O1, O4, C1, C5 (classification and exclusions) |
| Cost and usage by service/usage type | `ce:GetCostAndUsage` | Daily (hourly paid) | 13 months, ~24 h lag | R9, R11, A5, A7, D7, calibration of all savings |
| Resource-level cost | `ce:GetCostAndUsageWithResources` / CUR `line_item_resource_id` | Daily / hourly | 14 d (CE) / as exported (CUR) | Savings calibration, R10, R11 |
| RI / reserved capacity recommendations | `ce:GetReservationPurchaseRecommendation` | Per request | Lookback 7/30/60 d | R12, D9, O8 |
| Prices | `pricing:GetProducts` (AmazonRDS, AmazonDynamoDB, AmazonES, AmazonDocDB) | Current | n/a | All savings calculations |
| Compute Optimizer findings | `compute-optimizer:GetRDSDatabaseRecommendations`, `GetIdleRecommendations` | Daily refresh | 14 d (32/93 paid) lookback | Cross-check for R1, R2, R5, A1, A2, A5 |
| Cost Optimization Hub recommendations | `cost-optimization-hub:ListRecommendations` | Several times daily | n/a | Cross-check for all AWS-covered rules |
| Trusted Advisor check results | `trustedadvisor:ListRecommendationResources` / `support:DescribeTrustedAdvisorCheckResult` | On refresh | n/a | Cross-check for R1, R12, D9, O8, A5 |
| Savings Plans | `savingsplans:DescribeSavingsPlans` | Current | n/a | R12, A8, O8, C6 |
| CloudTrail management events | `cloudtrail:LookupEvents` | Event | 90 d | Window truncation (all), R1, R10, A5 |

## 15. Sources

Official AWS documentation and pricing

- Amazon CloudWatch concepts (retention, metrics, dimensions): https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch_concepts.html
- CloudWatch GetMetricData API: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html
- CloudWatch GetMetricStatistics API: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricStatistics.html
- CloudWatch statistics definitions: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Statistics-definitions.html
- CloudWatch pricing: https://aws.amazon.com/cloudwatch/pricing/
- CloudWatch Retrieve metric data (GetMetricData pricing note): https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/metrics-classic-getdata.html
- CloudWatch anomaly detection: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/CloudWatch_Anomaly_Detection.html
- Cost Explorer GetCostAndUsage API: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetCostAndUsage.html
- Cost Explorer pricing: https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/
- Enabling Cost Explorer: https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html
- Cost Explorer granular data: https://docs.aws.amazon.com/cost-management/latest/userguide/ce-granular-data.html
- Cost Explorer resource-level daily granularity: https://docs.aws.amazon.com/cost-management/latest/userguide/ce-resource-daily.html
- Cost Explorer GetReservationPurchaseRecommendation API: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_GetReservationPurchaseRecommendation.html
- What is the AWS Cost and Usage Report: https://docs.aws.amazon.com/cur/latest/userguide/what-is-cur.html
- CUR 2.0 data dictionary: https://docs.aws.amazon.com/cur/latest/userguide/table-dictionary-cur2.html
- What is AWS Data Exports: https://docs.aws.amazon.com/cur/latest/userguide/what-is-data-exports.html
- AWS Price List overview: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/price-changes.html
- Using the Price List Query API: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/using-price-list-query-api.html
- Price List GetProducts API: https://docs.aws.amazon.com/aws-cost-management/latest/APIReference/API_pricing_GetProducts.html
- Resource Groups Tagging GetResources API: https://docs.aws.amazon.com/resourcegroupstagging/latest/APIReference/API_GetResources.html
- Cost allocation tags: https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/cost-alloc-tags.html
- CloudTrail event history: https://docs.aws.amazon.com/awscloudtrail/latest/userguide/view-cloudtrail-events.html
- Compute Optimizer: viewing Aurora and RDS recommendations: https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-rds-recommendations.html
- Compute Optimizer: viewing idle recommendations: https://docs.aws.amazon.com/compute-optimizer/latest/ug/view-idle-recommendations.html
- Compute Optimizer requirements: https://docs.aws.amazon.com/compute-optimizer/latest/ug/requirements.html
- Compute Optimizer enhanced infrastructure metrics: https://docs.aws.amazon.com/compute-optimizer/latest/ug/enhanced-infrastructure-metrics.html
- Compute Optimizer pricing: https://aws.amazon.com/compute-optimizer/pricing/
- Cost Optimization Hub: https://docs.aws.amazon.com/cost-management/latest/userguide/cost-optimization-hub.html
- Cost Optimization Hub estimated monthly savings: https://docs.aws.amazon.com/cost-management/latest/userguide/coh-estimated-monthly-savings.html
- Trusted Advisor cost optimization checks: https://docs.aws.amazon.com/awssupport/latest/user/cost-optimization-checks.html
- Trusted Advisor overview and support plans: https://docs.aws.amazon.com/awssupport/latest/user/trusted-advisor.html
- Trusted Advisor API: https://docs.aws.amazon.com/awssupport/latest/user/get-started-with-aws-trusted-advisor-api.html
- Performance Insights pricing: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.cost.html
- Performance Insights database load: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.ActiveSessions.html
- Performance Insights maximum CPU: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.Overview.MaxCPU.html
- Performance Insights counter metrics: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights_Counters.html
- Performance Insights API: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_PerfInsights.API.html
- RDS Enhanced Monitoring: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_Monitoring.OS.html
- RDS instance-level metrics: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/rds-metrics.html
- RDS metric dimensions: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/dimensions.html
- RDS DBInstance data type: https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBInstance.html
- RDS DBCluster data type: https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DBCluster.html
- RDS DescribeReservedDBInstances: https://docs.aws.amazon.com/AmazonRDS/latest/APIReference/API_DescribeReservedDBInstances.html
- RDS storage types: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/CHAP_Storage.html
- RDS settings for DB instances (modify): https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_ModifyInstance.Settings.html
- Stopping an RDS DB instance: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/USER_StopInstance.html
- RDS Extended Support charges: https://docs.aws.amazon.com/AmazonRDS/latest/UserGuide/extended-support-charges.html
- RDS pricing: https://aws.amazon.com/rds/pricing/
- RDS for PostgreSQL pricing: https://aws.amazon.com/rds/postgresql/pricing/
- Aurora metrics: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.AuroraMySQL.Monitoring.Metrics.html
- Aurora storage configurations: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/Aurora.Overview.StorageReliability.html
- Aurora Serverless v2 setting capacity: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2.setting-capacity.html
- Aurora Serverless v2 automatic pause: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-serverless-v2-auto-pause.html
- Stopping and starting an Aurora cluster: https://docs.aws.amazon.com/AmazonRDS/latest/AuroraUserGuide/aurora-cluster-stop-start.html
- Aurora pricing: https://aws.amazon.com/rds/aurora/pricing/
- DynamoDB metrics and dimensions: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/metrics-dimensions.html
- DynamoDB cost optimization: unused resources: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_UnusedResources.html
- DynamoDB cost optimization: right-sized provisioning: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_RightSizedProvisioning.html
- DynamoDB cost optimization: table capacity mode: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableCapacityMode.html
- DynamoDB cost optimization: table class: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_TableClass.html
- DynamoDB DescribeTable API: https://docs.aws.amazon.com/amazondynamodb/latest/APIReference/API_DescribeTable.html
- DynamoDB auto scaling: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/AutoScaling.html
- DynamoDB reserved capacity: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/reserved-capacity.html
- DynamoDB billing and usage-type codes: https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/bp-understanding-billing.html
- DynamoDB read-level API actions: https://docs.aws.amazon.com/online-register/latest/data-formats/amazondynamodb.html
- DynamoDB provisioned capacity pricing: https://aws.amazon.com/dynamodb/pricing/provisioned/
- DynamoDB on-demand capacity pricing: https://aws.amazon.com/dynamodb/pricing/on-demand/
- OpenSearch Service cost optimization: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cost-optimization.html
- OpenSearch Service domain metrics: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-cloudwatchmetrics.html
- OpenSearch Service recommended CloudWatch alarms: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/cloudwatch-alarms.html
- OpenSearch Service operational best practices: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/bp.html
- OpenSearch Service dedicated master nodes: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/managedomains-dedicatedmasternodes.html
- OpenSearch Service ClusterConfig API: https://docs.aws.amazon.com/opensearch-service/latest/APIReference/API_ClusterConfig.html
- OpenSearch Service DescribeReservedInstances API: https://docs.aws.amazon.com/opensearch-service/latest/APIReference/API_DescribeReservedInstances.html
- OpenSearch Serverless monitoring (AWS/AOSS metrics): https://docs.aws.amazon.com/opensearch-service/latest/developerguide/monitoring-cloudwatch.html
- OpenSearch Serverless capacity limits: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/serverless-scaling.html
- OpenSearch Serverless collection group capacity limits: https://docs.aws.amazon.com/opensearch-service/latest/developerguide/collection-groups-capacity-limits.html
- OpenSearch Serverless GetAccountSettings API: https://docs.aws.amazon.com/opensearch-service/latest/ServerlessAPIReference/API_GetAccountSettings.html
- OpenSearch Service pricing: https://aws.amazon.com/opensearch-service/pricing/
- Well-Architected Amazon OpenSearch Service Lens, cost optimization: https://docs.aws.amazon.com/wellarchitected/latest/amazon-opensearch-service-lens/cost-optimization.html
- DocumentDB CloudWatch metrics: https://docs.aws.amazon.com/documentdb/latest/developerguide/cloud_watch.html
- DocumentDB best practices: https://docs.aws.amazon.com/documentdb/latest/developerguide/best_practices.html
- DocumentDB stopping and starting a cluster: https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-stop-start.html
- DocumentDB cluster storage configurations: https://docs.aws.amazon.com/documentdb/latest/developerguide/db-cluster-storage-configs.html
- DocumentDB DBCluster API: https://docs.aws.amazon.com/documentdb/latest/developerguide/API_DBCluster.html
- DocumentDB Performance Insights concepts: https://docs.aws.amazon.com/documentdb/latest/developerguide/performance-insights-concepts.html
- DocumentDB pricing: https://aws.amazon.com/documentdb/pricing/
- Database Savings Plans: https://aws.amazon.com/savingsplans/database-pricing/
- Well-Architected Cost Optimization Pillar COST06-BP02: https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_data.html
- Well-Architected Cost Optimization Pillar COST06-BP03: https://docs.aws.amazon.com/wellarchitected/latest/cost-optimization-pillar/cost_type_size_number_resources_metrics.html
- AWS whitepaper, Right Sizing: tips for right sizing your workloads: https://docs.aws.amazon.com/whitepapers/latest/cost-optimization-right-sizing/tips-for-right-sizing-your-workloads.html

Established tools and industry frameworks

- Cloud Custodian AWS common filters (metrics filter, missing-value): https://cloudcustodian.io/docs/aws/resources/aws-common-filters.html
- Cloud Custodian RDS resource: https://cloudcustodian.io/docs/aws/resources/rds.html
- Cloud Custodian DynamoDB resource: https://cloudcustodian.io/docs/aws/resources/dynamodb.html
- Cloud Custodian OpenSearch (elasticsearch) resource: https://cloudcustodian.io/docs/aws/resources/elasticsearch.html
- FinOps Foundation Framework, Usage (Workload) Optimization capability: https://www.finops.org/framework/capabilities/usage-optimization/
- FinOps Foundation Framework, Rate Optimization capability: https://www.finops.org/framework/capabilities/rate-optimization/

Peer-reviewed and preprint research (method support)

- K. Rzadca et al., "Autopilot: workload autoscaling at Google", EuroSys 2020, DOI 10.1145/3342195.3387524: https://dl.acm.org/doi/10.1145/3342195.3387524
- E. Cortez et al., "Resource Central: Understanding and Predicting Workloads for Improved Resource Management in Large Cloud Platforms", SOSP 2017, DOI 10.1145/3132747.3132772: https://dl.acm.org/doi/10.1145/3132747.3132772
- C. Reiss et al., "Heterogeneity and dynamicity of clouds at scale: Google trace analysis", SoCC 2012, DOI 10.1145/2391229.2391236: https://dl.acm.org/doi/10.1145/2391229.2391236
- C. Delimitrou and C. Kozyrakis, "Quasar: Resource-Efficient and QoS-Aware Cluster Management", ASPLOS 2014, DOI 10.1145/2541940.2541941: https://dl.acm.org/doi/10.1145/2541940.2541941
- P. Osypanka and P. Nawrocki, "Resource Usage Cost Optimization in Cloud Computing Using Machine Learning", IEEE Transactions on Cloud Computing, 2022, DOI 10.1109/TCC.2020.3015769: https://ieeexplore.ieee.org/document/9165211/
- S. Majd et al., "Right-Sizing Recommendations (RSR): Cloud Workload Conformal Prediction for VMs", IEEE/WIC WI-IAT 2025, DOI 10.1109/WI-IAT67162.2025.00037: https://ieeexplore.ieee.org/document/11676874/
- A. Khan et al., "Towards Graph-based Cloud Cost Modelling and Optimisation", IEEE COMPSAC 2023, DOI 10.1109/COMPSAC57700.2023.00203: https://ieeexplore.ieee.org/document/10197049/
- M. S. Islam et al., "Anomaly Detection in a Large-Scale Cloud Platform", ICSE-SEIP 2021, DOI 10.1109/ICSE-SEIP52600.2021.00024: https://ieeexplore.ieee.org/document/9402147/
- J. Hochenbaum, O. S. Vallis, A. Kejariwal, "Automatic Anomaly Detection in the Cloud Via Statistical Learning", arXiv:1704.07706, 2017: https://arxiv.org/abs/1704.07706
- C. Qu, R. N. Calheiros, R. Buyya, "Auto-scaling Web Applications in Clouds: A Taxonomy and Survey", ACM Computing Surveys (arXiv:1609.09224): https://arxiv.org/abs/1609.09224

Notes on verification: every AWS page above was fetched during this research; where a page did not contain a claim that circulates in secondary sources (for example a numeric threshold for Compute Optimizer's "low" CPU, a published CUR charge, or Price List API rate limits), the report says so rather than asserting it. Academic papers are cited for methods (percentile-based sizing, seasonality-aware anomaly detection, graph cost models, conformal right-sizing); none of them studies AWS managed databases specifically, and their numeric results should not be transplanted as thresholds.
