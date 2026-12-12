"""Stable 10,000-bucket assignments. Only append ranges, never reshuffle enrolled units."""
import hashlib
import json
import secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import mmh3
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError
from sqlalchemy.exc import IntegrityError

from ..db import SessionLocal
from .models import Allocation, Experiment, ExperimentEvent, ExperimentSource
from .sql_builder import literal
from ..storage import current_owner

router = APIRouter(prefix='/api/experiments')
readonly = APIRouter()


def bucket(salt, unit):
    return mmh3.hash(f'{salt}:{unit}'.encode(), signed=False) % 10000


def warehouse_bucket(dialect, salt):
    """Unsigned Murmur3 x86-32 on UTF-8 bytes. No unit IDs leave the warehouse."""
    text = f"({literal(salt + ':')} || unit_id)"
    if dialect.name == 'redshift':
        return f'MOD(MOD(CAST(MURMUR3_32_HASH({text}, 0) AS BIGINT) + 4294967296, 4294967296), 10000)'
    if dialect.name != 'postgres':
        raise ValueError('Unsupported assignment dialect')
    # Use signed representatives of the multipliers to avoid bigint overflow.
    # The last partial block is XORed in without applying the body rotation.
    return f"""(WITH RECURSIVE input_bytes AS (
 SELECT convert_to({text}, 'UTF8') AS buf
), blocks(i, h, n, padded) AS (
 SELECT 0, 0::bigint, length(buf), buf || decode('000000', 'hex') FROM input_bytes
 UNION ALL
 SELECT i + 4, CASE WHEN i + 4 > n THEN mixed
                   ELSE ((((mixed << 13) | (mixed >> 19)) * 5 + 3864292196) & 4294967295) END, n, padded
 FROM blocks
 CROSS JOIN LATERAL (SELECT get_byte(padded, i)::bigint + (get_byte(padded, i+1)::bigint << 8)
   + (get_byte(padded, i+2)::bigint << 16) + (get_byte(padded, i+3)::bigint << 24) AS word) b
 CROSS JOIN LATERAL (SELECT (word * (-862048943)) & 4294967295 AS k) m
 CROSS JOIN LATERAL (SELECT h # (((((k << 15) | (k >> 17)) & 4294967295) * 461845907) & 4294967295) AS mixed) r
 WHERE i < n
), final_hash AS (SELECT h # n::bigint AS a FROM blocks WHERE i >= n)
SELECT MOD(c # (c >> 16), 10000) FROM final_hash
CROSS JOIN LATERAL (SELECT ((a # (a >> 16)) * (-2048144789)) & 4294967295 AS b) m1
CROSS JOIN LATERAL (SELECT ((b # (b >> 13)) * (-1028477387)) & 4294967295 AS c) m2)"""


def warehouse_audit(build, spec_data, layer, rule, holdout_arms=None):
    fields = list(rule['targeting']) if rule else []
    source_id = build.sources['assignment']['id']
    attrs = ''.join(f", {build.dialect.text(build.column(source_id, 'a', key))} AS attr{i}" for i, key in enumerate(fields))
    ctes = build.exposure_prefix(attrs)
    columns = ', '.join(['unit_id', 'variant', *(f'attr{i}' for i in range(len(fields)))])
    ctes.append(f'audited AS (SELECT DISTINCT {columns} FROM exposures)')
    computed = []
    if spec_data['holdout']:
        computed.append(f"{warehouse_bucket(build.dialect, spec_data['salt'])} AS holdout_bucket")
    if holdout_arms:
        control, treatment = holdout_arms
        expected_sql = (f"CASE WHEN holdout_bucket < {int(spec_data['holdout'])} "
                        f"THEN {literal(control['key'])} ELSE {literal(treatment['key'])} END")
    else:
        computed.append(f"{warehouse_bucket(build.dialect, layer['salt'])} AS layer_bucket")
        clauses = []
        if spec_data['holdout']:
            clauses.append(f"WHEN holdout_bucket < {int(spec_data['holdout'])} THEN NULL")
        for i, key in enumerate(fields):
            allowed = ', '.join(literal(value) for value in rule['targeting'][key])
            clauses.append(f'WHEN attr{i} IS NULL OR attr{i} NOT IN ({allowed}) THEN NULL')
        for span in rule['ranges']:
            clauses.append(f"WHEN layer_bucket >= {int(span['start'])} AND layer_bucket < {int(span['end'])} THEN {literal(span['variant'])}")
        expected_sql = 'CASE ' + ' '.join(clauses) + ' END'
    ctes.append(f"bucketed AS (SELECT audited.*, {', '.join(computed)} FROM audited)")
    sql = ('WITH ' + ',\n'.join(ctes) +
           f' SELECT COUNT(*) AS audited_count, COUNT(*) - COUNT(CASE WHEN variant = ({expected_sql}) THEN 1 END) AS audited_errors FROM bucketed')
    return sql, {'version': spec_data['version'],
            'layer': 'global' if holdout_arms else layer['name']}


class Change(BaseModel):
    version: int = Field(ge=0)
    layer: str = Field(default='', max_length=80)
    experiment_id: str = Field(default='', max_length=36)
    start: int = Field(default=0, ge=0, lt=10000)
    end: int = Field(default=10000, gt=0, le=10000)
    targeting: dict[str, list[str]] = Field(default_factory=dict, max_length=10)
    holdout: int | None = Field(default=None, ge=0, le=10000)
    public: bool | None = None


def read(session):
    row = session.get(Allocation, 'global')
    return row.document if row else {'layers': [], 'holdout': 0, 'public': False, 'version': 0}


def find(config, experiment_id):
    for layer in config['layers']:
        for rule in layer['rules']:
            if rule['id'] == experiment_id:
                return layer, rule
    return None, None


def append(session, config, body):
    item = session.get(Experiment, body.experiment_id)
    if item and item.document.get('global_holdout'):
        raise HTTPException(409, '全局保留组对照不能参与实验分流')
    if not item or item.status not in ('draft', 'running'):
        raise HTTPException(409, '只能为草稿或运行中的实验分流')
    source = session.get(ExperimentSource, item.document.get('assignment_source_id')) if item.document.get('assignment_source_id') else None
    if body.targeting:
        from .api import dataset_fields
        if not source or set(body.targeting) - dataset_fields(session,source.dataset_id).keys():
            raise HTTPException(422, '定向字段必须存在于分流来源')
    name = body.layer.strip()
    if not name or body.end <= body.start:
        raise HTTPException(422, '请填写层名和有效桶段')
    for key, values in body.targeting.items():
        if not key.strip() or len(key) > 100 or not 0 < len(values) <= 100 or any(not v or len(v) > 128 for v in values):
            raise HTTPException(422, '请检查定向属性和值')
    layer, rule = find(config, item.id)
    if rule and (layer['name'] != name or rule['targeting'] != body.targeting or body.start != rule['end']):
        raise HTTPException(409, '已有分流只能连续放量。更改映射请复制实验并在新层重新开始')
    layer = next((x for x in config['layers'] if x['name'] == name), None)
    if not layer:
        layer = {'name': name, 'salt': secrets.token_hex(16), 'rules': []}
        config['layers'].append(layer)
    for other in layer['rules']:
        if body.start < other['end'] and body.end > other['start']:
            raise HTTPException(409, '桶段与同层实验重叠')
    if not rule:
        rule = {'id': item.id, 'key': item.key, 'start': body.start, 'targeting': body.targeting, 'ranges': []}
        layer['rules'].append(rule)
    variants = item.document['variants']
    total = sum(v['weight'] for v in variants)
    left, weight = body.start, 0
    for v in variants:
        weight += v['weight']
        right = body.start + round((body.end - body.start) * weight / total)
        if right <= left:
            raise HTTPException(422, '桶段过小，无法容纳所有变体')
        rule['ranges'].append({'start': left, 'end': right, 'variant': v['key']})
        left = right
    rule['end'] = body.end
    session.add(ExperimentEvent(experiment_id=item.id, kind='allocation', actor=current_owner(session), detail=body.model_dump()))


@router.post('/assignment-spec')
def change(body: Change):
    try:
        with SessionLocal.begin() as session:
            row = session.get(Allocation, 'global')
            config = json.loads(json.dumps(read(session)))
            if config['version'] != body.version:
                raise HTTPException(409, '分流配置已更新，请刷新后重试')
            config.setdefault('salt', secrets.token_hex(16))
            if body.holdout is not None and body.holdout != config['holdout']:
                if config['layers']:
                    raise HTTPException(409, '分流开始后不能修改全局保留组')
                config['holdout'] = body.holdout
            if body.public is not None:
                config['public'] = body.public
            if body.experiment_id:
                append(session, config, body)
            config['version'] += 1
            if row:
                row.document = config
            else:
                session.add(Allocation(id='global', document=config))
    except (IntegrityError, StaleDataError):
        raise HTTPException(409, '分流配置已更新，请刷新后重试')
    return spec()


def active(item, now):
    if not item or item.status != 'running':
        return False
    d = item.document
    local = now.astimezone(ZoneInfo(d.get('timezone') or 'UTC')).replace(tzinfo=None)
    return (not d.get('start') or local >= datetime.fromisoformat(d['start']).replace(tzinfo=None)) and (not d.get('end') or local < datetime.fromisoformat(d['end']).replace(tzinfo=None))


@router.get('/assignment-spec')
def spec():
    with SessionLocal() as session:
        config = read(session)
        now = datetime.now(timezone.utc)
        rules = [r for layer in config['layers'] for r in layer['rules']]
        items = {e.id: e for e in session.scalars(select(Experiment).where(Experiment.id.in_([r['id'] for r in rules])))} if rules else {}
        for rule in rules:
            rule['active'] = active(items.get(rule['id']), now)
        revision = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]
        return {**config, 'revision': revision, 'generated_at': now.isoformat(), 'algorithm': 'murmur3_x86_32', 'buckets': 10000}


def expected(config, layer, rule, unit, attrs, b=None):
    if config['holdout'] and bucket(config['salt'], unit) < config['holdout']:
        return None
    if any(str(attrs.get(k, '')) not in values for k, values in rule['targeting'].items()):
        return None
    b = bucket(layer['salt'], unit) if b is None else b
    return next((x['variant'] for x in rule['ranges'] if x['start'] <= b < x['end']), None)


@readonly.get('/assign')
@router.get('/assign')
def assign(request: Request, layer: str = Query(min_length=1, max_length=80), unit: str = Query(min_length=1, max_length=512),
           attrs: str = Query(default='{}', max_length=4096)):
    try:
        values = json.loads(attrs)
        if not isinstance(values, dict) or not all(isinstance(v, str) for v in values.values()):
            raise ValueError()
    except (ValueError, RecursionError):
        raise HTTPException(422, '请检查定向属性和值')
    config = spec()
    if request.url.path == '/assign' and not config['public']:
        raise HTTPException(404, 'Not found')
    target = next((x for x in config['layers'] if x['name'] == layer), None)
    result = {'version': config['version'], 'revision': config['revision'], 'experiment': None, 'variant': None}
    if target:
        b = bucket(target['salt'], unit)
        for rule in target['rules']:
            if rule['active'] and rule['start'] <= b < rule['end']:
                variant = expected(config, target, rule, unit, values, b)
                if variant:
                    result.update(experiment=rule['key'], variant=variant)
                break
    return result

def reconcile(session, experiment, build, config, run_sql):
    spec_data = read(session)
    layer, rule = find(spec_data, experiment.id)
    if experiment.document.get('global_holdout'):
        variants = experiment.document['variants']
        control = next(v for v in variants if v['is_control'])
        if rule or len(variants) != 2 or not 0 < spec_data['holdout'] < 10000 or abs(control['weight'] * 10000 - spec_data['holdout']) > 0.0001:
            raise HTTPException(422, '请配置全局保留比例，并让对照组权重与其一致')
        treatment = next(v for v in variants if not v['is_control'])
        if build.dialect.name != 'duckdb':
            return warehouse_audit(build, spec_data, layer, rule, (control, treatment))
        def verify(rows):
            count = errors = 0
            for unit, actual in rows:
                count += 1
                expected_arm = control if bucket(spec_data['salt'], unit) < spec_data['holdout'] else treatment
                errors += actual != expected_arm['key']
            return {'count': count, 'errors': errors, 'version': spec_data['version'], 'layer': 'global'}
        return run_sql(build.dialect, config, 'WITH ' + ', '.join(build.exposure_prefix()) +
                       ' SELECT DISTINCT unit_id, variant FROM exposures', consume=verify)
    if not rule:
        return None
    if build.dialect.name != 'duckdb':
        return warehouse_audit(build, spec_data, layer, rule)
    source = build.sources['assignment']
    fields = list(rule['targeting'])
    attrs = ''.join(f", {build.dialect.text(build.column(source['id'], 'a', key))} AS attr{i}" for i, key in enumerate(fields))
    prefix = build.exposure_prefix(attrs)
    sql = 'WITH ' + ', '.join(prefix) + ' SELECT DISTINCT unit_id, variant' + ''.join(f', attr{i}' for i in range(len(fields))) + ' FROM exposures'
    def check(rows):
        count = errors = 0
        for unit, actual, *values in rows:
            count += 1
            if expected(spec_data, layer, rule, unit, dict(zip(fields, values))) != actual:
                errors += 1
        return {'count': count, 'errors': errors, 'version': spec_data['version'], 'layer': layer['name']}
    return run_sql(build.dialect, config, sql, consume=check)
