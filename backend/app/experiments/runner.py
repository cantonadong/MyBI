"""Computing an experiment: choose the engine, run the generated SQL, analyse, check health and store an immutable
result snapshot. A database lease keeps one computation per experiment; failures keep the last good result."""
import hashlib
import base64
import json
import zlib
import logging
from contextlib import contextmanager
from dataclasses import replace
from itertools import groupby
from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from time import perf_counter
from uuid import uuid4
from zoneinfo import ZoneInfo

import duckdb
from fastapi import HTTPException
from sqlalchemy import JSON, String, delete, func, or_, select, update

from ..connections import resolve_connection
from ..db import SessionLocal
from ..dynamic import dynamic_slot, next_run, utc_now
from ..models import DynamicSource, ScheduledQuery, Dashboard
from ..query_core import query_cancel, query_result
from ..settings import settings
from . import health as health_checks
from . import bootstrap, stats, assignment as allocation
from .models import Experiment, ExperimentResult, ExperimentSource, MetricDefinition
from .sql_builder import Build, Dialect, Relation, event_quantile, literal, path_literal, quote

logger = logging.getLogger('mylab.experiments')
run_cancels: dict[str, Event] = {}
diagnostic_events: dict[tuple[str, str], Event] = {}
KEEP_INTRADAY_DAYS = 180


def local_now(zone: str) -> datetime:
    return datetime.now(ZoneInfo(zone)).replace(tzinfo=None, microsecond=0)


def parse_local(value) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(str(value)).replace(tzinfo=None)


def analysis_window(experiment: Experiment, end_override: datetime | None = None) -> tuple[datetime, datetime]:
    document = experiment.document
    start = parse_local(document.get('start'))
    if start is None:
        raise HTTPException(422, '请设置实验开始时间')
    now = local_now(document.get('timezone') or 'UTC')
    end = parse_local(document.get('end'))
    cut = min(now, end) if end else now
    if end_override:
        cut = min(cut, end_override)
    if cut <= start:
        raise HTTPException(422, '实验尚未开始，没有可分析的数据')
    return start, cut


def message(error: Exception) -> str:
    if isinstance(error, HTTPException):
        detail = error.detail
        return str(detail.get('message') if isinstance(detail, dict) else detail)[:2000]
    if isinstance(error, duckdb.Error):
        return ('本地计算失败：' + str(error).splitlines()[0])[:2000]
    return str(error)[:2000] or error.__class__.__name__


def used_metrics(session, document: dict) -> dict[str, dict]:
    ids = [value for role in ('primary', 'secondary', 'guardrail') for value in document.get('metrics', {}).get(role, [])]
    found = {item.id: item for item in session.scalars(select(MetricDefinition).where(MetricDefinition.id.in_(ids)))} if ids else {}
    return {value: {'name': found[value].name, 'definition': found[value].definition} for value in dict.fromkeys(ids) if value in found}


def source_payload(item: ExperimentSource) -> dict:
    return {'id': item.id, 'name': item.name, 'kind': item.kind, 'dataset_id': item.dataset_id, 'mapping': item.mapping}


def relations(session, sources: dict[str, dict], compute: str):
    """Pushdown when every dataset is a connected source on the same database; otherwise local snapshots."""
    from ..api.datasets import query_snapshot, snapshot_path
    snapshots = {}
    for source_id, source in sources.items():
        try:
            snapshots[source_id] = query_snapshot(source['dataset_id'], None)
        except HTTPException:
            raise HTTPException(422, f'数据来源“{source["name"]}”的数据集不可用')
    if compute != 'local':
        dynamic = {source_id: session.get(DynamicSource, source['dataset_id']) for source_id, source in sources.items()}
        if all(item and not item.config.get('sync_requires_connection') for item in dynamic.values()):
            try:
                configs = {source_id: resolve_connection(item.config) for source_id, item in dynamic.items()}
            except HTTPException:
                configs = None
            if configs:
                keys = {(config.get('host'), int(config.get('port') or 5432), config.get('database'), config.get('user'), bool(config.get('redshift'))) for config in configs.values()}
                if len(keys) == 1:
                    result = {}
                    for source_id, config in configs.items():
                        renames = (config.get('field_settings') or {}).get('renames') or {}
                        originals = {name.strip(): original for original, name in renames.items()}
                        names = [field['name'] for field in snapshots[source_id].schema_json]
                        if config['mode'] == 'sql':
                            body = config['sql'].strip().rstrip(';').strip()
                            sql = f'({body})'
                        else:
                            sql = quote(config['schema_name']) + '.' + quote(config['object_name'])
                        result[source_id] = Relation(sql, {name: originals.get(name, name) for name in names})
                    first = next(iter(dynamic.values()))
                    return Dialect('redshift' if next(iter(configs.values())).get('redshift') else 'postgres'), result, first.config, {key: None for key in sources}
    if compute == 'warehouse':
        raise HTTPException(422, '仅仓库计算需要全部来源使用同一可用数据库连接，请检查连接或选择本地快照')
    result = {source_id: Relation(f"read_parquet({path_literal(snapshot_path(snapshot))})", {field['name']: field['name'] for field in snapshot.schema_json})
              for source_id, snapshot in snapshots.items()}
    return Dialect('duckdb'), result, None, {source_id: snapshot.id for source_id, snapshot in snapshots.items()}


def run_sql(dialect: Dialect, config, sql: str, consume=None):
    cancellation = query_cancel.get()

    def check():
        if cancellation and cancellation.is_set():
            raise HTTPException(499, '计算已取消或超时')

    def read(headers, rows):
        def stream():
            for i, row in enumerate(rows):
                if i % 256 == 0:
                    check()
                yield row
        value = consume(stream()) if consume else (list(headers), [list(row) for row in stream()])
        check()
        return value

    check()
    if dialect.name != 'duckdb':
        with dynamic_slot():
            check()
            with query_result(config, sql, typed=True, read_only=True) as (result, rows):
                return read(result['headers'], rows)
    from ..api.datasets import query_slots
    with query_slots, duckdb.connect() as connection:
        check()
        connection.execute("SET memory_limit='512MB'")
        connection.execute('SET threads=2')
        finished = Event()
        def watch():
            waited = 0.0
            while not finished.wait(0.2):
                waited += 0.2
                if (cancellation and cancellation.is_set()) or waited > settings.dynamic_timeout_seconds:
                    connection.interrupt()
                    return
        watcher = Thread(target=watch, daemon=True)
        watcher.start()
        try:
            cursor = connection.execute(sql)
            def batches():
                while batch := cursor.fetchmany(2048):
                    yield from batch
            headers = [item[0] for item in cursor.description]
            return read(headers, batches())
        except duckdb.InterruptException:
            raise HTTPException(499, '计算已取消或超时')
        finally:
            finished.set()
            watcher.join()


def number(value) -> float:
    return float(value) if value not in (None, '') else 0.0


def metric_rows(headers: list[str], rows: list[list], layout: dict, segmented: bool) -> tuple[dict, dict]:
    """Rows of metrics_sql → ({segment or '': {'metrics': {metric: {variant: cell}}, 'units': {variant: n}}}, fact max timestamps)."""
    position = {name.lower(): index for index, name in enumerate(headers)}
    out, fact_max = {}, {}
    for row in rows:
        variant = row[position['variant']]
        bucket = out.setdefault(str(row[position['seg']]) if segmented else '', {'metrics': {}, 'units': {}})
        bucket['units'][variant] = number(row[position['units']])
        for item in layout['metrics']:
            bucket['metrics'].setdefault(item['id'], {})[variant] = {name: number(row[position[column]]) for name, column in item['columns'].items()}
        for index, source_id in enumerate(layout['fact_sources']):
            if f'matched{index}' in position:
                matched = bucket.setdefault('matched', {})
                matched[source_id] = matched.get(source_id, 0) + number(row[position[f'matched{index}']])
            value = row[position[f'fmax{index}']]
            if value and (fact_max.get(source_id) or '') < str(value):
                fact_max[source_id] = str(value)
    return out, fact_max


def quantile_groups(build, key, definition, control, config, queries, consume):
    """Same Poisson draws for local frequencies and remote sparse ranks."""
    if event_quantile(definition):
        sql = build.event_quantile_sql(definition)
        queries.append(sql)

        def trials(rows):
            if build.dialect.name == 'duckdb':
                yield from rows
                return
            for *coverage, packed in rows:
                if not packed:
                    yield (*coverage, None, None)
                else:
                    for pair in packed.split(','):
                        yield (*coverage, *pair.split(':', 1))

        def read_events(rows):
            for segment, group in groupby(trials(rows), key=lambda row: str(row[0])):
                cells, matched, latest = bootstrap.event_summary(group, control)
                consume(segment, cells, definition['fact_source_id'], matched, latest)

        run_sql(build.dialect, config, sql, read_events)
        return
    q = float((definition.get('quantile') or {}).get('q') or 0.5)
    single = replace(build, metrics=[(key, definition)], quantile={'q': q})
    grouped = bool(build.segmented or build.aa_salts)
    remote = build.dialect.name != 'duckdb'
    sql, layout = single.metrics_sql()
    queries.append(sql)
    sizes = {}
    if remote:
        _, counts = run_sql(build.dialect, config, sql)
        if not counts:
            return
        requested = []
        for row in counts:
            if query_cancel.get() and query_cancel.get().is_set():
                raise HTTPException(499, '计算已取消或超时')
            segment = str(row[0]) if grouped else ''
            variant, n = row[-2], int(row[-1])
            seed = f'{key}:{segment}' if grouped else key
            sizes[segment, variant] = n
            requested.append(bootstrap.positions(bootstrap.sample_ranks(n, q, seed, variant)))
        single.quantile['positions'] = requested
        sql, layout = single.metrics_sql()
        queries.append(sql)

    def read(rows):
        changed = '两次查询间分组样本量发生变化，请重新计算'
        for segment, group in groupby(rows, key=lambda row: str(row[0]) if grouped else ''):
            seed = f'{key}:{segment}' if grouped else key
            plans = {} if remote else None

            def records():
                for row in group:
                    record = row[1:] if grouped else row
                    if not remote:
                        yield record
                        continue
                    variant, packed, count, matched, latest = record
                    n = int(count)
                    if sizes.pop((segment, variant), None) != n:
                        raise HTTPException(409, changed)
                    plans[variant] = bootstrap.sample_ranks(n, q, seed, variant)
                    indexes = sorted({0} | bootstrap.positions(plans[variant]))
                    values = (packed or '').split(',')
                    if len(values) != len(indexes):
                        raise HTTPException(409, changed)
                    for index, value in zip(indexes, values):
                        yield variant, float(value), index + 1, n, matched if index == 0 else 0, latest
            cells, matched, latest = bootstrap.summarize(records(), q, seed, control, plans)
            consume(segment, cells, layout['fact_sources'][0], matched, latest)
        if sizes:
            raise HTTPException(409, changed)
    run_sql(build.dialect, config, sql, read)


def quantile_metrics(build, metrics, raw_stats, config, control):
    texts = []
    for metric_id, metric in metrics.items():
        definition = metric['definition']
        if definition.get('type') != 'quantile':
            continue

        def store(segment, cells, source, matched, latest):
            raw_stats['metrics'][metric_id] = cells
            raw_stats.setdefault('matched', {})[source] = matched
            if latest:
                raw_stats['fact_max_ts'][source] = max(raw_stats['fact_max_ts'].get(source) or '', latest)

        quantile_groups(build, metric_id, definition, control, config, texts, store)
    return '\n\n'.join(texts)


def prepare(session, experiment: Experiment, end_override: datetime | None = None):
    """Window, metrics, sources, engine and the SQL builder of one computation."""
    document = experiment.document
    start, end = analysis_window(experiment, end_override)
    metrics = used_metrics(session, document)
    assignment_id = document.get('assignment_source_id')
    assignment = session.get(ExperimentSource, assignment_id) if assignment_id else None
    if not assignment or assignment.kind != 'assignment':
        raise HTTPException(422, '请选择分流来源')
    if document.get('slices') or document.get('audience'):
        from .api import assignment_dimensions, dataset_fields
        fields = assignment_dimensions(dataset_fields(session, assignment.dataset_id), assignment.mapping)
        if any(name not in fields for name in document.get('slices', [])) or any(f['column'] not in fields for f in document.get('audience', [])):
            raise HTTPException(422, '请确认曝光前已确定的分流维度')
    source_ids = {assignment.id}
    for metric in metrics.values():
        definition = metric['definition']
        source_ids.add(definition.get('fact_source_id'))
        covariate_id = (definition.get('cuped') or {}).get('metric_id')
        if covariate_id:
            covariate = session.get(MetricDefinition, covariate_id)
            if not covariate or covariate.definition.get('type') != 'mean':
                raise HTTPException(422, '请选择可用的均值指标作为协变量')
            source_ids.add(covariate.definition['fact_source_id'])
            metric['definition'] = {**definition, 'covariate': {key: covariate.definition[key] for key in ('fact_source_id', 'value', 'filters')}}
        if definition.get('type') == 'ratio':
            source_ids.add((definition.get('denominator') or {}).get('fact_source_id') or definition.get('fact_source_id'))
    found = {item.id: item for item in session.scalars(select(ExperimentSource).where(ExperimentSource.id.in_([value for value in source_ids if value])))}
    if any(value not in found for value in source_ids):
        raise HTTPException(422, '指标引用的事实来源不存在')
    sources = {key: source_payload(value) for key, value in found.items()}
    entity = assignment.mapping.get('entity', 'user')
    for source in sources.values():
        mapping = source['mapping']
        if source['kind'] == 'fact' and mapping.get('entity', 'user') != entity:
            if not mapping.get(f'unit:{entity}'):
                raise HTTPException(422, '事实来源缺少分流实体的单元字段')
            source['mapping'] = {**mapping, 'unit': mapping[f'unit:{entity}']}
    dialect, relation_map, config, snapshot_ids = relations(session, sources, document.get('stats', {}).get('compute', 'auto'))
    variants = [item['key'] for item in document.get('variants', [])]
    build = Build(dialect, relation_map, {**sources, 'assignment': sources[assignment.id]}, experiment.key, variants, start, end,
                  document.get('stats', {}).get('multiple_exposure', 'exclude'), [(key, value['definition']) for key, value in metrics.items() if value['definition'].get('type') != 'quantile'])
    build.planned_end = parse_local(document.get('end'))
    build.audience = document.get('audience', [])
    return start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build


def input_hash(session, experiment, prepared):
    start, end, metrics, _, sources, dialect, _, snapshots, build = prepared
    if dialect.name != 'duckdb':
        timestamps = {key: session.get(DynamicSource, value['dataset_id']).last_run_at for key, value in sources.items()}
        if not all(timestamps.values()):
            return None
    else:
        timestamps = {}
    values = ['sequential-v2', 'quantile-bootstrap-v3', experiment.key, experiment.status, experiment.version, start, end, metrics, sources, dialect.name,
              snapshots, timestamps, allocation.read(session).get('version'), build.health_sql(),
              build.metrics_sql()[0] if build.metrics else '', {key: rel.sql for key, rel in build.relations.items()}]
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def segment_results(build, metrics, document, config):
    """Combine metrics by segment without adding the same exposed units twice."""
    buckets, queries = {}, []
    if build.metrics:
        sql, layout = build.metrics_sql()
        queries.append(sql)
        headers, rows = run_sql(build.dialect, config, sql)
        buckets = metric_rows(headers, rows, layout, True)[0]
    control = next((v['key'] for v in document['variants'] if v.get('is_control')), build.variants[0])
    for key, metric in metrics.items():
        definition = metric['definition']
        if definition.get('type') != 'quantile':
            continue
        def store(segment, cells, source, matched, latest):
            bucket = buckets.setdefault(segment, {'metrics': {}, 'units': {v: c.get('units', c['n']) for v, c in cells.items()}})
            bucket['metrics'][key] = cells

        quantile_groups(build, key, definition, 'a' if build.aa_salts else control, config, queries, store)
    return buckets, '\n\n'.join(queries)


def warehouse_results(build, metrics, control, config, audit=None):
    """Return one row per arm and segment, including diagnostics in the overall query."""
    columns, joins, quantiles = [], [], []
    grouped = build.segmented
    if not grouped:
        arms = ' UNION ALL '.join(f'SELECT CAST({literal(v)} AS VARCHAR(2048)) AS variant' for v in build.variants)
        first = literal(build.variants[0])
        # Only unknown labels need escaping. Daily records inherit the arm from the join.
        record = """kind || ':' || CAST(CAST(value AS BIGINT) AS VARCHAR(32)) || ':' ||
CASE WHEN kind = 'unknown' THEN REPLACE(REPLACE(label, '%', '%25'), ',', '%2C') ELSE COALESCE(day, '') END"""
        packed = build.dialect.ordered_values(record, 'kind, day, label')
        joins.append(f"""({arms}) a LEFT JOIN (
SELECT CASE WHEN kind IN ('units','daily') THEN label ELSE {first} END AS arm, {packed} AS diagnostics
FROM ({build.health_sql()}) h GROUP BY 1
) d ON d.arm = a.variant""")
        columns.extend(['a.variant AS arm', 'd.diagnostics'])
        if audit:
            joins.append(f'CROSS JOIN ({audit[0]}) audit_counts')
            columns.extend(['audited_count', 'audited_errors'])
    layout = None
    if build.metrics:
        sql, layout = build.metrics_sql()
        joins.append(f'({sql}) m' if grouped else f'LEFT JOIN ({sql}) m ON m.variant = a.variant')
        columns.append('m.*')
    for key, metric in metrics.items():
        definition = metric['definition']
        if definition.get('type') != 'quantile':
            continue
        if event_quantile(definition):
            sql = build.event_quantile_sql(definition)
        else:
            q = (definition.get('quantile') or {}).get('q', 0.5)
            sql, _ = replace(build, metrics=[(key, definition)], quantile={'q': q, 'cluster': True}).metrics_sql()
        alias = f'q{len(quantiles)}'
        if not joins:
            joins.append(f'({sql}) {alias}')
            columns.extend([f'{alias}.variant AS variant', f'{alias}.seg AS seg'])
        else:
            base = 'm' if layout else 'q0'
            on = f'{alias}.variant = {base}.variant AND {alias}.seg = {base}.seg' if grouped else f'{alias}.variant = a.variant'
            joins.append(f'LEFT JOIN ({sql}) {alias} ON {on}')
        columns.extend(f'{alias}.{field} AS {alias}_{field}' for field in ('units', 'matched', 'events', 'latest', 'draws_packed'))
        quantiles.append((alias, key, definition))
    sql = 'SELECT ' + ', '.join(columns) + ' FROM ' + '\n'.join(joins)
    headers, rows = run_sql(build.dialect, config, sql)
    headers = [h.lower() for h in headers]
    records = [dict(zip(headers, row)) for row in rows]
    health_rows = []
    if not grouped:
        for row in records:
            for item in (row['diagnostics'] or '').split(','):
                if item:
                    kind, count, data = item.split(':', 2)
                    label = data.replace('%2C', ',').replace('%25', '%') if kind == 'unknown' else row['arm']
                    health_rows.append((kind, label, data or None, count))
        if audit:
            audit[1].update(count=int(records[0]['audited_count']), errors=int(records[0]['audited_errors']))
    buckets, latest = {}, {}
    if layout:
        buckets, latest = metric_rows(headers, [r for r in rows if r[headers.index('variant')] is not None], layout, grouped)
    if grouped and quantiles:
        records.sort(key=lambda r: str(r['seg']))
    for alias, key, definition in quantiles:
        source = definition['fact_source_id']
        for seg, group in groupby(records, key=lambda r: str(r.get('seg', ''))):
            trials = []
            matches = 0
            for row in group:
                units = row[alias + '_units']
                if units is None:
                    continue
                matches += int(row[alias + '_matched'])
                n = row[alias + '_matched'] if event_quantile(definition) else units
                prefix = (seg, row['variant' if grouped else 'arm'], units, n, row[alias + '_events'], row[alias + '_latest'])
                packed = row[alias + '_draws_packed']
                if packed:
                    trials.extend((*prefix, *pair.split(':', 1)) for pair in packed.split(','))
                else:
                    trials.append((*prefix, None, None))
            cells, _, timestamp = bootstrap.event_summary(trials, control)
            if not event_quantile(definition):
                for cell in cells.values():
                    cell.pop('events')
            bucket = buckets.setdefault(seg, {'metrics': {}, 'units': {v: c['units'] for v, c in cells.items()}})
            bucket['metrics'][key] = cells
            if not grouped:
                bucket.setdefault('matched', {})[source] = matches
                if timestamp:
                    latest[source] = max(latest.get(source) or '', timestamp)
    return buckets, latest, health_rows, sql


def compute(session, experiment: Experiment, end_override: datetime | None = None, with_slices=True, prepared=None) -> dict:
    document = experiment.document
    start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build = prepared or prepare(session, experiment, end_override)
    control = next((v['key'] for v in document['variants'] if v.get('is_control')), build.variants[0])
    assignment_check = allocation.reconcile(session, experiment, build, config, run_sql)
    remote = dialect.name != 'duckdb'
    if remote:
        buckets, latest, rows, metrics_sql = warehouse_results(build, metrics, control, config, assignment_check)
        health_sql = ''
        assignment_check = assignment_check[1] if assignment_check else None
    else:
        health_sql = build.health_sql()
        headers, rows = run_sql(dialect, config, health_sql)
    raw_health = {'units': {}, 'unknown': {}, 'daily': [], 'multi': 0, 'all': 0, 'before_start': 0, 'max_ts': None}
    for kind, label, day, value in rows:
        if kind == 'units':
            raw_health['units'][label] = number(value)
        elif kind == 'unknown':
            raw_health['unknown'][label] = number(value)
        elif kind == 'daily':
            raw_health['daily'].append({'day': day, 'variant': label, 'n': number(value)})
        elif kind == 'max_ts':
            raw_health['max_ts'] = day
            raw_health['keyed'] = number(value)
        else:
            raw_health[kind] = number(value)
    raw_health['assignment'] = assignment_check
    slice_sql = {}
    if remote:
        raw_stats = buckets.get('', {'metrics': {}})
        raw_stats.update(units=raw_health['units'], fact_max_ts=latest)
    else:
        raw_stats = {'metrics': {}, 'units': raw_health['units'], 'fact_max_ts': {}}
        metrics_sql = ''
        if build.metrics:
            metrics_sql, layout = build.metrics_sql()
            headers, rows = run_sql(dialect, config, metrics_sql)
            buckets, raw_stats['fact_max_ts'] = metric_rows(headers, rows, layout, False)
            raw_stats.update(buckets.get('', {}))
        quantile_sql = quantile_metrics(build, metrics, raw_stats, config, control)
        if quantile_sql:
            metrics_sql = '\n\n'.join(filter(None, [metrics_sql, quantile_sql]))
    if with_slices:
        for name in document.get('slices', [])[:5]:
            sliced = replace(build, slice_field=name)
            if remote:
                buckets, _, _, slice_sql[name] = warehouse_results(sliced, metrics, control, config)
            else:
                buckets, slice_sql[name] = segment_results(sliced, metrics, document, config)
            raw_stats.setdefault('slices', {})[name] = buckets
    return {'start': start, 'end': end, 'engine': dialect.name, 'metrics': metrics, 'sources': sources, 'snapshot_ids': snapshot_ids,
            'raw_stats': raw_stats, 'raw_health': raw_health, 'sql': {'health': health_sql, 'metrics': metrics_sql, 'slices': slice_sql}}


def analyse(document: dict, metrics: dict, raw_stats: dict, raw_health: dict, previous: dict | None, end: datetime, running: bool, overrides=None):
    analysis = stats.analyze(document, metrics, raw_stats, previous, overrides)
    health = health_checks.checks(document, raw_health, analysis, raw_stats, end, running)
    analysis['is_aa'] = bool(document.get('is_aa'))
    analysis['global_holdout'] = bool(document.get('global_holdout') and (raw_health.get('assignment') or {}).get('count'))
    analysis['summary'] = stats.summarize(analysis, health)
    if raw_stats.get('slices'):
        analysis['slices'] = stats.slices(document, metrics, raw_stats['slices'], overrides)
    return analysis, health


def pack_sql(statements):
    raw = json.dumps(statements, ensure_ascii=False, separators=(',', ':')).encode()
    if len(raw) < 1024 or len(raw) > 32 * 1024 * 1024:
        return {'sql': statements}
    return {'sql_zlib': base64.b64encode(zlib.compress(raw, 3)).decode('ascii')}


def unpack_sql(inputs):
    if not inputs.get('sql_zlib'):
        return inputs.get('sql') or {}
    decoder = zlib.decompressobj()
    raw = decoder.decompress(base64.b64decode(inputs['sql_zlib']), 32 * 1024 * 1024 + 1)
    if not decoder.eof:
        raise HTTPException(422, 'Invalid SQL snapshot')
    return json.loads(raw)


def previous_result(session, experiment_id, result_id):
    # Trend slices can dominate a snapshot. Neither repeated looks nor alerts use them.
    r = ExperimentResult
    analysis = (func.json_remove(r.analysis, '$.slices', type_=JSON)
                if session.get_bind().dialect.name == 'sqlite' else r.analysis)
    row = session.execute(select(analysis, r.health).where(r.id == result_id, r.experiment_id == experiment_id)).first()
    return {'analysis': row[0], 'health': row[1]} if row else {}


def sequential_keys(experiment, computed):
    """Identify comparable looks independently for each metric, excluding display settings and new data."""
    doc = experiment.document
    settings = doc.get('stats', {})
    if settings.get('test', 'sequential') != 'sequential':
        return {}
    common = [experiment.key, experiment.status == 'draft', computed['start'], doc.get('timezone'), doc.get('audience'),
              [(v['key'], v.get('is_control', False)) for v in doc['variants']],
              [settings.get(k) for k in ('cuped', 'alpha', 'planned_units', 'multiple_exposure')]]
    sources = {key: [src['dataset_id'], src['mapping']] for key, src in computed['sources'].items()}
    keys = {}
    for key, metric in computed['metrics'].items():
        definition = {k: v for k, v in metric['definition'].items() if k not in ('format', 'tags')}
        ids = {doc['assignment_source_id'], definition['fact_source_id']}
        for part in ('denominator', 'covariate'):
            source = (definition.get(part) or {}).get('fact_source_id')
            if source:
                ids.add(source)
        values = [common, definition, {i: sources[i] for i in ids}]
        if definition.get('type') == 'quantile':
            values.append('quantile-bootstrap-v3')
        keys[key] = hashlib.sha256(json.dumps(values, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()
    return keys


def store(experiment_id: str, kind: str, end_override: datetime | None = None, previous_analysis: dict | None = None, *, token: str | None = None) -> tuple[str, dict, list]:
    """Computes and saves one result. Backfill passes the cut-off and the previous day's analysis (sequential p-values only
    decrease along the chain) and skips slices."""
    started = perf_counter()
    backfill = kind == 'backfill'
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        prepared = prepare(session, experiment, end_override)
        fingerprint = input_hash(session, experiment, prepared) if not backfill else None
        computed = compute(session, experiment, end_override, with_slices=not backfill, prepared=prepared)
        document = experiment.document
        keys = sequential_keys(experiment, computed)
        if keys and not backfill and previous_analysis is None and experiment.latest_result_id:
            previous_analysis = previous_result(session, experiment_id, experiment.latest_result_id).get('analysis')
        status = experiment.status
    previous = previous_analysis or {}
    earlier = parse_local(previous.get('sequential_end'))
    compatible = {key for key, value in keys.items() if earlier and earlier <= computed['end']
                  and previous.get('sequential_keys', {}).get(key) == value}
    prior = [row for row in previous.get('comparisons', []) if row.get('p_sequential') is not None]
    history = {'comparisons': [row for row in prior if row['metric'] in compatible]}
    analysis, health = analyse(document, computed['metrics'], computed['raw_stats'], computed['raw_health'], history,
                               computed['end'], status == 'running' and not backfill)
    if keys:
        analysis['sequential_keys'] = keys
        analysis['sequential_end'] = computed['end'].isoformat()
        reset = {row['metric'] for row in prior} - compatible
        for row in analysis['comparisons']:
            if row['metric'] in reset:
                row['flags'].append('sequential_reset')
    sql_text = computed['sql']['health'] + computed['sql']['metrics']
    inputs = {'design': {k:v for k,v in document.items() if k != 'notify'}, 'key': None, 'metrics': computed['metrics'], 'sources': computed['sources'], 'source_names': {key: value['name'] for key, value in computed['sources'].items()}, 'snapshot_ids': computed['snapshot_ids'],
              'start': computed['start'].isoformat(), 'analysis_end': computed['end'].isoformat(), **pack_sql(computed['sql']),
              'sql_hash': hashlib.sha256(sql_text.encode()).hexdigest(), 'input_hash': fingerprint}
    with SessionLocal.begin() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        if token and (experiment.lease_token != token or not experiment.computing):
            raise HTTPException(409, '计算任务已过期')
        cancellation = query_cancel.get()
        if cancellation and cancellation.is_set():
            raise HTTPException(499, '计算已取消或超时')
        inputs['key'] = experiment.key
        result = ExperimentResult(experiment_id=experiment_id, as_of=utc_now(), kind=kind, engine=computed['engine'], inputs=inputs,
                                  stats={**computed['raw_stats'], 'health': computed['raw_health']}, analysis=analysis, health=health,
                                  duration_seconds=perf_counter() - started)
        session.add(result)
        session.flush()
        if token and not backfill:
            published = session.execute(update(Experiment).where(
                Experiment.id == experiment_id, Experiment.lease_token == token,
                Experiment.lease_until > utc_now()).values(latest_result_id=result.id, last_error=None)
                .execution_options(synchronize_session='fetch'))
            if published.rowcount != 1:
                raise HTTPException(409, '计算任务已过期')
        prune(session, experiment_id, result.id)
        if cancellation and cancellation.is_set():
            raise HTTPException(499, '计算已取消或超时')
        return result.id, analysis, health


def daily_results(experiment_id, anchor=None):
    end = ExperimentResult.inputs['analysis_end'].as_string()
    day = func.substr(func.coalesce(func.nullif(end, ''), func.cast(ExperimentResult.created_at, String)), 1, 10)
    rank = func.row_number().over(partition_by=day, order_by=(ExperimentResult.created_at.desc(), ExperimentResult.id.desc()))
    query = select(ExperimentResult.id, end.label('end'), day.label('day'), rank.label('rank')).where(
        ExperimentResult.experiment_id == experiment_id)
    if anchor is not None:
        # Include later backfills of older days, but never a newer run than the tile's scorecard.
        cutoff = (anchor.inputs or {}).get('analysis_end')
        if cutoff:
            query = query.where((day < cutoff[:10]) | (ExperimentResult.id == anchor.id))
        query = query.where((ExperimentResult.created_at <= anchor.created_at) |
                            (ExperimentResult.kind == 'backfill') | (ExperimentResult.id == anchor.id))
    return query.subquery()


def prune(session, experiment_id: str, keep_id: str):
    """Keep the last result of each analysis day, final / decided ones and everything recent; drop other intraday results."""
    cutoff = utc_now() - timedelta(days=KEEP_INTRADAY_DAYS)
    experiment = session.get(Experiment, experiment_id)
    decided = (experiment.document.get('decision') or {}).get('result_id') if experiment else None
    # No old results means no pruning. Avoid loading historical SQL and sufficient statistics on every run.
    old = session.scalar(select(ExperimentResult.id).where(ExperimentResult.experiment_id == experiment_id, ExperimentResult.created_at < cutoff).limit(1))
    if not old:
        return
    daily = daily_results(experiment_id)
    protected = {keep_id, decided, experiment.latest_result_id if experiment else None} - {None}
    session.execute(delete(ExperimentResult).where(
        ExperimentResult.id.in_(select(daily.c.id).where(daily.c.rank > 1)),
        ExperimentResult.id.not_in(protected), ExperimentResult.kind != 'final',
        ExperimentResult.created_at < cutoff).execution_options(synchronize_session=False))


BACKFILL_DAYS = 180


def backfill(experiment_id: str, cancellation: Event, token: str | None = None) -> int:
    """One result per past day (cut-off at local midnight) that has none yet, oldest first, so the trend covers the
    whole run. The latest result is left as it is."""
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        start, end = analysis_window(experiment)
        daily = daily_results(experiment_id)
        existing = dict(session.execute(select(daily.c.day, daily.c.id).where(daily.c.rank == 1)).all())
    days, day = [], datetime.combine(start.date() + timedelta(days=1), datetime.min.time())
    while day <= end and len(days) < BACKFILL_DAYS:
        days.append(day)
        day += timedelta(days=1)
    previous, done = None, 0
    for cut in days:
        if cancellation.is_set():
            raise HTTPException(499, '计算已取消或超时')
        label = cut.date().isoformat()
        if label in existing:
            previous = existing[label]
            continue
        if isinstance(previous, str):
            with SessionLocal() as session:
                previous = previous_result(session, experiment_id, previous).get('analysis')
        _, previous, _ = store(experiment_id, 'backfill', cut, previous, token=token)
        done += 1
    return done


LEASE_DURATION = timedelta(seconds=settings.dynamic_timeout_seconds * 2 + 120)


def claim(experiment_id: str, due_only=False) -> str:
    now = utc_now()
    token = str(uuid4())
    conditions = [Experiment.id == experiment_id, ~Experiment.computing]
    if due_only:
        conditions.append(Experiment.next_run_at <= now)
    with SessionLocal.begin() as session:
        updated = session.execute(update(Experiment).where(*conditions).values(lease_token=token, lease_until=now + LEASE_DURATION))
        if updated.rowcount != 1:
            if not session.get(Experiment, experiment_id):
                raise HTTPException(404, '实验不存在')
            raise HTTPException(409, '实验正在计算，请稍后再试')
    return token


def release(experiment_id: str, token: str, **values):
    with SessionLocal.begin() as session:
        return session.execute(update(Experiment).where(Experiment.id == experiment_id, Experiment.lease_token == token)
                               .values(lease_token=None, lease_until=None, **values)).rowcount == 1


def renew_lease(experiment_id, token, finished, cancellation):
    # A backfill or a multi-metric calculation can span many individual query timeouts.
    while not finished.wait(60):
        try:
            with SessionLocal.begin() as session:
                changed = session.execute(update(Experiment).where(
                    Experiment.id == experiment_id, Experiment.lease_token == token, Experiment.computing
                ).values(lease_until=utc_now() + LEASE_DURATION))
                if not changed.rowcount:
                    cancellation.set()
                    return
        except Exception:
            logger.exception('Unable to renew experiment lease %s', experiment_id)


def execute(experiment_id: str, token: str, kind: str, cancellation: Event):
    context = query_cancel.set(cancellation)
    started = perf_counter()
    finished = Event()
    upcoming = None
    try:
        Thread(target=renew_lease, args=(experiment_id, token, finished, cancellation), daemon=True).start()
        with SessionLocal() as session:
            experiment = session.get(Experiment, experiment_id)
            if not experiment or experiment.lease_token != token:
                return
            schedule = experiment.document.get('schedule') or {}
            if schedule.get('enabled') and experiment.status == 'running':
                try:
                    upcoming = next_run(schedule)
                except ValueError:
                    logger.warning('Invalid schedule for experiment %s', experiment_id)
            before = previous_result(session, experiment_id, experiment.latest_result_id) if kind != 'backfill' and experiment.latest_result_id else None
        if cancellation.is_set():
            raise HTTPException(499, '计算已取消或超时')
        if kind == 'backfill':
            backfill(experiment_id, cancellation, token)
            release(experiment_id, token, last_run_at=utc_now(), duration_seconds=perf_counter() - started, last_error=None)
            return
        result_id, analysis, health = store(experiment_id, kind, previous_analysis=before and before['analysis'], token=token)
        if not release(experiment_id, token, last_run_at=utc_now(), duration_seconds=perf_counter() - started,
                       last_error=None, next_run_at=upcoming):
            return
        try:
            from .notify import after_result
            after_result(experiment_id, kind, before, analysis, health, result_id)
        except Exception:
            logger.exception('Experiment %s notification failed', experiment_id)
    except Exception as error:
        if not isinstance(error, (HTTPException, duckdb.Error)):
            logger.exception('Experiment %s computation failed', experiment_id)
        release(experiment_id, token, last_run_at=utc_now(), duration_seconds=perf_counter() - started, last_error=message(error), next_run_at=upcoming)
    finally:
        finished.set()
        if run_cancels.get(experiment_id) is cancellation:
            run_cancels.pop(experiment_id, None)
        query_cancel.reset(context)


def start(experiment_id: str, kind='manual', due_only=False):
    token = claim(experiment_id, due_only)
    cancellation = Event()
    run_cancels[experiment_id] = cancellation
    try:
        Thread(target=execute, args=(experiment_id, token, kind, cancellation), daemon=True, name=f'experiment-{experiment_id}').start()
    except RuntimeError:
        run_cancels.pop(experiment_id, None)
        release(experiment_id, token)
        raise


@contextmanager
def diagnostic(experiment_id: str, operation_id: str | None):
    """Share the experiment lease with scheduled/manual runs, without changing their result or schedule."""
    token = claim(experiment_id)
    cancelled, finished = Event(), Event()
    key = (experiment_id, operation_id or token)
    context = query_cancel.set(cancelled)
    diagnostic_events[key] = cancelled
    run_cancels[experiment_id] = cancelled
    try:
        Thread(target=renew_lease, args=(experiment_id, token, finished, cancelled), daemon=True).start()
        yield
        if cancelled.is_set():
            raise HTTPException(499, '计算已取消或超时')
    finally:
        finished.set()
        query_cancel.reset(context)
        if diagnostic_events.get(key) is cancelled:
            diagnostic_events.pop(key, None)
        if run_cancels.get(experiment_id) is cancelled:
            run_cancels.pop(experiment_id, None)
        release(experiment_id, token)


def cancel(experiment_id: str, operation_id: str | None = None) -> bool:
    event = diagnostic_events.get((experiment_id, operation_id)) if operation_id else run_cancels.get(experiment_id)
    if event:
        event.set()
    return bool(event)


DEPENDENCY_WAIT = timedelta(hours=12)


def waiting(experiment_id: str, now: datetime) -> bool:
    """A due daily run waits until each predecessor ETL task has succeeded since the experiment's last run, for at
    most DEPENDENCY_WAIT after it was due (then it runs anyway and the freshness checks report stale data)."""
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        ids = (experiment.document.get('depends_on') or []) if experiment else []
        if not ids or not experiment.next_run_at or experiment.next_run_at.replace(tzinfo=timezone.utc) + DEPENDENCY_WAIT < now:
            return False
        since = experiment.last_run_at.replace(tzinfo=timezone.utc) if experiment.last_run_at else None
        for task in session.scalars(select(ScheduledQuery).where(ScheduledQuery.id.in_(ids))):
            finished = task.last_run_at.replace(tzinfo=timezone.utc) if task.last_run_at else None
            if task.lease_token or task.last_error or not finished or (since and finished <= since):
                return True
        from ..api.scheduled_queries import report_state
        for report in session.scalars(select(Dashboard).where(Dashboard.id.in_(ids))):
            busy, failed, finished = report_state(report.document, session)
            if busy or failed or not finished or (since and finished.replace(tzinfo=timezone.utc) <= since):
                return True
    return False


def run_due():
    """Scheduler hook: daily computation of running experiments, and the final result of stopped ones."""
    now = utc_now()
    with SessionLocal() as session:
        due = list(session.scalars(select(Experiment.id).where(Experiment.status == 'running', Experiment.next_run_at.is_not(None), Experiment.next_run_at <= now,
                                                             ~Experiment.computing)))
        pending = (select(Experiment.id).outerjoin(ExperimentResult, Experiment.latest_result_id == ExperimentResult.id)
                   .where(Experiment.status == 'stopped', ~Experiment.computing,
                          or_(ExperimentResult.id.is_(None), ExperimentResult.kind != 'final'),
                          or_(Experiment.last_error.is_(None), Experiment.last_run_at.is_(None), Experiment.last_run_at <= now - timedelta(hours=1))))
        finals = list(session.scalars(pending))
    for experiment_id in due:
        if waiting(experiment_id, now):
            continue
        try:
            start(experiment_id, 'scheduled', due_only=True)
        except HTTPException:
            pass
    for experiment_id in finals:
        try:
            start(experiment_id, 'final')
        except HTTPException:
            pass


def interaction(experiment_id: str, other_id: str) -> dict:
    """Does the effect of this experiment depend on the variant a unit got in another experiment on the same
    assignment source? Results split by that variant, with Cochran's Q per metric (synchronous, on demand)."""
    with SessionLocal() as session:
        experiment, other = session.get(Experiment, experiment_id), session.get(Experiment, other_id)
        if not experiment or not other:
            raise HTTPException(404, '实验不存在')
        if other.document.get('assignment_source_id') != experiment.document.get('assignment_source_id'):
            raise HTTPException(422, '只能检验同一分流来源上的实验')
        if other.key == experiment.key:
            raise HTTPException(422, '两个实验的 key 相同，无法区分')
        start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build = prepare(session, experiment)
        document = experiment.document
        other_name = other.name
        other_start, other_end = analysis_window(other)
        if other_start >= end or other_end <= start:
            raise HTTPException(422, '两个实验没有重叠的分析时间')
        build.other = replace(build, key=other.key, start=other_start, end=min(end, other_end),
                              variants=[v['key'] for v in other.document['variants']],
                              audience=other.document.get('audience') or [],
                              multiple_exposure=other.document.get('stats', {}).get('multiple_exposure', 'exclude'))
    cancellation = query_cancel.get() or Event()
    context = query_cancel.set(cancellation)
    try:
        buckets, _ = segment_results(build, metrics, document, config)
    finally:
        query_cancel.reset(context)
    analysis = stats.slices(document, metrics, {'interaction': buckets})['interaction']
    cross = stats.independence({key: bucket['units'] for key, bucket in buckets.items() if key in build.other.variants})
    return {'independence': cross, 'other': {'id': other_id, 'name': other_name, 'key': build.other.key}, 'analysis_end': end.isoformat(), 'engine': dialect.name, **analysis}

AA_SALTS = 100


def simulate_aa(experiment_id: str, salts: int = AA_SALTS) -> dict:
    """Simulated A/A: the control group's units are split into two random halves under each of `salts` hash salts
    and every metric is tested (fixed horizon). The share of significant splits should be close to α; clearly more
    means the variance is underestimated (e.g. the analysis unit differs from the randomisation unit)."""
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build = prepare(session, experiment)
        document = experiment.document
    if not metrics:
        raise HTTPException(422, '请选择主指标')
    control = next((item['key'] for item in document.get('variants', []) if item.get('is_control')), build.variants[0])
    build.variants = [control] + [value for value in build.variants if value != control]
    build.aa_salts = salts
    cancellation = query_cancel.get() or Event()
    context = query_cancel.set(cancellation)
    try:
        buckets, _ = segment_results(build, metrics, document, config)
    finally:
        query_cancel.reset(context)
    alpha = float(document.get('stats', {}).get('alpha') or 0.05)
    roles = {role: [key for key in document.get('metrics', {}).get(role, []) if key in metrics] for role in ('primary', 'secondary', 'guardrail')}
    design = {'variants': [{'key': 'a', 'weight': 0.5, 'is_control': True}, {'key': 'b', 'weight': 0.5}], 'metrics': {'primary': [*roles['primary'], *roles['secondary'], *roles['guardrail']], 'secondary': [], 'guardrail': []},
              'stats': {'test': 'fixed', 'alpha': alpha, 'cuped': document.get('stats', {}).get('cuped', True)}}
    counts = {key: {'metric': key, 'name': metrics[key]['name'], 'runs': 0, 'significant': 0, 'lifts': [], 'p_bins': [0] * 10}
              for key in design['metrics']['primary']}
    for raw in buckets.values():
        # Calibration uses the raw per-metric p-value, independent of family correction.
        for item in stats.analyze(design, metrics, raw, absolute=False)['comparisons']:
            if 'p_value' in item:
                entry = counts[item['metric']]
                entry['p_bins'][min(9, int(item['p_value'] * 10))] += 1
                entry['runs'] += 1
                entry['significant'] += item['p_value'] < alpha
                entry['lifts'].append(item['lift'])
    results = []
    for entry in counts.values():
        runs = entry['runs']
        rate = entry['significant'] / runs if runs else None
        limit = alpha + 2 * (alpha * (1 - alpha) / runs) ** 0.5 if runs else None
        lifts = sorted(entry.pop('lifts'))
        results.append({**entry, 'rate': rate, 'limit': limit, 'suspicious': rate is not None and rate > limit,
                        'lift_spread': [lifts[int(0.025 * (len(lifts) - 1))], lifts[int(0.975 * (len(lifts) - 1))]] if lifts else None})
    units = sum(value['units'].get('a', 0) + value['units'].get('b', 0) for value in buckets.values()) / max(len(buckets), 1)
    return {'alpha': alpha, 'salts': salts, 'control': control, 'units': units, 'analysis_end': end.isoformat(), 'engine': dialect.name, 'metrics': results}

def unit_sample(experiment_id: str, limit: int = 100, *, confirmed: bool = False) -> dict:
    """First units (by id) with their variant, exposure time and per-unit metric values (after capping)."""
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build = prepare(session, experiment)
    if dialect.name != 'duckdb':
        limit = min(limit, settings.dynamic_max_rows)
        if limit < 1:
            raise HTTPException(403, '当前配置不允许拉取仓库单元明细')
        if not confirmed:
            return {'requires_confirmation': True, 'limit': limit}
    build.metrics = [(key, value['definition']) for key, value in metrics.items()
                     if not event_quantile(value['definition'])]
    build.sample = limit
    columns = []
    rows = []
    cancellation = query_cancel.get() or Event()
    context = query_cancel.set(cancellation)
    try:
        if build.metrics:
            sql, layout = build.metrics_sql()
            headers, data = run_sql(dialect, config, sql)
            columns = [{'id': item['id'], 'name': metrics[item['id']]['name']} for item in layout['metrics']]
        else:
            sql = 'WITH ' + ',\n'.join(build.prefix()) + f'\nSELECT unit_id, variant, CAST(exposed_at AS VARCHAR(32)) AS exposed_at FROM units ORDER BY unit_id LIMIT {int(limit)}'
            headers, data = run_sql(dialect, config, sql)
    finally:
        query_cancel.reset(context)
    for row in data:
        rows.append({'unit_id': row[0], 'variant': row[1], 'exposed_at': row[2], 'values': [None if value is None else float(value) for value in row[3:]]})
    return {'columns': columns, 'rows': rows, 'analysis_end': end.isoformat(), 'engine': dialect.name}

EXPOSURE_DAYS = 14


def exposure_days(experiment_id: str, days: int = EXPOSURE_DAYS) -> dict:
    """Lift by day since exposure for the mean / proportion metrics (fixed-horizon CI per day, no multiplicity
    correction: a diagnostic for novelty and learning effects, not a decision input)."""
    with SessionLocal() as session:
        experiment = session.get(Experiment, experiment_id)
        if not experiment:
            raise HTTPException(404, '实验不存在')
        start, end, metrics, assignment, sources, dialect, config, snapshot_ids, build = prepare(session, experiment)
        document = experiment.document
    sql, layout = build.exposure_days_sql(days)
    cancellation = query_cancel.get() or Event()
    context = query_cancel.set(cancellation)
    try:
        headers, rows = run_sql(dialect, config, sql)
    finally:
        query_cancel.reset(context)
    position = {name: index for index, name in enumerate(headers)}
    control = next((item['key'] for item in document.get('variants', []) if item.get('is_control')), build.variants[0])
    alpha = float(document.get('stats', {}).get('alpha') or 0.05)
    z = stats.z_value(1 - alpha / 2)
    points = []
    for day in range(days):
        comparisons, units = [], 0.0
        for entry in layout['metrics']:
            kind = metrics[entry['id']]['definition'].get('type', 'mean')
            names = entry['days'][day]
            cells = {row[position['variant']]: {key: float(row[position[column]] or 0) for key, column in names.items()} for row in rows}
            per_variant, _ = stats.estimates(kind, cells, False)
            units = max(units, sum(cell['n'] for cell in cells.values()))
            if control not in per_variant:
                continue
            for variant in build.variants:
                if variant == control or variant not in per_variant:
                    continue
                result = stats.compare(per_variant[control], per_variant[variant])
                if not result:
                    continue
                se = result['lift_variance'] ** 0.5
                low, high = result['lift'] - z * se, result['lift'] + z * se
                better = (low > 0) == (metrics[entry['id']]['definition'].get('direction', 'increase') == 'increase')
                comparisons.append({'metric': entry['id'], 'variant': variant, 'lift': result['lift'], 'ci': [low, high],
                                    'outcome': 'neutral' if low <= 0 <= high else ('good' if better else 'bad')})
        if units:
            points.append({'day': f'D{day}', 'analysis_end': end.isoformat(), 'total_units': units, 'comparisons': comparisons})
    return {'points': points, 'days': days, 'analysis_end': end.isoformat(), 'engine': dialect.name}
