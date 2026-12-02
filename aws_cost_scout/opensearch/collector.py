"""Read-only AWS OpenSearch inventory and CloudWatch collection.

No credentials are stored. Supply a boto3 Session to collect(). API failures and
missing telemetry are evidence gaps, never inferred zero activity.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone


DOMAIN_METRICS = {
    'CPUUtilization': 'Maximum', 'JVMMemoryPressure': 'Maximum',
    'FreeStorageSpace': 'Minimum', 'ClusterUsedSpace': 'Maximum',
    'Nodes': 'Minimum', 'Shards.active': 'Maximum',
    'SearchRate': 'Sum', 'IndexingRate': 'Sum',
    'SearchLatency': 'Maximum', 'IndexingLatency': 'Maximum',
    'ThreadpoolSearchRejected': 'Maximum', 'ThreadpoolWriteRejected': 'Maximum',
    'ClusterStatus.red': 'Maximum', 'ClusterStatus.yellow': 'Maximum',
    'ClusterIndexWritesBlocked': 'Maximum', 'MasterCPUUtilization': 'Maximum',
    'MasterJVMMemoryPressure': 'Maximum', 'MasterReachableFromNode': 'Minimum',
    'BurstBalance': 'Minimum',
}
COLLECTION_METRICS = {
    'SearchRequestRate': 'Sum', 'IngestionRequestRate': 'Sum',
    'IngestionDataRate': 'Sum', 'StorageUsedInS3': 'Maximum',
    'ActiveCollection': 'Maximum',
}


def _iso(value):
    return value.astimezone(timezone.utc).isoformat()


def _error(errors, region, operation, exc, resource=None):
    errors.append({'region': region, 'operation': operation,
                   'resource': resource, 'message': str(exc)})


def _pages(client, operation, result_key, token_key='NextToken', **kwargs):
    """Handle both SDK-paginated and manually paginated APIs."""
    while True:
        response = getattr(client, operation)(**kwargs)
        yield from response.get(result_key, [])
        token = response.get(token_key)
        if not token:
            return
        kwargs[token_key] = token


def _metrics(cw, specs, start, end, errors, region, resource):
    """Fetch batches with pagination; preserve raw, timestamp-aligned samples."""
    result = {}
    queries = []
    ids = {}
    for index, (alias, namespace, metric, stat, dimensions, period) in enumerate(specs):
        query_id = f'm{index}'
        ids[query_id] = alias
        result[alias] = {'timestamps': [], 'values': [], 'period': period,
                         'stat': stat, 'status': 'Missing', 'coverage': 0.0,
                         'dimensions': dimensions, 'namespace': namespace,
                         'metric_name': metric}
        queries.append({'Id': query_id, 'ReturnData': True, 'MetricStat': {
            'Metric': {'Namespace': namespace, 'MetricName': metric,
                       'Dimensions': dimensions}, 'Period': period, 'Stat': stat}})
    for offset in range(0, len(queries), 100):
        batch = queries[offset:offset + 100]
        kwargs = {'MetricDataQueries': batch, 'StartTime': start, 'EndTime': end,
                  'ScanBy': 'TimestampAscending', 'MaxDatapoints': 100800}
        try:
            while True:
                response = cw.get_metric_data(**kwargs)
                for item in response.get('MetricDataResults', []):
                    entry = result[ids[item['Id']]]
                    entry['timestamps'].extend(_iso(t) for t in item.get('Timestamps', []))
                    entry['values'].extend(item.get('Values', []))
                    entry['status'] = item.get('StatusCode', 'Unknown')
                    if item.get('Messages'):
                        entry.setdefault('messages', []).extend(item['Messages'])
                token = response.get('NextToken')
                if not token:
                    break
                kwargs['NextToken'] = token
        except Exception as exc:
            _error(errors, region, 'cloudwatch:GetMetricData', exc, resource)
            for query in batch:
                result[ids[query['Id']]]['status'] = 'Error'
    for alias, entry in result.items():
        # Deduplicate page overlap and sort time series; retain all evidence gaps.
        samples = sorted(dict(zip(entry['timestamps'], entry['values'])).items())
        entry['timestamps'] = [t for t, _ in samples]
        entry['values'] = [v for _, v in samples]
        expected = max(1, (end - start).total_seconds() / entry['period'])
        entry['coverage'] = min(1.0, len(samples) / expected)
        if not samples and entry['status'] != 'Error':
            entry['status'] = 'Missing'
        if entry['status'] != 'Complete' or not samples:
            errors.append({'region': region, 'resource': resource,
                           'operation': 'cloudwatch:metric_coverage',
                           'metric': alias, 'message': entry['status']})
    return result


def _discover(cw, metric, errors, region):
    try:
        return list(_pages(cw, 'list_metrics', 'Metrics', Namespace='AWS/AOSS',
                           MetricName=metric))
    except Exception as exc:
        _error(errors, region, 'cloudwatch:ListMetrics', exc, metric)
        return []


def _domain_history(trail, end, errors, region):
    """CloudTrail event history has only 90 days; absent events mean unknown age."""
    history = {}
    for event_name in ('CreateDomain', 'CreateElasticsearchDomain', 'UpdateDomainConfig',
                       'UpdateElasticsearchDomainConfig'):
      try:
        events = _pages(trail, 'lookup_events', 'Events',
                        LookupAttributes=[{'AttributeKey': 'EventName',
                                           'AttributeValue': event_name}],
                        StartTime=end - timedelta(days=90), EndTime=end)
        for event in events:
            detail = json.loads(event.get('CloudTrailEvent', '{}'))
            requested = detail.get('requestParameters') or {}
            name = requested.get('domainName')
            if not name:
                continue
            if detail.get('errorCode'):
                continue
            entry = history.setdefault(name, {'age_days': None, 'configuration_changes': []})
            if event_name.startswith('Create'):
                age = (end - event['EventTime']).total_seconds() / 86400
                if entry['age_days'] is None or age < entry['age_days']:
                    entry['age_days'] = age
            else:
                entry['configuration_changes'].append({'event': event_name, 'time': _iso(event['EventTime'])})
      except Exception as exc:
        _error(errors, region, 'cloudtrail:LookupEvents', exc, event_name)
    return history


def collect(session, regions, days=28):
    """Collect read-only evidence in explicit regions; return JSON-safe snapshot.

    AWS requests are billed where applicable. This function executes only when
    called; importing this module has no network side effects.
    """
    if not 14 <= days <= 63:
        raise ValueError('days must be between 14 and 63 for five-minute metrics')
    end = (datetime.now(timezone.utc) - timedelta(minutes=15)).replace(second=0, microsecond=0)
    end = end.replace(minute=(end.minute // 5) * 5)
    start = end - timedelta(days=days)
    output = {'collected_at': _iso(end), 'lookback_days': days,
              'domains': [], 'collections': [], 'account_metrics': {},
              'reserved_instances': {}, 'account_settings': {},
              'collection_groups': {}, 'errors': []}
    errors = output['errors']
    account = session.client('sts').get_caller_identity()['Account']
    output['account_id'] = account
    for region in regions:
        cw = session.client('cloudwatch', region_name=region)
        es = session.client('opensearch', region_name=region)
        trail = session.client('cloudtrail', region_name=region)
        history = _domain_history(trail, end, errors, region)
        try:
            domains = es.list_domain_names().get('DomainNames', [])
        except Exception as exc:
            _error(errors, region, 'es:ListDomainNames', exc)
            domains = []
        try:
            output['reserved_instances'][region] = list(_pages(
                es, 'describe_reserved_instances', 'ReservedInstances'))
        except Exception as exc:
            _error(errors, region, 'es:DescribeReservedInstances', exc)
        for item in domains:
            name = item['DomainName']
            try:
                config = es.describe_domain(DomainName=name)['DomainStatus']
            except Exception as exc:
                _error(errors, region, 'es:DescribeDomain', exc, name)
                continue
            tags = {}
            try:
                tags = {t['Key']: t['Value'] for t in
                        es.list_tags(ARN=config['ARN']).get('TagList', [])}
            except Exception as exc:
                _error(errors, region, 'es:ListTags', exc, name)
            dims = [{'Name': 'ClientId', 'Value': account},
                    {'Name': 'DomainName', 'Value': name}]
            specs = [(m, 'AWS/ES', m, stat, dims, 300)
                     for m, stat in DOMAIN_METRICS.items()]
            metrics = _metrics(cw, specs, start, end, errors, region, name)
            # Sizing requires per-node evidence: domain aggregates can hide a hot
            # node or an almost-full volume. Discover actual dimension sets.
            node_specs = []
            try:
                for metric_name in ('CPUUtilization', 'JVMMemoryPressure', 'FreeStorageSpace'):
                    for metric in _pages(cw, 'list_metrics', 'Metrics', Namespace='AWS/ES',
                                         MetricName=metric_name, Dimensions=dims):
                        node_dims = metric.get('Dimensions', [])
                        values = {d['Name']: d['Value'] for d in node_dims}
                        if values.get('NodeId') and values.get('DomainName') == name and values.get('ClientId') == account:
                            alias = metric_name + ':' + values['NodeId']
                            stat = 'Minimum' if metric_name == 'FreeStorageSpace' else 'Maximum'
                            node_specs.append((alias, 'AWS/ES', metric_name, stat, node_dims, 300))
            except Exception as exc:
                _error(errors, region, 'cloudwatch:ListMetrics', exc, name)
            node_metrics = _metrics(cw, node_specs, start, end, errors, region, name)
            output['domains'].append({'region': region, 'config': config,
                                      'tags': tags, 'metrics': metrics,
                                      'node_metrics': node_metrics,
                                      'age_days': history.get(name, {}).get('age_days'),
                                      'configuration_changes': history.get(name, {}).get('configuration_changes', []),
                                      'configuration_history_note': 'CloudTrail event history covers at most 90 days; missing history is unknown, not evidence of no changes.'})
        aoss = session.client('opensearchserverless', region_name=region)
        try:
            output['account_settings'][region] = aoss.get_account_settings().get('accountSettings', {})
        except Exception as exc:
            _error(errors, region, 'aoss:GetAccountSettings', exc)
        try:
            summaries = list(_pages(aoss, 'list_collections', 'collectionSummaries', 'nextToken'))
        except Exception as exc:
            _error(errors, region, 'aoss:ListCollections', exc)
            summaries = []
        details = []
        for offset in range(0, len(summaries), 20):
            try:
                response = aoss.batch_get_collection(ids=[c['id'] for c in summaries[offset:offset + 20]])
                details.extend(response.get('collectionDetails', []))
                for failure in response.get('collectionErrorDetails', []):
                    _error(errors, region, 'aoss:BatchGetCollection', failure)
            except Exception as exc:
                _error(errors, region, 'aoss:BatchGetCollection', exc)
        discovered = {m: _discover(cw, m, errors, region)
                      for m in [*COLLECTION_METRICS, 'SearchOCU', 'IndexingOCU']}
        groups = []
        if hasattr(aoss, 'list_collection_groups') and hasattr(aoss, 'batch_get_collection_group'):
            try:
                summaries = list(_pages(aoss, 'list_collection_groups', 'collectionGroupSummaries', 'nextToken'))
                for offset in range(0, len(summaries), 20):
                    response = aoss.batch_get_collection_group(ids=[g['id'] for g in summaries[offset:offset + 20]])
                    groups.extend(response.get('collectionGroupDetails', []))
                    for failure in response.get('collectionGroupErrorDetails', []):
                        _error(errors, region, 'aoss:BatchGetCollectionGroup', failure)
            except Exception as exc:
                _error(errors, region, 'aoss:ListCollectionGroups/BatchGetCollectionGroup', exc)
        else:
            _error(errors, region, 'aoss:ListCollectionGroups', 'Installed SDK lacks collection-group APIs')
        output['collection_groups'][region] = []
        for group in groups:
            specs = []
            for metric_name in ('SearchOCU', 'IndexingOCU'):
                for metric in discovered[metric_name]:
                    dims = metric.get('Dimensions', [])
                    values = {d['Name']: d['Value'] for d in dims}
                    match = (values.get('CollectionGroupId') == group['id'] or
                             values.get('CollectionGroupName') == group['name'])
                    if match and not ({'CollectionId', 'CollectionName', 'IndexName'} & values.keys()) and values.get('ClientId', account) == account:
                        specs.append((metric_name, 'AWS/AOSS', metric_name, 'Average', dims, 300))
                        break
            group_metrics = _metrics(cw, specs, start, end, errors, region, group['id'])
            for missing in {'SearchOCU', 'IndexingOCU'} - group_metrics.keys():
                _error(errors, region, 'cloudwatch:ListMetrics', 'No group-scoped dimension set discovered for ' + missing, group['id'])
            output['collection_groups'][region].append({'config': group, 'metrics': group_metrics})
        account_specs = []
        for name in ('SearchOCU', 'IndexingOCU'):
            for metric in discovered[name]:
                dims = metric.get('Dimensions', [])
                # Never attribute a shared OCU pool to individual collections.
                if {d['Name'] for d in dims} == {'ClientId'} and all(d['Value'] == account for d in dims):
                    account_specs.append((name, 'AWS/AOSS', name, 'Average', dims, 300))
                    break
        output['account_metrics'][region] = _metrics(cw, account_specs, start, end, errors, region, 'account')
        for detail in details:
            tags = {}
            try:
                tags = {t['key']: t['value'] for t in aoss.list_tags_for_resource(resourceArn=detail['arn']).get('tags', [])}
            except Exception as exc:
                _error(errors, region, 'aoss:ListTagsForResource', exc, detail['id'])
            specs = []
            for name, stat in COLLECTION_METRICS.items():
                candidates = []
                for metric in discovered[name]:
                    dims = metric.get('Dimensions', [])
                    values = {d['Name']: d['Value'] for d in dims}
                    matches = (values.get('CollectionId') == detail['id'] or
                               values.get('CollectionName') == detail['name'])
                    if matches and 'IndexName' not in values and values.get('ClientId', account) == account:
                        candidates.append(dims)
                if candidates:
                    dims = min(candidates, key=lambda d: (len(d), str(d)))
                    specs.append((name, 'AWS/AOSS', name, stat, dims, 300))
            metrics = _metrics(cw, specs, start, end, errors, region, detail['id'])
            for missing in set(COLLECTION_METRICS) - metrics.keys():
                errors.append({'region': region, 'resource': detail['id'],
                               'operation': 'cloudwatch:ListMetrics', 'metric': missing,
                               'message': 'No collection-level dimension set discovered; not zero activity'})
            created = detail.get('createdDate')
            age_days = None
            if isinstance(created, datetime):
                age_days = (end - created).total_seconds() / 86400
            elif isinstance(created, (int, float)):
                age_days = (end.timestamp() - created / 1000) / 86400
            output['collections'].append({'region': region, 'config': detail,
                                          'metrics': metrics, 'tags': tags,
                                          'age_days': age_days})
    # boto3 responses can contain datetime and Decimal values.
    return json.loads(json.dumps(output, default=lambda v: _iso(v) if isinstance(v, datetime) else str(v)))
