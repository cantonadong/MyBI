"""HTTP API of the experiment module: sources, metric library, experiments, results and power analysis."""
import hashlib
import json
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from statistics import median, NormalDist
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator
from sqlalchemy import JSON, delete, func, select
from sqlalchemy.orm import Bundle, aliased, defer, load_only
from ..models import ChartComment, ResourceIdentity

from ..db import SessionLocal
from ..expressions import compile_expression
from ..dynamic import Schedule, next_run, utc_iso, utc_now
from ..models import Dataset, DatasetSnapshot, DynamicSource, remember_deleted
from ..storage import current_owner, resource_identity
from . import runner, assignment, health as health_checks
from .models import ExperimentEntity, ExperimentPermission, Experiment, ExperimentEvent, ExperimentResult, ExperimentSource, MetricDefinition
from .notify import mail_config, test as notify_test_send, valid_webhook
from .power import PowerRequest, calculate
from .sql_builder import Dialect, literal

sources_router = APIRouter(prefix='/api/experiment-sources')
metrics_router = APIRouter(prefix='/api/experiment-metrics')
router = APIRouter(prefix='/api/experiments')

KEY_PATTERN = r'^[^\\\x00]{1,255}$'


def dataset_fields(session, dataset_id: str) -> dict[str, str]:
    dataset = session.get(Dataset, dataset_id)
    snapshot = session.get(DatasetSnapshot, dataset.current_snapshot_id) if dataset and dataset.current_snapshot_id else None
    if not snapshot:
        raise HTTPException(422, '数据集不存在或没有可用数据')
    return {field['name']: field['type'] for field in snapshot.schema_json}


# ---------- sources ----------

class EntityBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default='', max_length=2000)
    version: int | None = None

    @field_validator('name')
    @classmethod
    def valid_name(cls, value):
        if not value.strip() or value.strip().casefold() == 'user':
            raise ValueError('请输入非空且非 user 的实体名称')
        return value.strip()


@sources_router.get('/entities')
def entities():
    with SessionLocal() as session:
        return [{'id': 'user', 'name': 'user', 'description': '', 'version': 1},
                *session.scalars(select(ExperimentEntity).order_by(ExperimentEntity.name))]


@sources_router.post('/entities', status_code=201)
def create_entity(body: EntityBody):
    with SessionLocal.begin() as session:
        item = ExperimentEntity(name=body.name, description=body.description)
        session.add(item)
        session.flush()
        resource_identity('exp_entity', item.id, session)
        return item


@sources_router.put('/entities/{entity_id}')
def edit_entity(entity_id: str, body: EntityBody):
    with SessionLocal.begin() as session:
        item = session.get(ExperimentEntity, entity_id)
        if not item:
            raise HTTPException(404, '实体不存在')
        if body.version != item.version:
            raise HTTPException(409, '实体已更新，请刷新后重试')
        item.name, item.description = body.name, body.description
        item.version += 1
        return item


@sources_router.delete('/entities/{entity_id}', status_code=204)
def delete_entity(entity_id: str):
    with SessionLocal.begin() as session:
        item = session.get(ExperimentEntity, entity_id)
        if not item:
            raise HTTPException(404, '实体不存在')
        if any(m.get('entity') == entity_id or f'unit:{entity_id}' in m for m in session.scalars(select(ExperimentSource.mapping))):
            raise HTTPException(409, '实体已被来源引用，不能删除')
        session.delete(item)
        remember_deleted(session, 'exp_entity', entity_id)


class SourceBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    kind: Literal['assignment', 'fact']
    dataset_id: str = Field(min_length=1, max_length=36)
    mapping: dict[str, str]
    description: str = Field(default='', max_length=2000)
    version: int | None = None

    @field_validator('name')
    @classmethod
    def strip(cls, value):
        if not value.strip():
            raise ValueError('名称不能为空')
        return value.strip()


def assignment_dimensions(fields, mapping):
    reserved = {mapping.get(key) for key in ('unit', 'timestamp', 'experiment_key', 'variant')}
    return {name: kind for name, kind in fields.items() if kind in {'string', 'date'} and name not in reserved
            and (mapping.get('dimensions') != 'explicit' or mapping.get('dim:' + name) == name)}


def validate_source(session, body: SourceBody) -> dict:
    fields = dataset_fields(session, body.dataset_id)
    required = ['unit', 'timestamp', *(['experiment_key', 'variant'] if body.kind == 'assignment' else [])]
    mapping = {key: value for key, value in body.mapping.items() if key in required and value}
    for key in required:
        if key not in mapping:
            raise HTTPException(422, {'unit': '请选择单元字段', 'timestamp': '请选择时间字段', 'experiment_key': '请选择实验 key 字段', 'variant': '请选择变体字段'}[key])
        if mapping[key] not in fields:
            raise HTTPException(422, f'数据集缺少字段：{mapping[key]}')
    entity = body.mapping.get('entity', 'user')
    if entity != 'user':
        mapping['entity'] = entity
    if body.kind == 'fact':
        mapping.update({key: value for key, value in body.mapping.items() if key.startswith('unit:') and value})
    elif body.mapping.get('dimensions') == 'explicit':
        allowed = assignment_dimensions(fields, mapping)
        mapping['dimensions'] = 'explicit'
        for key, name in body.mapping.items():
            if key.startswith('dim:'):
                if name not in allowed or key != 'dim:' + name:
                    raise HTTPException(422, '分流维度只能使用未映射的文本或日期字段')
                mapping[key] = name
    for key, column in mapping.items():
        if key != 'unit' and not key.startswith('unit:'):
            continue
        ref = entity if key == 'unit' else key[5:]
        if ref != 'user' and not session.get(ExperimentEntity, ref):
            raise HTTPException(422, '实体不存在')
        if key != 'unit' and ref == entity:
            raise HTTPException(422, '不能重复映射同一实体')
        if fields.get(column) not in {'string', 'integer'}:
            raise HTTPException(422, '单元字段必须为文本或整数')
    if fields[mapping['timestamp']] not in {'date', 'string'}:
        raise HTTPException(422, '时间字段需要是日期或文本类型')
    return mapping


def source_index(session):
    refs = defaultdict(lambda: {'metrics': [], 'experiments': []})
    for name, definition in session.execute(select(MetricDefinition.name, MetricDefinition.definition)):
        for key in {definition.get('fact_source_id'), (definition.get('denominator') or {}).get('fact_source_id')} - {None}:
            refs[key]['metrics'].append(name)
    for name, key in session.execute(select(Experiment.name, Experiment.document['assignment_source_id'].as_string())):
        if key:
            refs[key]['experiments'].append(name)
    return refs


def source_out(session, item: ExperimentSource, context=None) -> dict:
    if context is None:
        context = (None, session.scalar(select(Dataset.name).where(Dataset.id == item.dataset_id)),
                   session.get(DynamicSource, item.dataset_id) is not None, source_index(session)[item.id])
    number, dataset_name, dynamic, references = context
    return {'id': item.id, 'local_id': number or resource_identity('exp_source', item.id, session).number,
            'name': item.name, 'kind': item.kind, 'dataset_id': item.dataset_id, 'dataset_name': dataset_name, 'dynamic': dynamic,
            'mapping': item.mapping, 'description': item.description, 'version': item.version, 'references': references}


@sources_router.get('/datasets')
def source_datasets():
    with SessionLocal() as session:
        result = []
        query = (select(Dataset, DatasetSnapshot, DynamicSource.dataset_id)
                 .join(DatasetSnapshot, Dataset.current_snapshot_id == DatasetSnapshot.id)
                 .outerjoin(DynamicSource, DynamicSource.dataset_id == Dataset.id).order_by(Dataset.name))
        for dataset, snapshot, dynamic_id in session.execute(query):
            result.append({'id': dataset.id, 'name': dataset.name, 'dynamic': dynamic_id is not None, 'row_count': snapshot.row_count,
                           'fields': [{'name': field['name'], 'type': field['type'], 'display_name': field.get('display_name', field['name'])} for field in snapshot.schema_json]})
        return result


@sources_router.get('')
def list_sources():
    with SessionLocal.begin() as session:
        refs = source_index(session)
        query = (select(ExperimentSource, ResourceIdentity.number, Dataset.name, DynamicSource.dataset_id)
                 .outerjoin(ResourceIdentity, (ResourceIdentity.kind == 'exp_source') & (ResourceIdentity.resource_id == ExperimentSource.id))
                 .outerjoin(Dataset, Dataset.id == ExperimentSource.dataset_id)
                 .outerjoin(DynamicSource, DynamicSource.dataset_id == ExperimentSource.dataset_id)
                 .order_by(ExperimentSource.name))
        return [source_out(session, item, (number, name, dynamic is not None, refs[item.id]))
                for item, number, name, dynamic in session.execute(query)]


@sources_router.post('', status_code=201)
def create_source(body: SourceBody):
    with SessionLocal.begin() as session:
        item = ExperimentSource(name=body.name, kind=body.kind, dataset_id=body.dataset_id, mapping=validate_source(session, body), description=body.description)
        session.add(item)
        session.flush()
        return source_out(session, item)


@sources_router.put('/{source_id}')
def save_source(source_id: str, body: SourceBody):
    with SessionLocal.begin() as session:
        item = session.get(ExperimentSource, source_id)
        if not item:
            raise HTTPException(404, '数据来源不存在')
        if body.version is not None and body.version != item.version:
            raise HTTPException(409, '数据来源已被修改，请刷新后重试')
        if body.kind != item.kind and any(source_index(session)[source_id].values()):
            raise HTTPException(409, '数据来源已被引用，不能修改类型')
        item.name, item.kind, item.dataset_id, item.description = body.name, body.kind, body.dataset_id, body.description
        mapping = validate_source(session, body)
        if body.kind == 'assignment':
            if item.mapping.get('dimensions') == 'explicit' and mapping.get('dimensions') != 'explicit':
                raise HTTPException(422, '请确认曝光前已确定的分流维度')
            allowed = assignment_dimensions(dataset_fields(session, body.dataset_id), mapping)
            for slices, audience in session.execute(select(Experiment.document['slices'], Experiment.document['audience'])
                                                   .where(Experiment.document['assignment_source_id'].as_string() == source_id)):
                if any(name not in allowed for name in slices or []) or any(f['column'] not in allowed for f in audience or []):
                    raise HTTPException(409, '分流维度正在被切片或目标人群使用，请先调整实验')
        item.mapping = mapping
        item.version += 1
        return source_out(session, item)


@sources_router.delete('/{source_id}', status_code=204)
def delete_source(source_id: str):
    with SessionLocal.begin() as session:
        references = source_index(session)[source_id]
        if any(references.values()):
            raise HTTPException(409, '数据来源被以下内容引用，不能删除：' + '、'.join(references['metrics'] + references['experiments']))
        session.execute(delete(ExperimentSource).where(ExperimentSource.id == source_id))
        remember_deleted(session, 'exp_source', source_id)


@sources_router.get('/{source_id}/preview')
def preview_source(source_id: str):
    with SessionLocal() as session:
        item = session.get(ExperimentSource, source_id)
        if not item:
            raise HTTPException(404, '数据来源不存在')
        dialect, relations, config, _ = runner.relations(session, {item.id: runner.source_payload(item)}, 'auto')
        relation = relations[item.id]
        column = relation.columns[item.mapping['timestamp']].replace('"', '""')
    ts = dialect.ts(f'a."{column}"')
    _, rows = runner.run_sql(dialect, config, f'SELECT COUNT(*), MIN({ts}), MAX({ts}), COUNT(*) - COUNT({ts}) FROM {relation.sql} a')
    count, first, last, invalid = rows[0]
    return {'count': int(count), 'first': first, 'last': last, 'invalid': int(invalid)}


@sources_router.post('/{source_id}/discover')
def discover(source_id: str):
    """Experiment keys and variants present in an assignment source, newest first."""
    with SessionLocal() as session:
        item = session.get(ExperimentSource, source_id)
        if not item or item.kind != 'assignment':
            raise HTTPException(404, '分流来源不存在')
        payload = runner.source_payload(item)
        dialect, relations, config, _ = runner.relations(session, {item.id: payload}, 'auto')
    relation, mapping, d = relations[item.id], item.mapping, dialect
    column = lambda name: 'a."' + relation.columns[mapping[name]].replace('"', '""') + '"'
    ts = d.ts(column('timestamp'))
    now = 'GETDATE()' if d.name == 'redshift' else 'CURRENT_TIMESTAMP'
    sql = (f'SELECT {d.text(column("experiment_key"))} AS k, {d.text(column("variant"))} AS v, CAST(COUNT(DISTINCT {d.text(column("unit"))}) AS {d.float_type}) AS n, '
           f'CAST(MIN({d.ts(column("timestamp"))}) AS VARCHAR(32)) AS first_seen, CAST(MAX({d.ts(column("timestamp"))}) AS VARCHAR(32)) AS last_seen '
           f'FROM {relation.sql} a WHERE {ts} >= {d.add_hours(now, -720)} AND {ts} <= {now} AND {column("unit")} IS NOT NULL AND {column("variant")} IS NOT NULL GROUP BY {d.text(column("experiment_key"))}, {d.text(column("variant"))} ORDER BY MAX({d.ts(column("timestamp"))}) DESC LIMIT 500')
    _, rows = runner.run_sql(dialect, config, sql)
    experiments: dict[str, dict] = {}
    for key, variant, units, first, last in rows:
        if key is None:
            continue
        entry = experiments.setdefault(str(key), {'key': str(key), 'variants': [], 'first_seen': first, 'last_seen': last})
        entry['variants'].append({'key': str(variant), 'units': runner.number(units)})
        entry['first_seen'] = min(filter(None, [entry['first_seen'], first]), default=None)
        entry['last_seen'] = max(filter(None, [entry['last_seen'], last]), default=None)
    return {'engine': dialect.name, 'experiments': list(experiments.values())}


# ---------- metrics ----------

class Part(BaseModel):
    expression: str | None = Field(default=None, max_length=1000)
    fact_source_id: str | None = None
    column: str | None = Field(default=None, max_length=255)
    aggregation: Literal['sum', 'count', 'count_distinct', 'max', 'min'] = 'sum'
    filters: list[dict] = Field(default_factory=list, max_length=20)


class MetricSpec(BaseModel):
    tags: list[str] = Field(default_factory=list, max_length=20)
    type: Literal['mean', 'proportion', 'retention', 'ratio', 'quantile'] = 'mean'
    fact_source_id: str
    value: Part = Field(default_factory=Part)
    denominator: Part | None = None
    filters: list[dict] = Field(default_factory=list, max_length=20)
    window: dict = Field(default_factory=dict)
    retention: dict = Field(default_factory=lambda: {'day_from': 1, 'day_to': 1})
    proportion: dict = Field(default_factory=lambda: {'min_count': 1})
    quantile: dict = Field(default_factory=lambda: {'q': 0.5})
    winsorize: dict = Field(default_factory=lambda: {'mode': 'none', 'upper': None, 'ignore_zeros': True})
    direction: Literal['increase', 'decrease'] = 'increase'
    cuped: dict = Field(default_factory=lambda: {'enabled': True, 'pre_days': 14})
    guardrail_margin: float = Field(default=0.01, gt=0, le=1)
    format: dict = Field(default_factory=lambda: {'kind': 'decimal', 'decimals': 2})


class MetricBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(default='', max_length=2000)
    owner: str = Field(default='', max_length=255)
    definition: MetricSpec
    version: int | None = None


def clean_filters(filters: list[dict], fields: dict[str, str]) -> list[dict]:
    result = []
    for item in filters:
        column, op, values = item.get('column'), item.get('op', 'in'), item.get('values', [])
        if column not in fields:
            raise HTTPException(422, f'筛选字段不存在：{column}')
        if fields[column] not in {'string', 'date'}:
            raise HTTPException(422, '指标筛选只能使用文本或日期字段')
        if op not in {'in', 'not_in'} or not isinstance(values, list) or len(values) > 500:
            raise HTTPException(422, '无效的指标筛选')
        for value in values:
            if value is not None:
                literal(value)
        if not values:
            raise HTTPException(422, '请填写筛选值')
        result.append({'column': column, 'op': op, 'values': [None if value is None else str(value) for value in values]})
    return result


def validate_metric(session, spec: MetricSpec) -> dict:
    def fact(source_id):
        source = session.get(ExperimentSource, source_id) if source_id else None
        if not source or source.kind != 'fact':
            raise HTTPException(422, '请选择事实来源')
        return dataset_fields(session, source.dataset_id)
    fields = fact(spec.fact_source_id)
    definition = spec.model_dump()
    definition['tags'] = list(dict.fromkeys(tag.strip() for tag in spec.tags if tag.strip()))
    def check_part(part: dict, part_fields: dict):
        if part.get('expression'):
            if part['aggregation'] not in {'sum', 'min', 'max'} or part.get('column'):
                raise HTTPException(422, '计算字段仅适用于求和、最小和最大值')
            compile_expression(part['expression'], {name for name, kind in part_fields.items() if kind in {'number', 'integer'}})
            return
        column = part.get('column')
        if column and column not in part_fields:
            raise HTTPException(422, f'字段不存在：{column}')
        if part['aggregation'] in {'sum', 'max', 'min'}:
            if not column:
                raise HTTPException(422, '请选择数值字段')
            if part_fields[column] not in {'number', 'integer'}:
                raise HTTPException(422, '求和、最大、最小需要数值字段')
        if part['aggregation'] == 'count_distinct' and not column:
            raise HTTPException(422, '去重计数需要选择字段')
    if spec.type == 'proportion':
        part = definition['value']
        part['aggregation'] = 'count_distinct' if part['aggregation'] == 'count_distinct' else 'count'
        part['expression'] = None
        check_part(part, fields)
    if spec.type in {'mean', 'ratio', 'quantile'}:
        check_part(definition['value'], fields)
    definition['filters'] = clean_filters(spec.filters, fields)
    if spec.type == 'ratio':
        if not spec.denominator:
            raise HTTPException(422, '比率指标需要分母')
        denominator = definition['denominator']
        denominator['fact_source_id'] = denominator.get('fact_source_id') or spec.fact_source_id
        denominator_fields = fact(denominator['fact_source_id'])
        check_part(denominator, denominator_fields)
        denominator['filters'] = clean_filters(denominator.get('filters') or [], denominator_fields)
    else:
        definition['denominator'] = None
    window = definition['window']
    delay, length = int(window.get('delay_hours') or 0), window.get('length_hours')
    if delay < 0 or delay > 8760 or (length is not None and (int(length) <= 0 or int(length) > 8760)):
        raise HTTPException(422, '指标窗口需要在 0 到 8760 小时之间')
    definition['window'] = {'delay_hours': delay, 'length_hours': int(length) if length else None}
    retention = definition['retention']
    day_from, day_to = int(retention.get('day_from', 1)), int(retention.get('day_to', retention.get('day_from', 1)))
    if not 0 <= day_from <= day_to <= 365:
        raise HTTPException(422, '留存天数需要在 0 到 365 之间，且结束不早于开始')
    definition['retention'] = {'day_from': day_from, 'day_to': day_to}
    definition['proportion'] = {'min_count': max(1, int((definition['proportion'] or {}).get('min_count') or 1))}
    options = definition.get('quantile') or {}
    try:
        q = float(options.get('q', 0.5))
    except (TypeError, ValueError):
        raise HTTPException(422, '分位数需要在 1% 到 99% 之间') from None
    if not 0.01 <= q <= 0.99:
        raise HTTPException(422, '分位数需要在 1% 到 99% 之间')
    level = options.get('level', 'unit')
    if level not in ('unit', 'event'):
        raise HTTPException(422, '请选择分位数统计层级')
    definition['quantile'] = {'q': q, 'level': level}
    if spec.type == 'quantile':
        if level == 'event' and definition['value']['aggregation'] != 'sum':
            raise HTTPException(422, '事件级分位数需要数值字段或计算字段')
        definition['winsorize'] = {'mode': 'none', 'upper': None, 'ignore_zeros': True}
    winsorize = definition['winsorize'] or {}
    mode = winsorize.get('mode', 'none')
    upper = winsorize.get('upper')
    if mode == 'percentile' and not (upper is not None and 0.5 < float(upper) < 1):
        raise HTTPException(422, '截尾百分位需要在 50% 到 100% 之间')
    if mode == 'fixed' and upper is None:
        raise HTTPException(422, '请填写截尾上限')
    definition['winsorize'] = {'mode': mode if mode in {'none', 'fixed', 'percentile'} else 'none', 'upper': float(upper) if upper is not None and mode != 'none' else None,
                               'ignore_zeros': bool(winsorize.get('ignore_zeros', True))}
    cuped = definition['cuped'] or {}
    definition['cuped'] = {'enabled': bool(cuped.get('enabled')) and spec.type in {'mean', 'proportion', 'ratio'}, 'pre_days': min(max(int(cuped.get('pre_days') or 14), 1), 90)}
    covariate = cuped.get('metric_id')
    if covariate and definition['cuped']['enabled'] and spec.type in {'mean', 'proportion'}:
        metric = session.get(MetricDefinition, covariate) if isinstance(covariate, str) else None
        if not metric or metric.definition.get('type') != 'mean' or metric.status == 'deprecated':
            raise HTTPException(422, '请选择可用的均值指标作为协变量')
        definition['cuped']['metric_id'] = covariate
    fmt = definition['format'] or {}
    kind = fmt.get('kind') if fmt.get('kind') in {'integer', 'decimal', 'percent'} else 'decimal'
    decimals = 0 if kind == 'integer' else min(max(int(fmt.get('decimals') or 2), 1), 8)
    definition['format'] = {'kind': kind, 'decimals': decimals}
    return definition


def metric_index(session):
    refs = defaultdict(list)
    for name, roles in session.execute(select(Experiment.name, Experiment.document['metrics'])):
        for key in {key for ids in (roles or {}).values() for key in ids}:
            refs[key].append(name)
    return refs


def metric_out(session, item: MetricDefinition, number=None, references=None, history_count=None) -> dict:
    return {'id': item.id, 'local_id': number or resource_identity('exp_metric', item.id, session).number, 'name': item.name, 'description': item.description,
            'status': item.status, 'owner': item.owner, 'definition': item.definition, 'version': item.version,
            'history': (item.history or []) if history_count is None else [],
            'history_count': len(item.history or []) if history_count is None else history_count,
            'updated_at': utc_iso(item.updated_at), 'references': references if references is not None else metric_index(session)[item.id]}


@metrics_router.get('/names')
def metric_names():
    with SessionLocal() as session:
        return dict(session.execute(select(MetricDefinition.id, MetricDefinition.name)).all())


@metrics_router.get('')
def list_metrics(compact: bool = False):
    with SessionLocal.begin() as session:
        refs = metric_index(session)
        query = (select(MetricDefinition, ResourceIdentity.number)
                 .outerjoin(ResourceIdentity, (ResourceIdentity.kind == 'exp_metric') & (ResourceIdentity.resource_id == MetricDefinition.id))
                 .order_by(MetricDefinition.name))
        if compact and session.get_bind().dialect.name == 'sqlite':
            query = query.options(defer(MetricDefinition.history)).add_columns(func.json_array_length(MetricDefinition.history))
            return [metric_out(session, item, number, refs[item.id], count or 0) for item, number, count in session.execute(query)]
        return [metric_out(session, item, number, refs[item.id], len(item.history or []) if compact else None)
                for item, number in session.execute(query)]


@metrics_router.get('/{metric_id}/history')
def metric_history(metric_id: str, page: int = Query(0, ge=0)):
    with SessionLocal() as session:
        metric = session.get(MetricDefinition, metric_id)
        if not metric:
            raise HTTPException(404, '指标不存在')
        entries = metric.history or []
        end = max(0, len(entries) - page * 10)
        return {'page': page, 'total': len(entries), 'version': metric.version,
                'items': entries[max(0, end - 10):end][::-1]}


@metrics_router.post('', status_code=201)
def create_metric(body: MetricBody):
    with SessionLocal.begin() as session:
        item = MetricDefinition(name=body.name.strip(), description=body.description, owner=body.owner.strip() or current_owner(session),
                                definition=validate_metric(session, body.definition), history=[])
        session.add(item)
        session.flush()
        return metric_out(session, item)


@metrics_router.put('/{metric_id}')
def save_metric(metric_id: str, body: MetricBody):
    with SessionLocal.begin() as session:
        item = session.get(MetricDefinition, metric_id)
        if not item:
            raise HTTPException(404, '指标不存在')
        if body.version is not None and body.version != item.version:
            raise HTTPException(409, '指标已被修改，请刷新后重试')
        definition = validate_metric(session, body.definition)
        if definition['cuped'].get('metric_id') == metric_id:
            raise HTTPException(422, '请使用默认协变量或其他均值指标')
        if definition['type'] != 'mean' and item.definition.get('type') == 'mean':
            protect_covariate(session, metric_id)
        if item.status == 'certified' and (definition != item.definition or body.name.strip() != item.name
                                           or body.description != item.description or (body.owner.strip() or item.owner) != item.owner):
            remember_metric(session, item)
        item.name, item.description, item.owner, item.definition = body.name.strip(), body.description, body.owner.strip() or item.owner, definition
        item.version += 1
        item.updated_at = utc_now()
        return metric_out(session, item)


def protect_covariate(session, metric_id):
    if session.scalar(select(MetricDefinition.id).where(MetricDefinition.definition['cuped']['metric_id'].as_string() == metric_id).limit(1)):
        raise HTTPException(409, '该指标用作 CUPED 协变量，请先解除引用')


def remember_metric(session, item):
    revision = {'version': item.version, 'name': item.name, 'description': item.description, 'owner': item.owner,
                'definition': item.definition, 'changed_at': utc_now().isoformat(), 'actor': current_owner(session)}
    item.history = [*(item.history or []), revision]


class StatusBody(BaseModel):
    version: int | None = None
    status: Literal['draft', 'certified', 'deprecated']


@metrics_router.put('/{metric_id}/status')
def set_metric_status(metric_id: str, body: StatusBody):
    with SessionLocal.begin() as session:
        item = session.get(MetricDefinition, metric_id)
        if not item:
            raise HTTPException(404, '指标不存在')
        if body.version is not None and body.version != item.version:
            raise HTTPException(409, '指标已被修改，请刷新后重试')
        if body.status == 'deprecated':
            protect_covariate(session, metric_id)
        if item.status == 'certified' and body.status != item.status:
            remember_metric(session, item)
        item.status = body.status
        item.version += 1
        item.updated_at = utc_now()
        return metric_out(session, item)


@metrics_router.delete('/{metric_id}', status_code=204)
def delete_metric(metric_id: str):
    with SessionLocal.begin() as session:
        protect_covariate(session, metric_id)
        references = metric_index(session)[metric_id]
        if references:
            raise HTTPException(409, '指标被以下实验引用，不能删除：' + '、'.join(references))
        session.execute(delete(MetricDefinition).where(MetricDefinition.id == metric_id))
        remember_deleted(session, 'exp_metric', metric_id)


# ---------- experiments ----------

class Variant(BaseModel):
    attachment: str = Field(default='', max_length=2083)

    @field_validator('attachment')
    @classmethod
    def valid_attachment(cls, value):
        if value:
            HttpUrl(value)
        return value

    key: str = Field(min_length=1, max_length=100, pattern=KEY_PATTERN)
    name: str = Field(default='', max_length=255)
    weight: float = Field(gt=0, le=1)
    is_control: bool = False
    description: str = Field(default='', max_length=2000)


class Hypothesis(BaseModel):
    change: str = Field(default='', max_length=2000)
    metric: str = Field(default='', max_length=2000)
    expectation: str = Field(default='', max_length=2000)
    reason: str = Field(default='', max_length=2000)


class StatsSettings(BaseModel):
    engine: Literal['frequentist', 'bayesian'] = 'frequentist'
    test: Literal['sequential', 'fixed'] = 'sequential'
    alpha: float = Field(default=0.05, ge=0.001, le=0.2)
    power: float = Field(default=0.8, ge=0.5, le=0.99)
    cuped: bool = True
    multiple_exposure: Literal['exclude', 'first'] = 'exclude'
    planned_units: int | None = Field(default=None, ge=0)
    compute: Literal['auto', 'local', 'warehouse'] = 'auto'
    bayes_prior_sd: float | None = Field(default=None, gt=0, le=10)


@router.get('/stats-defaults')
def stats_defaults() -> StatsSettings:
    try:
        values = json.loads(os.getenv('MYBI_EXPERIMENT_DEFAULTS', '{}'))
        if not isinstance(values, dict) or values.keys() - {'engine', 'test', 'alpha', 'power', 'cuped', 'multiple_exposure', 'compute'}:
            raise ValueError
        return StatsSettings.model_validate(values, strict=True)
    except ValueError:
        raise HTTPException(503, '组织统计默认值配置无效，请联系管理员检查 MYBI_EXPERIMENT_DEFAULTS') from None


class NotifySettings(BaseModel):
    email: bool = False
    webhook: str = Field(default='', max_length=2000)
    style: Literal['generic', 'slack', 'wecom', 'feishu', 'dingtalk'] = 'generic'
    events: list[Literal['recommendation', 'health', 'sample', 'final', 'significant', 'guardrail', 'deadline']] = Field(default_factory=lambda: ['recommendation', 'health', 'sample', 'final', 'significant', 'guardrail', 'deadline'])
    language: Literal['zh', 'en'] = 'zh'

    @model_validator(mode='after')
    def valid(self):
        self.webhook = self.webhook.strip()
        if self.webhook and not valid_webhook(self.webhook):
            raise ValueError('Webhook 地址需要以 http:// 或 https:// 开头')
        return self


class MetricRoles(BaseModel):
    primary: list[str] = Field(default_factory=list, max_length=10)
    secondary: list[str] = Field(default_factory=list, max_length=50)
    guardrail: list[str] = Field(default_factory=list, max_length=20)


class ExperimentBody(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    key: str = Field(min_length=1, max_length=255, pattern=KEY_PATTERN)
    owner: str = Field(default='', max_length=255)
    description: str = Field(default='', max_length=5000)
    team: str = Field(default='', max_length=255)
    tags: list[str] = Field(default_factory=list, max_length=20)
    hypothesis: Hypothesis = Field(default_factory=Hypothesis)
    variants: list[Variant] = Field(min_length=2, max_length=10)
    assignment_source_id: str | None = None
    start: str | None = None
    end: str | None = None
    timezone: str = 'UTC'
    metrics: MetricRoles = Field(default_factory=MetricRoles)
    stats: StatsSettings = Field(default_factory=StatsSettings)
    schedule: Schedule = Field(default_factory=Schedule)
    is_aa: bool = False
    global_holdout: bool = False
    audience: list[dict] = Field(default_factory=list, max_length=20)
    slices: list[str] = Field(default_factory=list, max_length=5)
    depends_on: list[str] = Field(default_factory=list, max_length=10)
    notify: NotifySettings = Field(default_factory=NotifySettings)
    version: int | None = None
    reason: str = Field(default='', max_length=2000)

    @model_validator(mode='after')
    def valid(self):
        keys = [item.key for item in self.variants]
        if len(set(keys)) != len(keys):
            raise ValueError('变体 key 不能重复')
        if self.global_holdout and (self.is_aa or len(self.variants) != 2):
            raise ValueError('全局保留组对照仅支持两组且不能同时设为 A/A')
        if sum(item.is_control for item in self.variants) != 1:
            raise ValueError('需要恰好一个对照组')
        if abs(sum(item.weight for item in self.variants) - 1) > 1e-6:
            raise ValueError('变体流量权重之和需要等于 100%')
        roles = [self.metrics.primary, self.metrics.secondary, self.metrics.guardrail]
        flat = [value for values in roles for value in values]
        if len(set(flat)) != len(flat):
            raise ValueError('同一指标不能重复出现在不同分组')
        try:
            start = datetime.fromisoformat(self.start) if self.start else None
            end = datetime.fromisoformat(self.end) if self.end else None
        except ValueError:
            raise ValueError('无效的开始或结束时间')
        if (start and start.tzinfo) or (end and end.tzinfo):
            raise ValueError('无效的开始或结束时间')
        if start and end and end <= start:
            raise ValueError('结束时间需要晚于开始时间')
        Schedule(enabled=False, time='00:00', timezone=self.timezone)
        return self


LOCKED = ('key', 'variants', 'audience', 'assignment_source_id', 'start', 'timezone', 'hypothesis', 'primary', 'stats')


def locked_values(document: dict, key: str) -> dict:
    view = {**document, 'key': key, 'primary': document.get('metrics', {}).get('primary', [])}
    view.setdefault('audience', [])
    view['variants'] = [{key: value for key, value in variant.items() if key != 'attachment' or value} for variant in view.get('variants', [])]
    return {name: view.get(name) for name in LOCKED}


def document_of(body: ExperimentBody, previous: dict | None = None) -> dict:
    document = dict(previous or {})
    document.update(body.model_dump(include={'description', 'team', 'tags', 'hypothesis', 'assignment_source_id', 'start', 'end', 'timezone', 'stats', 'schedule', 'is_aa', 'global_holdout', 'audience', 'slices', 'notify', 'depends_on'}))
    document['slices'] = list(dict.fromkeys(document['slices']))
    document['variants'] = [item.model_dump() for item in body.variants]
    document['metrics'] = {**body.metrics.model_dump(), 'post_hoc': (previous or {}).get('metrics', {}).get('post_hoc', [])}
    return document


def validate_references(session, body: ExperimentBody, previous: dict | None, experiment_id=None):
    if body.assignment_source_id:
        source = session.get(ExperimentSource, body.assignment_source_id)
        if not source or source.kind != 'assignment':
            raise HTTPException(422, '请选择分流来源')
        if body.slices or body.audience:
            fields = assignment_dimensions(dataset_fields(session, source.dataset_id), source.mapping)
            if any(name not in fields for name in body.slices):
                raise HTTPException(422, '请确认曝光前已确定的分流维度')
            body.audience = clean_filters(body.audience, fields)
            if any(not condition['values'] for condition in body.audience):
                raise HTTPException(422, '请填写目标人群筛选值')
    elif body.slices or body.audience:
        raise HTTPException(422, '请选择分流来源')
    if body.depends_on:
        from ..api.scheduled_queries import link_graph, ensure_acyclic
        tasks, reports, graph = link_graph(session)
        if any(value not in tasks and value not in reports for value in body.depends_on):
            raise HTTPException(422, '前置定时任务不存在')
        if experiment_id:
            graph[experiment_id] = body.depends_on
            ensure_acyclic(graph)
    selected = {key for role in body.metrics.model_dump().values() for key in role}
    known = {item.id: item for item in session.scalars(select(MetricDefinition).where(MetricDefinition.id.in_(selected)))}
    existing = {value for values in (previous or {}).get('metrics', {}).values() for value in values}
    for values in body.metrics.model_dump().values():
        for value in values:
            if value not in known:
                raise HTTPException(422, '指标不存在')
            if known[value].status == 'deprecated' and value not in existing:
                raise HTTPException(422, f'指标“{known[value].name}”已废弃，不能再选用')
    if body.assignment_source_id:
        validate_metric_sources(session, source, known.values(), body.stats.compute)


def validate_metric_sources(session, assignment_source, metrics, compute):
    entity = assignment_source.mapping.get('entity', 'user')
    definitions = [metric.definition for metric in metrics]
    covariates = {key for d in definitions if (key := (d.get('cuped') or {}).get('metric_id'))}
    if covariates:
        definitions.extend(session.scalars(select(MetricDefinition.definition).where(MetricDefinition.id.in_(covariates))))
    source_ids = {key for d in definitions for key in
                  (d.get('fact_source_id'), (d.get('denominator') or {}).get('fact_source_id')) if key}
    facts = list(session.scalars(select(ExperimentSource).where(ExperimentSource.id.in_(source_ids)))) if source_ids else []
    if len(facts) != len(source_ids) or any(f.kind != 'fact' for f in facts):
        raise HTTPException(422, '指标引用的事实来源不存在')
    if any(f.mapping.get('entity', 'user') != entity and not f.mapping.get(f'unit:{entity}') for f in facts):
        raise HTTPException(422, '事实来源缺少分流实体的单元字段')
    if compute == 'warehouse':
        runner.relations(session, {s.id: runner.source_payload(s) for s in [assignment_source, *facts]}, compute)


def event(session, experiment_id: str, kind: str, detail: dict | None = None):
    session.add(ExperimentEvent(experiment_id=experiment_id, kind=kind, actor=current_owner(session), detail=detail or {}))


def summary_columns(session):
    # A list row never needs the per-dimension results. Keep large slices out of Python.
    r = ExperimentResult
    analysis = func.json_remove(r.analysis, '$.slices', type_=JSON) if session.get_bind().dialect.name == 'sqlite' else r.analysis
    return Bundle('snapshot', r.id, r.created_at, r.kind, r.engine, r.health, analysis.label('analysis'),
                  r.inputs['analysis_end'].as_string().label('analysis_end'))


def result_summary(result, *, compact=False) -> dict | None:
    if not result or not result.id:
        return None
    severities = [item['severity'] for item in result.health or []]
    worst = 'critical' if 'critical' in severities else 'warn' if 'warn' in severities else 'ok'
    primary = [{'metric': item['metric'], 'variant': item['variant'], 'lift': item.get('lift'), 'ci': item.get('ci'), 'outcome': item.get('outcome'), 'flags': item.get('flags', [])}
               for item in result.analysis.get('comparisons', []) if item['role'] == 'primary']
    return {'id': result.id, 'created_at': utc_iso(result.created_at), 'kind': result.kind, 'engine': result.engine, 'health': worst,
            'summary': result.analysis.get('summary'), 'primary': primary, 'total_units': result.analysis.get('total_units'),
            'analysis_end': result.analysis_end if compact else (result.inputs or {}).get('analysis_end')}


def detail_snapshot(session, experiment_id, result_id):
    r = ExperimentResult
    inputs = (func.json_remove(r.inputs, '$.sql', '$.sql_zlib', '$.sources', '$.design', type_=JSON)
              if session.get_bind().dialect.name == 'sqlite' else r.inputs)
    return session.execute(select(r.id, r.created_at, r.kind, r.engine, r.health, r.duration_seconds, r.analysis,
                                  inputs.label('inputs'), r.inputs['design']['metrics']['post_hoc'].label('post_hoc'), r.stats['health']['daily'].label('daily'))
                           .where(r.id == result_id, r.experiment_id == experiment_id)).one_or_none()


def experiment_out(session, item: Experiment, full=False, *, latest=None, number=None) -> dict:
    if full and item.latest_result_id:
        latest = detail_snapshot(session, item.id, item.latest_result_id)
    result = {'id': item.id, 'local_id': number or resource_identity('experiment', item.id, session).number, 'key': item.key, 'name': item.name, 'status': item.status,
              'owner': item.owner, 'version': item.version, 'start': item.document.get('start'), 'end': item.document.get('end'), 'tags': item.document.get('tags', []),
              'hypothesis': item.document.get('hypothesis', {}),
              'running': item.computing, 'last_run_at': utc_iso(item.last_run_at), 'next_run_at': utc_iso(item.next_run_at),
              'duration_seconds': item.duration_seconds, 'last_error': item.last_error, 'latest': result_summary(latest, compact=not full), 'created_at': utc_iso(item.created_at),
              'decision': item.document.get('decision'), 'primary_metrics': item.document.get('metrics', {}).get('primary', [])}
    if full:
        result['document'] = item.document
        result['result'] = result_out(latest) if latest else None
    return result


def result_out(result) -> dict:
    inputs = result.inputs or {}
    expected = next((check['detail']['expected'] for check in result.health or []
                     if check.get('code') == 'srm' and (check.get('detail') or {}).get('expected')), {})
    return {'id': result.id, 'created_at': utc_iso(result.created_at), 'kind': result.kind, 'engine': result.engine, 'duration_seconds': result.duration_seconds,
            'analysis_end': inputs.get('analysis_end'), 'start': inputs.get('start'), 'metrics': {key: {'name': value['name'], 'definition': value['definition']} for key, value in (inputs.get('metrics') or {}).items()},
            'analysis': result.analysis, 'health': result.health, 'daily': result.daily or [],
            'daily_srm': health_checks.daily_ratios(result.daily or [], expected), 'source_names': inputs.get('source_names', {}), 'post_hoc': result.post_hoc or [],
            'snapshot_ids': inputs.get('snapshot_ids'), 'sql_hash': inputs.get('sql_hash')}


def load(session, experiment_id: str) -> Experiment:
    item = session.get(Experiment, experiment_id)
    if not item:
        raise HTTPException(404, '实验不存在')
    return item


def schedule_next(item: Experiment):
    schedule = item.document.get('schedule') or {}
    item.next_run_at = next_run(schedule) if item.status == 'running' and schedule.get('enabled') else None


@router.get('')
def list_experiments():
    with SessionLocal.begin() as session:
        query = (select(Experiment, ResourceIdentity.number, summary_columns(session)).select_from(Experiment)
                 .outerjoin(ResourceIdentity, (ResourceIdentity.kind == 'experiment') & (ResourceIdentity.resource_id == Experiment.id))
                 .outerjoin(ExperimentResult, (ExperimentResult.id == Experiment.latest_result_id) & (ExperimentResult.experiment_id == Experiment.id))
                 .order_by(Experiment.created_at.desc()).execution_options(yield_per=16))
        alerts = dict(session.execute(select(ExperimentEvent.experiment_id, func.count()).where(
            ExperimentEvent.kind == 'alert').group_by(ExperimentEvent.experiment_id)).all())
        return [{**experiment_out(session, item, latest=latest, number=number),
                 'alerts': alerts.get(item.id, 0)} for item, number, latest in session.execute(query)]


def decision_comparisons(result, names, variant=None):
    return [{'metric': names.get(c['metric'], c['metric']), 'metric_id': c['metric'], 'role': c['role'],
             'arm': c['variant'], 'significant': c.get('significant'), 'lift': c.get('lift'), 'ci': c.get('ci'), 'outcome': c.get('outcome')}
            for c in result.analysis.get('comparisons', []) if variant is None or c['variant'] == variant] if result else []


@router.get('/insights')
def insights():
    """Programme-level learning: outcome rates, decisions with learnings, and how each metric tends to move."""
    with SessionLocal() as session:
        chosen_result = aliased(ExperimentResult)
        query = (select(Experiment, ExperimentResult, chosen_result).select_from(Experiment)
                 .where(Experiment.status != 'template')
                 .outerjoin(ExperimentResult, (ExperimentResult.id == Experiment.latest_result_id) & (ExperimentResult.experiment_id == Experiment.id))
                 .outerjoin(chosen_result, (chosen_result.id == Experiment.document['decision']['result_id'].as_string())
                            & (chosen_result.experiment_id == Experiment.id))
                 .options(load_only(ExperimentResult.analysis, ExperimentResult.health, ExperimentResult.created_at),
                          load_only(chosen_result.analysis, chosen_result.health))
                 .execution_options(yield_per=16))
        metric_names = dict(session.execute(select(MetricDefinition.id, MetricDefinition.name)).all())
        statuses, decisions, metric_moves = {}, [], {}
        decided = shipped = significant = eligible_count = aa = aa_false = 0
        lifts, durations, holdouts = [], [], {}
        normal = NormalDist()
        mde_factor = normal.inv_cdf(0.975) + normal.inv_cdf(0.8)
        for item, latest, decided_result in session.execute(query):
            statuses[item.status] = statuses.get(item.status, 0) + 1
            decision = item.document.get('decision')
            if item.document.get('global_holdout'):
                if latest and latest.analysis.get('global_holdout') and not any(check['severity'] == 'critical' for check in latest.health or []):
                    for comparison in latest.analysis.get('comparisons', []):
                        if comparison.get('lift') is None:
                            continue
                        key = comparison['metric']
                        if key not in holdouts or latest.created_at > holdouts[key][0]:
                            holdouts[key] = (latest.created_at, {'name': item.name, 'id': item.id, 'lift': comparison['lift'], 'ci': comparison.get('ci')})
                continue
            chosen = decided_result if decision and decision.get('result_id') else latest
            trusted = bool(chosen and not any(check['severity'] == 'critical' for check in chosen.health or []))
            if item.document.get('is_aa'):
                if trusted and any(c['role'] == 'primary' and c.get('p_value') is not None for c in chosen.analysis.get('comparisons', [])):
                    aa += 1
                    aa_false += any(value.get('significant') for value in chosen.analysis.get('comparisons', []) if value['role'] == 'primary')
            start, end = runner.parse_local(item.document.get('start')), runner.parse_local(item.document.get('end'))
            if start and end and end > start and item.status in ('stopped', 'decided', 'archived'):
                durations.append((end - start).total_seconds() / 86400)
            if trusted and not item.document.get('is_aa') and item.status not in ('draft', 'aborted'):
                for value in chosen.analysis.get('comparisons', []):
                    if value.get('lift') is None:
                        continue
                    move = metric_moves.setdefault(value['metric'], {'metric': value['metric'], 'name': metric_names.get(value['metric'], value['metric']), 'experiments': set(), 'good': 0, 'bad': 0, 'neutral': 0, 'lifts': [], 'variances': [], 'shipped': []})
                    move['experiments'].add(item.id)
                    move[value.get('outcome') or 'neutral'] += 1
                    move['lifts'].append(value['lift'])
                    if value.get('lift_variance') is not None and value['lift_variance'] >= 0:
                        move['variances'].append(value['lift_variance'])
            if not decision:
                continue
            decided += 1
            comparisons = decision_comparisons(chosen, metric_names, decision.get('variant') if decision.get('type') == 'ship' else None)
            lift = next((c for c in comparisons if c['role'] == 'primary' and c['lift'] is not None), None)
            eligible = bool(lift and trusted and not item.document.get('is_aa'))
            if eligible:
                eligible_count += 1
                significant += bool(lift.get('significant'))
            if decision.get('type') == 'ship':
                shipped += 1
                if eligible:
                    lifts.append(lift['lift'])
                    if lift['metric_id'] in metric_moves:
                        metric_moves[lift['metric_id']]['shipped'].append(lift['lift'])
            decisions.append({'id': item.id, 'name': item.name, 'key': item.key, 'owner': item.owner, 'team': item.document.get('team', ''), 'tags': item.document.get('tags', []), 'type': decision.get('type'),
                              'variant': decision.get('variant'), 'reason': decision.get('reason', ''), 'learnings': decision.get('learnings', ''), 'next_steps': decision.get('next_steps', ''),
                              'decided_at': decision.get('decided_at'), 'hypothesis': item.document.get('hypothesis', {}).get('change', ''),
                              'eligible': eligible,
                              'lift': lift.get('lift') if lift else None, 'ci': lift.get('ci') if lift else None, 'outcome': lift.get('outcome') if lift else None,
                              'metric': lift['metric'] if lift else None, 'comparisons': comparisons})
        decisions.sort(key=lambda value: value.get('decided_at') or '', reverse=True)
        moves = []
        for move in metric_moves.values():
            values = move.pop('lifts')
            variances = move.pop('variances')
            move['holdout'] = holdouts.get(move['metric'], (None, None))[1]
            move['variance'] = median(variances) if variances else None
            move['mde'] = mde_factor * move['variance'] ** 0.5 if variances else None
            shipped_lifts = move.pop('shipped')
            move['cumulative'] = sum(shipped_lifts) if shipped_lifts else None
            move['experiments'] = len(move['experiments'])
            move['median_lift'] = median(values) if values else None
            moves.append(move)
        moves.sort(key=lambda value: (-value['experiments'], value['name']))
        return {'total': sum(statuses.values()), 'average_days': sum(durations) / len(durations) if durations else None, 'statuses': statuses, 'decided': decided, 'shipped': shipped, 'ship_rate': shipped / decided if decided else None,
                'significant_rate': significant / eligible_count if eligible_count else None, 'median_shipped_lift': median(lifts) if lifts else None,
                'aa': aa, 'aa_false_positives': aa_false, 'decisions': decisions, 'metrics': moves}


class WebhookTest(BaseModel):
    webhook: str = Field(min_length=1, max_length=2000)
    style: Literal['generic', 'slack', 'wecom', 'feishu', 'dingtalk'] = 'generic'
    language: Literal['zh', 'en'] = 'zh'


class AnnotationRequest(BaseModel):
    ids: list[str] = Field(max_length=500)


def annotation_payload(ids, *, public=False):
    if not ids:
        return []
    doc = Experiment.document
    with SessionLocal() as session:
        query = (select(Experiment.id, Experiment.name, Experiment.key, Experiment.status,
                        doc['start'].as_string(), doc['end'].as_string(), doc['decision']['type'].as_string(),
                        doc['decision']['variant'].as_string(), doc['decision']['decided_at'].as_string(),
                        ExperimentPermission.user_ids, ExperimentPermission.role_ids)
                 .outerjoin(ExperimentPermission, ExperimentPermission.id == Experiment.id)
                 .where(Experiment.id.in_(ids)).order_by(Experiment.id))
        return [{'id': key, 'name': name, 'key': code, 'status': status, 'start': start, 'end': end,
                 'decision': {'type': kind, 'variant': variant, 'decided_at': at} if kind else None}
                for key, name, code, status, start, end, kind, variant, at, users, roles in session.execute(query)
                if start and not (public and (users or roles))]


@router.post('/annotations')
def annotations(body: AnnotationRequest):
    return annotation_payload(body.ids)


@router.get('/notify-channels')
def notify_channels():
    return {'email': bool(mail_config())}


@router.post('/notify-test')
def notify_test(body: WebhookTest):
    if not valid_webhook(body.webhook.strip()):
        raise HTTPException(422, 'Webhook 地址需要以 http:// 或 https:// 开头')
    if not notify_test_send(body.webhook.strip(), body.style, body.language):
        raise HTTPException(502, 'Webhook 请求失败，请检查地址和服务状态')
    return {'sent': True}


@router.post('', status_code=201)
def create_experiment(body: ExperimentBody):
    body.stats = StatsSettings.model_validate({**stats_defaults().model_dump(), **body.stats.model_dump(exclude_unset=True)})
    with SessionLocal.begin() as session:
        validate_references(session, body, None)
        item = Experiment(key=body.key, name=body.name.strip(), owner=body.owner.strip() or current_owner(session), status='draft', document=document_of(body))
        session.add(item)
        session.flush()
        event(session, item.id, 'create')
        return experiment_out(session, item, True)


@router.get('/{experiment_id}')
def get_experiment(experiment_id: str):
    with SessionLocal.begin() as session:
        return experiment_out(session, load(session, experiment_id), True)


@router.put('/{experiment_id}')
def save_experiment(experiment_id: str, body: ExperimentBody):
    with SessionLocal.begin() as session:
        item = load(session, experiment_id)
        if body.version is not None and body.version != item.version:
            raise HTTPException(409, '实验已被修改，请刷新后重试')
        if item.computing:
            raise HTTPException(409, '实验正在计算，请稍后再试')
        if item.status in {'decided', 'archived', 'aborted'}:
            raise HTTPException(409, '已结束的实验不能修改设计')
        validate_references(session, body, item.document, item.id)
        document = document_of(body, item.document)
        if item.status == 'template':
            document.pop('start', None)
            document.pop('end', None)
        if item.status == 'stopped' and runner.parse_local(document.get('end')) != runner.parse_local(item.document.get('end')):
            raise HTTPException(409, '停止后不能修改结束时间，请先继续运行')
        detail = {}
        if item.status in {'running', 'stopped'}:
            before, after = locked_values(item.document, item.key), locked_values(document, body.key)
            changed = [name for name in LOCKED if json.dumps(before[name], sort_keys=True, default=str) != json.dumps(after[name], sort_keys=True, default=str)]
            if changed and len(body.reason.strip()) < 5:
                raise HTTPException(422, {'code': 'reason_required', 'message': '实验运行后修改预注册内容需要填写原因（至少 5 个字）', 'fields': changed})
            added = [value for role in ('secondary', 'guardrail') for value in document['metrics'][role] if value not in {v for values in item.document.get('metrics', {}).values() for v in values}]
            document['metrics']['post_hoc'] = list(dict.fromkeys([*document['metrics'].get('post_hoc', []), *added]))
            if changed:
                document['design_changed'] = True
                detail = {'fields': changed, 'reason': body.reason.strip()}
            if added:
                event(session, item.id, 'metric_added', {'metrics': added})
        if item.status != 'draft' and bool(item.document.get('global_holdout')) != body.global_holdout:
            raise HTTPException(409, '只能在草稿中修改全局保留组对照设置')
        if assignment.find(assignment.read(session), item.id)[1] and (body.global_holdout or body.key != item.key or
                [(v['key'], v['weight']) for v in document['variants']] != [(v['key'], v['weight']) for v in item.document['variants']]):
            raise HTTPException(409, '已有分流只能连续放量。更改映射请复制实验并在新层重新开始')
        item.key, item.name, item.owner, item.document = body.key, body.name.strip(), body.owner.strip() or item.owner, document
        item.version += 1
        schedule_next(item)
        event(session, item.id, 'design_change' if detail else 'update', detail)
        return experiment_out(session, item, True)


@router.delete('/{experiment_id}', status_code=204)
def delete_experiment(experiment_id: str):
    with SessionLocal.begin() as session:
        item = load(session, experiment_id)
        if item.computing:
            raise HTTPException(409, '实验正在计算，完成后再删除')
        session.execute(delete(ExperimentResult).where(ExperimentResult.experiment_id == experiment_id))
        session.execute(delete(ChartComment).where(ChartComment.dashboard_id == 'experiments', ChartComment.chart_id == experiment_id))
        session.execute(delete(ExperimentPermission).where(ExperimentPermission.id == experiment_id))
        session.execute(delete(ExperimentEvent).where(ExperimentEvent.experiment_id == experiment_id))
        session.delete(item)
        remember_deleted(session, 'experiment', experiment_id)


@router.post('/{experiment_id}/copy', status_code=201)
def copy_experiment(experiment_id: str, as_template: bool = False):
    """Copy as a new draft, or (as_template) save the design as a reusable template. A template keeps hypothesis,
    variants, metrics, statistics, slices, schedule and notifications but no dates, decision or lock; it never runs,
    and copying a template gives a draft under the template's name."""
    with SessionLocal.begin() as session:
        item = load(session, experiment_id)
        dropped = {'decision', 'locked', 'design_changed', 'end'} | ({'start'} if as_template or item.status == 'template' else set())
        document = {key: value for key, value in item.document.items() if key not in dropped}
        document['metrics'] = {**document.get('metrics', {}), 'post_hoc': []}
        if as_template:
            document['is_aa'] = False
        for field in ('end_set_on_stop','abort_reason'):
            document.pop(field, None)
        name = item.name if as_template or item.status == 'template' else item.name + ' (copy)'
        copy = Experiment(key=item.key, name=name, owner=current_owner(session), status='template' if as_template else 'draft', document=document)
        session.add(copy)
        session.flush()
        event(session, copy.id, 'create', {'copied_from': item.id, 'template': as_template} if as_template else {'copied_from': item.id})
        return experiment_out(session, copy, True)


class TransitionBody(BaseModel):
    skip_power: bool = False
    action: Literal['start', 'stop', 'resume', 'abort', 'archive']
    reason: str = Field(default='', max_length=2000)


def start_problems(session, item: Experiment) -> list[str]:
    document, problems = item.document, []
    source = session.get(ExperimentSource, document['assignment_source_id']) if document.get('assignment_source_id') else None
    if not source or source.kind != 'assignment':
        problems.append('请选择分流来源')
    primary = document.get('metrics', {}).get('primary', [])
    selected = {key for values in document.get('metrics', {}).values() for key in values}
    metrics = list(session.scalars(select(MetricDefinition).where(MetricDefinition.id.in_(selected))))
    if not primary or not set(primary).issubset({m.id for m in metrics}):
        problems.append('请选择主指标')
    elif len(metrics) != len(selected):
        problems.append('指标不存在')
    elif source:
        validate_metric_sources(session, source, metrics, document.get('stats', {}).get('compute', 'auto'))
    if len(document.get('variants', [])) < 2:
        problems.append('至少需要两个变体')
    if not document.get('hypothesis', {}).get('change', '').strip():
        problems.append('请填写假设')
    return problems


@router.post('/{experiment_id}/transition')
def transition(experiment_id: str, body: TransitionBody):
    with SessionLocal.begin() as session:
        item = load(session, experiment_id)
        allowed = {'start': {'draft'}, 'stop': {'running'}, 'resume': {'stopped'}, 'abort': {'draft', 'running', 'stopped'}, 'archive': {'decided', 'aborted'}}
        if item.status not in allowed[body.action]:
            raise HTTPException(409, '当前状态不能执行该操作')
        document = dict(item.document)
        zone = document.get('timezone') or 'UTC'
        now = runner.local_now(zone).isoformat()
        if item.computing:
            raise HTTPException(409, '实验正在计算，请稍后再试')
        if body.action == 'start':
            problems = start_problems(session, item)
            if not document.get('stats', {}).get('planned_units') and not body.skip_power:
                problems.append('请填写计划样本量或明确跳过功效分析')
            if problems:
                raise HTTPException(422, {'code': 'start_checks', 'message': '；'.join(problems), 'problems': problems})
            document['start'] = document.get('start') or now
            document['locked'] = {'at': utc_now().isoformat(), 'hash': hashlib.sha256(json.dumps(locked_values(document, item.key), sort_keys=True, default=str).encode()).hexdigest()}
            item.status = 'running'
        elif body.action == 'stop':
            runner.analysis_window(item)
            end = runner.parse_local(document.get('end'))
            if not end or end > runner.parse_local(now):
                document['end'], document['end_set_on_stop'] = now, True
            item.status = 'stopped'
        elif body.action == 'resume':
            if document.pop('end_set_on_stop', False):
                document['end'] = None
            item.status = 'running'
        elif body.action == 'abort':
            item.status = 'aborted'
            document['abort_reason'] = body.reason.strip()
        else:
            item.status = 'archived'
        item.document = document
        item.version += 1
        schedule_next(item)
        detail = {'reason': body.reason.strip()} if body.reason.strip() else {}
        if body.action == 'start' and not document.get('stats', {}).get('planned_units'):
            detail['skip_power'] = True
        event(session, item.id, body.action, detail)
        result = experiment_out(session, item, True)
    if body.action == 'stop':
        try:
            runner.start(experiment_id, 'final')
            result['running'] = True
        except HTTPException:
            pass
    return result


class DecisionBody(BaseModel):
    result_id: str | None = None
    type: Literal['ship', 'no_ship', 'iterate', 'inconclusive']
    variant: str | None = Field(default=None, max_length=100)
    reason: str = Field(min_length=1, max_length=5000)
    learnings: str = Field(default='', max_length=5000)
    next_steps: str = Field(default='', max_length=5000)
    links: list[str] = Field(default_factory=list, max_length=20)

    @field_validator('links')
    @classmethod
    def validate_links(cls, links):
        for link in links:
            HttpUrl(link)
        return links


@router.put('/{experiment_id}/decision')
def decide(experiment_id: str, body: DecisionBody):
    with SessionLocal.begin() as session:
        item = load(session, experiment_id)
        if item.computing:
            raise HTTPException(409, '实验正在计算，请稍后再试')
        if item.status not in {'stopped', 'decided'}:
            raise HTTPException(409, '请先停止实验再记录决策')
        if body.type == 'ship' and body.variant not in [variant['key'] for variant in item.document.get('variants', [])]:
            raise HTTPException(422, '请选择要上线的变体')
        if not body.reason.strip():
            raise HTTPException(422, '请填写决策原因')
        r = ExperimentResult
        snapshot = session.execute(select(r.inputs['design'], r.inputs['key'].as_string(), r.inputs['analysis_end'].as_string())
                                   .where(r.id == item.latest_result_id, r.experiment_id == item.id, r.kind == 'final')).first()
        fields = ('variants', 'assignment_source_id', 'audience', 'start', 'timezone', 'stats', 'metrics', 'hypothesis', 'is_aa', 'slices')
        if (not snapshot or not snapshot[0] or item.last_error or snapshot[1] != item.key
                or runner.parse_local(snapshot[2]) != runner.parse_local(item.document.get('end'))
                or any(snapshot[0].get(key) != item.document.get(key) for key in fields)):
            raise HTTPException(409, '请先重新计算当前设计的最终结果')
        if body.result_id is not None and body.result_id != item.latest_result_id:
            raise HTTPException(409, '最终结果已更新，请刷新后确认决策')
        decision = {**body.model_dump(), 'reason': body.reason.strip(), 'result_id': item.latest_result_id, 'decided_at': utc_now().isoformat(), 'actor': current_owner(session)}
        item.document = {**item.document, 'decision': decision}
        item.status = 'decided'
        item.version += 1
        event(session, item.id, 'decide', decision)
        return experiment_out(session, item, True)


@router.post('/{experiment_id}/run', status_code=202)
def run_now(experiment_id: str, force: bool = False):
    with SessionLocal() as session:
        item = load(session, experiment_id)
        if item.status == 'template':
            raise HTTPException(409, '模板不能计算，请先用模板新建实验')
        if item.status in {'aborted', 'archived'}:
            raise HTTPException(409, '当前状态不能执行该操作')
        if item.status == 'draft' and not item.document.get('start'):
            raise HTTPException(422, '请先设置开始时间')
        runner.analysis_window(item)
        if not force and item.latest_result_id and not item.computing and not item.last_error:
            previous = session.execute(select(ExperimentResult.inputs['input_hash'].as_string(), ExperimentResult.as_of)
                                       .where(ExperimentResult.id == item.latest_result_id, ExperimentResult.experiment_id == item.id)).first()
            if previous and previous[0] and previous[1] and previous[1].date() == utc_now().date():
                if previous[0] == runner.input_hash(session, item, runner.prepare(session, item)):
                    return {'running': False, 'cached': True, 'result_id': item.latest_result_id}
    runner.start(experiment_id, 'final' if item.status in {'stopped', 'decided', 'archived'} else 'manual')
    return {'running': True}


@router.post('/{experiment_id}/backfill', status_code=202)
def run_backfill(experiment_id: str):
    with SessionLocal() as session:
        item = load(session, experiment_id)
        if item.status in {'draft', 'template', 'archived', 'aborted'}:
            raise HTTPException(409, '当前状态不能执行该操作')
        runner.analysis_window(item)
    runner.start(experiment_id, 'backfill')
    return {'running': True}


@router.get('/{experiment_id}/overlaps')
def overlaps(experiment_id: str):
    """Other experiments on the same assignment source whose run overlaps this one: their units may be in both."""
    with SessionLocal() as session:
        item = load(session, experiment_id)
        source = item.document.get('assignment_source_id')
        start = runner.parse_local(item.document.get('start'))
        end = runner.parse_local(item.document.get('end'))
        found = []
        if source and start:
            for other in session.scalars(select(Experiment).where(Experiment.id != experiment_id, Experiment.status.in_(['running', 'stopped', 'decided', 'archived']))):
                if other.document.get('assignment_source_id') != source:
                    continue
                other_start, other_end = runner.parse_local(other.document.get('start')), runner.parse_local(other.document.get('end'))
                if not other_start or (end and other_start >= end) or (other_end and other_end <= start):
                    continue
                found.append({'id': other.id, 'name': other.name, 'key': other.key, 'status': other.status, 'start': other.document.get('start'), 'end': other.document.get('end'),
                              'same_key': other.key == item.key,
                              'shared_primary': sorted(set(item.document.get('metrics', {}).get('primary', []))
                                                       & set(other.document.get('metrics', {}).get('primary', [])))})
        return found


class InteractionBody(BaseModel):
    other_id: str


@router.post('/{experiment_id}/interaction')
def interaction(experiment_id: str, body: InteractionBody, operation_id: str | None = Query(None, max_length=64)):
    with runner.diagnostic(experiment_id, operation_id):
        return runner.interaction(experiment_id, body.other_id)


@router.post('/{experiment_id}/aa-simulation')
def aa_simulation(experiment_id: str, runs: int = Query(runner.AA_SALTS, ge=10, le=200), operation_id: str | None = Query(None, max_length=64)):
    with runner.diagnostic(experiment_id, operation_id):
        return runner.simulate_aa(experiment_id, runs)


@router.get('/{experiment_id}/exposure-days')
def exposure_days(experiment_id: str, days: int = Query(default=14, ge=3, le=28), operation_id: str | None = Query(None, max_length=64)):
    with runner.diagnostic(experiment_id, operation_id):
        return runner.exposure_days(experiment_id, days)


@router.get('/{experiment_id}/sample')
def unit_sample(experiment_id: str, confirmed: bool = False, operation_id: str | None = Query(None, max_length=64)):
    with runner.diagnostic(experiment_id, operation_id):
        return runner.unit_sample(experiment_id, confirmed=confirmed)


@router.post('/{experiment_id}/cancel')
def cancel_run(experiment_id: str, operation_id: str | None = Query(None, max_length=64)):
    return {'cancelled': runner.cancel(experiment_id, operation_id)}


@router.get('/{experiment_id}/results')
def list_results(experiment_id: str, page: int | None = Query(default=None, ge=0)):
    with SessionLocal() as session:
        r = ExperimentResult
        condition = r.experiment_id == experiment_id
        query = select(summary_columns(session)).where(condition).order_by(r.created_at.desc(), r.id.desc())
        if page is None:
            return [result_summary(item, compact=True) for item in session.scalars(query.execution_options(yield_per=16))]
        total = session.scalar(select(func.count()).select_from(r).where(condition))
        page = min(page, max(0, (total - 1) // 10))
        rows = session.scalars(query.offset(page * 10).limit(10))
        return {'items': [result_summary(item, compact=True) for item in rows], 'total': total, 'page': page}


@router.get('/{experiment_id}/results/{result_id}')
def get_result(experiment_id: str, result_id: str):
    with SessionLocal() as session:
        item = detail_snapshot(session, experiment_id, result_id)
        if not item:
            raise HTTPException(404, '结果不存在')
        return result_out(item)


@router.get('/{experiment_id}/results/{result_id}/sql')
def result_sql(experiment_id: str, result_id: str):
    with SessionLocal() as session:
        item = session.execute(select(ExperimentResult.engine, ExperimentResult.inputs)
                               .where(ExperimentResult.id == result_id, ExperimentResult.experiment_id == experiment_id)).one_or_none()
        if not item:
            raise HTTPException(404, '结果不存在')
        return {'engine': item.engine, **runner.unpack_sql(item.inputs or {})}


class Reanalysis(BaseModel):
    overrides: dict = Field(default_factory=dict)


@router.post('/{experiment_id}/results/{result_id}/reanalyze')
def reanalyze(experiment_id: str, result_id: str, body: Reanalysis):
    overrides = StatsSettings.model_validate({**StatsSettings().model_dump(), **body.overrides}).model_dump(include=set(body.overrides))
    with SessionLocal() as session:
        item = session.get(ExperimentResult, result_id)
        if not item or item.experiment_id != experiment_id:
            raise HTTPException(404, '结果不存在')
        inputs = item.inputs or {}
        end = runner.parse_local(inputs.get('analysis_end')) or datetime.now()
        analysis, health = runner.analyse(inputs['design'], inputs['metrics'], item.stats, (item.stats or {}).get('health', {}), None, end, False, overrides)
        return {'analysis': analysis, 'health': health}


@router.get('/{experiment_id}/trend')
def trend(experiment_id: str):
    with SessionLocal() as session:
        return trend_points(session, experiment_id)


def trend_points(session, experiment_id, anchor=None):
    daily = runner.daily_results(experiment_id, anchor)
    query = (select(daily.c.day, daily.c.end, ExperimentResult.analysis['total_units'], ExperimentResult.analysis['comparisons'], ExperimentResult.health)
             .select_from(daily).join(ExperimentResult, ExperimentResult.id == daily.c.id)
             .where(daily.c.rank == 1).order_by(daily.c.day).execution_options(yield_per=16))
    return [{'day': day, 'analysis_end': end, 'total_units': total, 'critical': any(c['severity'] == 'critical' for c in health or []),
             'comparisons': [{key: value.get(key) for key in ('metric', 'variant', 'lift', 'ci', 'outcome')}
                             for value in comparisons or [] if 'lift' in value]}
            for day, end, total, comparisons, health in session.execute(query)]


TILE_KEEP = ('metric', 'role', 'variant', 'type', 'direction', 'control', 'treatment', 'difference', 'difference_ci', 'lift', 'ci', 'p_value', 'p_adjusted', 'significant', 'outcome', 'guardrail', 'bayes', 'flags')


def tile_payload(experiment_id: str, public=False) -> dict:
    """What a canvas component shows: no SQL, sources, filters, hypothesis or decision notes (published pages use it too)."""
    with SessionLocal() as session:
        item = load(session, experiment_id)
        if public:
            perm = session.get(ExperimentPermission, experiment_id)
            if perm and (perm.user_ids or perm.role_ids):
                raise HTTPException(404, 'Experiment not found')
        latest = session.scalar(select(ExperimentResult).where(
            ExperimentResult.id == item.latest_result_id, ExperimentResult.experiment_id == item.id
        ).options(defer(ExperimentResult.stats))) if item.latest_result_id else None
        document = item.document
        payload = {'id': item.id, 'name': item.name, 'key': item.key, 'status': item.status, 'start': document.get('start'), 'end': document.get('end'),
                   'variants': [{'key': value['key'], 'name': value.get('name', ''), 'is_control': value.get('is_control', False)} for value in document.get('variants', [])],
                   'decision': {'type': document['decision']['type'], 'variant': document['decision'].get('variant'), 'decided_at': document['decision'].get('decided_at')} if document.get('decision') else None, 'result': None}
        if latest:
            summary = result_summary(latest)
            metrics = {key: {'name': value['name'], 'definition': {name: value['definition'].get(name) for name in ('type', 'direction', 'format')}} for key, value in ((latest.inputs or {}).get('metrics') or {}).items()}
            payload['result'] = {'analysis_end': summary['analysis_end'], 'health': summary['health'], 'summary': latest.analysis.get('summary'), 'total_units': latest.analysis.get('total_units'),
                                 'units': latest.analysis.get('units'), 'control': latest.analysis.get('control'), 'settings': latest.analysis.get('settings'), 'metrics': metrics,
                                 'comparisons': [{key: value.get(key) for key in TILE_KEEP if key in value} for value in latest.analysis.get('comparisons', [])]}
        payload['trend'] = trend_points(session, experiment_id, latest) if latest else []
    return payload


@router.get('/{experiment_id}/tile')
def tile(experiment_id: str):
    return tile_payload(experiment_id)


@router.get('/{experiment_id}/running')
def running(experiment_id: str):
    with SessionLocal() as session:
        active = session.scalar(select(Experiment.computing).where(Experiment.id == experiment_id))
        if active is None:
            raise HTTPException(404, '实验不存在')
        return {'running': active}


@router.get('/{experiment_id}/events')
def events(experiment_id: str, page: int | None = Query(default=None, ge=0), alerts: bool = False):
    with SessionLocal() as session:
        event = ExperimentEvent
        filters = [event.experiment_id == experiment_id]
        if alerts:
            filters.append(event.kind == 'alert')
        query = select(event).where(*filters).order_by(event.at.desc(), event.id.desc())
        if page is not None:
            total = session.scalar(select(func.count()).select_from(event).where(*filters))
            page = min(page, max(0, (total - 1) // 10))
            query = query.offset(page * 10).limit(10)
        rows = [{'id': item.id, 'at': utc_iso(item.at), 'actor': item.actor, 'kind': item.kind, 'detail': item.detail}
                for item in session.scalars(query)]
        if page is None:
            return rows
        ids = {row['detail'].get('result_id') for row in rows if row['kind'] in ('alert', 'decide')} - {None}
        if ids:
            available = set(session.scalars(select(ExperimentResult.id).where(
                ExperimentResult.experiment_id == experiment_id, ExperimentResult.id.in_(ids))))
            for row in rows:
                row['snapshot'] = row['detail'].get('result_id') in available
        return {'items': rows, 'page': page, 'total': total}


@router.post('/power/baseline')
def power_baseline(body: ExperimentBody, days: int = Query(28, ge=1, le=365), population: bool = False):
    if not body.metrics.primary:
        raise HTTPException(422, '请选择主指标')
    metric_id = body.metrics.primary[0]
    document = document_of(body)
    document['metrics'] = {'primary': [metric_id]}
    try:
        end = runner.local_now(body.timezone)
    except (KeyError, ValueError):
        raise HTTPException(422, '时区无效')
    document.update(start=(end - timedelta(days=days)).isoformat(), end=end.isoformat())
    with SessionLocal() as session:
        validate_references(session, body, None)
        document['audience'] = body.audience
        _, _, metrics, _, _, dialect, config, _, build = runner.prepare(session, Experiment(key=body.key, document=document))
    control = next(v.key for v in body.variants if v.is_control)
    if population:
        build.baseline_arm = control
    definition = metrics[metric_id]['definition']
    metric_type = definition['type']
    if metric_type == 'quantile':
        data = {'metrics': {}, 'fact_max_ts': {}}
        runner.quantile_metrics(build, metrics, data, config, control)
        cells = data['metrics'].get(metric_id, {})
        units = sum(cell.get('units', cell['n']) for cell in cells.values())
        values = {metric_id: cells}
    else:
        if (definition.get('winsorize') or {}).get('mode') in ('fixed', 'percentile'):
            build.metrics.append(('uncapped', {**definition, 'winsorize': {'mode': 'none'}}))
        sql, layout = build.metrics_sql()
        headers, rows = runner.run_sql(dialect, config, sql)
        buckets, _ = runner.metric_rows(headers, rows, layout, False)
        group = buckets.get('', {})
        values, units = group.get('metrics', {}), sum(group.get('units', {}).values())

    def baseline(key):
        cells = values.get(key, {})
        raw = runner.stats.estimates(metric_type, cells, False)[0].get(control)
        if not raw or raw['estimate'] <= 0 or raw['variance'] <= 0:
            return None
        adjusted = runner.stats.estimates(metric_type, {control: cells[control]}, True)[0].get(control) if body.stats.cuped else None
        reduction = max(0, 1 - adjusted['variance'] / raw['variance']) if adjusted else 0
        # For ratios and quantiles this is an equivalent per-exposure SD, including
        # units without qualifying events in the planned enrollment denominator.
        n = cells[control].get('units', raw['n'])
        return {'mean': raw['estimate'], 'sd': (raw['variance'] * n) ** 0.5,
                'correlation': min(0.99, reduction ** 0.5)}

    current = baseline(metric_id)
    if not current or not units:
        raise HTTPException(422, '历史数据不足，请调整天数、估算人群或手动填写')
    return {**current, 'kind': 'proportion' if metric_type in ('proportion', 'retention') else 'mean',
            'metric_type': metric_type, 'daily_units': units / days, 'uncapped': baseline('uncapped') if 'uncapped' in values else None}


@router.post('/power')
def power(body: PowerRequest):
    return calculate(body)
