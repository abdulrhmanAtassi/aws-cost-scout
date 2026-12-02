"""Conservative, offline OpenSearch O1--O8 assessments.

Findings are review prompts, never instructions executed against an account.
CloudWatch absence is unknown, never zero. Dollar savings require a separate
validated, current pricing and candidate-sizing integration.
"""
from datetime import datetime, timezone, timedelta
import math


def _date(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc)
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.replace(tzinfo=result.tzinfo or timezone.utc)
    except (TypeError, ValueError):
        return None


def _percentile(values, p):
    values = sorted(values)
    position = (len(values) - 1) * p
    low = int(position)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (position - low)


def evaluate(snapshot, options=None):
    """Return JSON-safe findings and explicit reasons for unavailable checks.

    Each metric needs timestamps, values, period and status='Complete'. Coverage
    requires 90% of distinct expected buckets and data at both window edges.
    Optional domain age_days and ism_deletion_policy must be externally verified.
    """
    options = options or {}
    minimum_coverage = float(options.get("minimum_coverage", .9))
    if not .9 <= minimum_coverage <= 1:
        raise ValueError("minimum_coverage must be between 0.9 and 1.0")
    cpu_threshold = float(options.get("cpu_p99_threshold", 40))
    jvm_threshold = float(options.get("jvm_p99_threshold", 50))
    storage_threshold = float(options.get("storage_used_fraction_threshold", .5))
    if not 0 < cpu_threshold <= 40 or not 0 < jvm_threshold <= 50 or not 0 < storage_threshold <= .5:
        raise ValueError("Sizing thresholds must be positive and no less conservative than catalog defaults")
    findings, diagnostics = [], []
    end = _date(snapshot.get("collected_at"))
    if end is None:
        return {"findings": [], "diagnostics": [{"reason": "Invalid collected_at"}]}
    days = float(snapshot.get("lookback_days", 0))

    def diagnostic(resource, rule, reason):
        diagnostics.append({"resource": resource, "rule_id": rule, "reason": reason})

    def metric(resource, metrics, name, window, rule):
        data = metrics.get(name, {})
        period = data.get("period", 0)
        if days < window or not isinstance(period, (float, int)) or period <= 0:
            diagnostic(resource, rule, f"{name}: insufficient lookback or invalid period")
            return None
        if data.get("status") != "Complete":
            diagnostic(resource, rule, f"{name}: missing or incomplete metric")
            return None
        timestamps, values = data.get("timestamps", []), data.get("values", [])
        if len(timestamps) != len(values):
            diagnostic(resource, rule, f"{name}: timestamp/value length mismatch")
            return None
        start = end - timedelta(days=window)
        points = {}
        for timestamp, value in zip(timestamps, values):
            timestamp = _date(timestamp)
            if timestamp is not None and start <= timestamp < end:
                if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
                    points[timestamp] = float(value)
        expected = window * 86400 / period
        buckets = {int((t - start).total_seconds() // period) for t in points}
        if not points or len(buckets) / expected < minimum_coverage or min(points) > start + timedelta(seconds=period * 2) or max(points) < end - timedelta(seconds=period * 2):
            diagnostic(resource, rule, f"{name}: less than 90% coverage or missing window edge")
            return None
        return [(t, points[t]) for t in sorted(points)]

    def finding(resource, rule, title, evidence, missing=(), provenance="Convention", review="Review with the workload owner before changing configuration."):
        findings.append({"resource": resource, "rule_id": rule, "title": title,
                         "severity": "informational", "status": "review_required",
                         "provenance": provenance, "evidence": evidence,
                         "missing_data": list(missing), "recommendation": review,
                         "estimated_monthly_savings": None})

    for domain in snapshot.get("domains", []):
        config = domain.get("config", {})
        resource = config.get("ARN") or config.get("DomainName", "unknown-domain")
        metrics, tags = domain.get("metrics", {}), domain.get("tags", {})
        cluster, ebs = config.get("ClusterConfig", {}), config.get("EBSOptions", {})
        environment = str(tags.get("Environment", tags.get("environment", ""))).lower()
        dev = environment in {"dev", "development", "test", "testing", "sandbox"}
        production = not dev
        nodes, volume = cluster.get("InstanceCount", 0), ebs.get("VolumeSize", 0)
        processing = config.get("Processing", False) or config.get("Deleted", False)
        diagnostic(resource, "O2/O3/O4", "Configuration-change history is unverified; current instance/volume settings may not describe the full metric window. Sizing output is informational only.")
        # O1 deliberately requires *complete* zero series: a missing interval can
        # contain real workload, even if 90% coverage would suffice for sizing.
        search = metric(resource, metrics, "SearchRate", 14, "O1")
        indexing = metric(resource, metrics, "IndexingRate", 14, "O1")
        age = domain.get("age_days")
        archive = str(tags.get("archive", tags.get("Archive", ""))).lower() in {"true", "yes", "1"}
        if search is not None and indexing is not None and all(v == 0 for _, v in search + indexing):
            complete = all(len(series) >= math.ceil(14 * 86400 / metrics[name]["period"]) for name, series in (("SearchRate", search), ("IndexingRate", indexing)))
            if age is None or age < 14 or archive or processing or not complete:
                diagnostic(resource, "O1", "Idle review suppressed: unknown/young age, archive, processing, or missing zero-activity intervals")
            else:
                finding(resource, "O1", "No observed search or indexing activity for 14 days", {"lookback_days": 14, "age_days": age}, ["ISM snapshot/retention policy and owner approval", "Current prices and snapshot costs"], review="Confirm archive and retention requirements; consider snapshot and retirement only after owner review.")

        # Health checks use any observed alarm crossing conservatively; 5-minute
        # maxima cannot prove the published consecutive-minute alarm durations.
        guards = {}
        for name in ("ThreadpoolSearchRejected", "ThreadpoolWriteRejected", "ClusterIndexWritesBlocked", "ClusterStatus.red", "ClusterStatus.yellow"):
            series = metric(resource, metrics, name, 28, "O2/O3")
            guards[name] = None if series is None else max(v for _, v in series)
        cpu = metric(resource, metrics, "CPUUtilization", 28, "O2")
        jvm = metric(resource, metrics, "JVMMemoryPressure", 28, "O2")
        free = metric(resource, metrics, "FreeStorageSpace", 28, "O2/O3")
        healthy = all(value == 0 for value in guards.values()) and not processing
        if cpu is None or jvm is None or free is None:
            healthy = False
        else:
            healthy = healthy and max(v for _, v in cpu) < 80 and max(v for _, v in jvm) < 95
            healthy = healthy and volume > 0 and min(v for _, v in free) > max(20480, volume * 1024 * .25)
        # Domain averages can conceal a saturated node. Discoverable node series
        # are checked independently, including their own coverage requirements.
        for alias, data in domain.get("node_metrics", {}).items():
            metric_name = alias.split(":", 1)[0]
            if metric_name not in {"CPUUtilization", "JVMMemoryPressure", "FreeStorageSpace"}:
                continue
            series = metric(resource, {alias: data}, alias, 28, "O2/O3")
            if series is None:
                healthy = False
                continue
            values = [value for _, value in series]
            saturated = (metric_name == "CPUUtilization" and max(values) >= 80
                         or metric_name == "JVMMemoryPressure" and max(values) >= 95
                         or metric_name == "FreeStorageSpace" and min(values) <= max(20480, volume * 1024 * .25))
            if saturated:
                healthy = False
                diagnostic(resource, "O2/O3", f"Sizing review suppressed by per-node health guard: {alias}")
        # Per-node Minimum is a safe worst-node bound; do not sum minima in time.
        used = None
        if free is not None and volume > 0:
            used = max(1 - value / (volume * 1024) for _, value in free)
            if used < 0 or used > 1:
                diagnostic(resource, "O2/O3", "Storage metric inconsistent with configured per-node EBS volume")
                used = None
        if healthy and used is not None and _percentile([v for _, v in cpu], .99) < cpu_threshold and _percentile([v for _, v in jvm], .99) < jvm_threshold and used < storage_threshold:
            finding(resource, "O2", "Low data-node utilization warrants sizing review", {"cpu_p99": _percentile([v for _, v in cpu], .99), "jvm_p99": _percentile([v for _, v in jvm], .99), "worst_node_storage_used_fraction": used}, ["Per-node CPU/JVM, latency and shard inventory", "Candidate vCPU/heap, AZ/standby topology and current prices"], "AWS signals; Convention thresholds", "Validate candidate projections (CPU <=70%, JVM <=75%, storage <=75%) and shard/AZ limits before proposing a resize.")
        if healthy and used is not None and used < storage_threshold:
            finding(resource, "O3", "Low EBS utilization warrants storage review", {"worst_node_storage_used_fraction": used, "volume_gib_per_node": volume, "data_nodes": nodes}, ["12-month growth projection below 60%", "Per-node headroom and supported resize path", "Tiering and retention policies, current storage pricing"], "AWS signal; Convention projection", "Obtain a growth forecast and confirm supported migration/resize operations before selecting a smaller volume.")
        if cluster.get("DedicatedMasterEnabled"):
            master_cpu = metric(resource, metrics, "MasterCPUUtilization", 28, "O4")
            master_jvm = metric(resource, metrics, "MasterJVMMemoryPressure", 28, "O4")
            reachable = metric(resource, metrics, "MasterReachableFromNode", 28, "O4")
            shards = metric(resource, metrics, "Shards.active", 28, "O4")
            master_safe = reachable is not None and min(v for _, v in reachable) >= 1 and not processing
            master_safe = master_safe and shards is not None and not (production and (nodes > 10 or max(v for _, v in shards) > 10000))
            low = master_cpu is not None and master_jvm is not None and _percentile([v for _, v in master_cpu], .99) < 20 and _percentile([v for _, v in master_jvm], .99) < 40
            if master_safe and ((nodes < 3 and dev) or low or cluster.get("DedicatedMasterCount") == 5):
                finding(resource, "O4", "Dedicated masters warrant configuration review", {"data_nodes": nodes, "master_count": cluster.get("DedicatedMasterCount"), "environment": environment}, ["Documented availability needs", "AWS master sizing limits for node/shard count and candidate pricing"], "Convention", "Review master size/count with the owner; production topology and availability requirements take precedence.")
        if ebs.get("VolumeType") == "gp2" and ebs.get("EBSEnabled", True):
            finding(resource, "O5", "Review gp2 to gp3 compatibility and pricing", {"volume_type": "gp2", "instance_type": cluster.get("InstanceType"), "engine_version": config.get("EngineVersion")}, ["DescribeInstanceTypeLimits gp3 compatibility", "Current regional price comparison, IOPS and throughput needs"], "AWS guidance", "Check supported storage options and live prices before proposing gp3 migration.")
        if domain.get("migration_candidate"):
            diagnostic(resource, "O5", "Instance migration candidate needs verified compatibility and live regional prices; no static generation mapping is assumed")
        used_space = metric(resource, metrics, "ClusterUsedSpace", 28, "O6")
        log_domain = any(term in " ".join(str(v).lower() for v in tags.values()) for term in ("logs", "logging", "observability"))
        if used_space is not None and log_domain and not cluster.get("WarmEnabled") and max(v for _, v in used_space) >= 1024 * 1024:
            finding(resource, "O6", "Review hot-tier lifecycle and retention", {"max_used_mib": max(v for _, v in used_space), "warm_enabled": False}, ["Index age, search frequency and ISM deletion policy", "Monotonic growth validation and warm/cold pricing"], "Convention", "Inspect index-level retention and usage before choosing hot/warm/cold placement; no absent ISM policy is inferred.")
        finding(resource, "O8", "Review commitments after workload optimization", {"instance_type": cluster.get("InstanceType"), "data_nodes": nodes}, ["Cost Explorer ESInstanceDetails recommendations", "Reservation coverage and amortized current prices", "Resolve O2/O5 before choosing a commitment"], "AWS guidance", "Review existing reservations and recommendations after finalizing instance type and count; this is not a purchase recommendation.")

    for collection in snapshot.get("collections", []):
        config = collection.get("config", collection)
        resource = config.get("arn") or config.get("id") or config.get("name", "unknown-collection")
        metrics = collection.get("metrics", {})
        search = metric(resource, metrics, "SearchRequestRate", 30, "O7")
        ingest = metric(resource, metrics, "IngestionRequestRate", 30, "O7")
        if search is not None and ingest is not None and all(v == 0 for _, v in search + ingest):
            full = all(len(series) >= math.ceil(30 * 86400 / metrics[name]["period"]) for name, series in (("SearchRequestRate", search), ("IngestionRequestRate", ingest)))
            if full:
                finding(resource, "O7", "No collection request activity observed for 30 days", {"lookback_days": 30, "standby_replicas": config.get("standbyReplicas")}, ["Owner retention and latency SLO requirements", "Managed storage price; OCU cost belongs to shared account/group scope"], "Convention", "Confirm retention and shared capacity dependencies before considering collection retirement.")
    if snapshot.get("collections"):
        diagnostic("serverless-account", "O7", "OCU floor changes require explicit collection-group minima and generation; account capacityLimits are maxima, not minima. No per-collection OCU savings are attributed.")
    for error in snapshot.get("errors", []):
        diagnostics.append({"reason": "Collector error", "detail": error})
    return {"findings": findings, "diagnostics": diagnostics}
