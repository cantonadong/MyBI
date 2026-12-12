"""Versioned folder interchange. Imported configurations never carry credentials or enable jobs."""
import hashlib
import json
import logging
import os
import shutil
from itertools import groupby
from datetime import datetime
from threading import Lock
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from ..db import SessionLocal
from ..folder_sync import ResourceFile, identity_for_file
from ..models import Dataset, DeletedResource, ResourceIdentity
from ..settings import settings
from ..storage import atomic_json, resource_identity
from .models import ExperimentEntity, Experiment, ExperimentSource, MetricDefinition, ExperimentResult

log = logging.getLogger(__name__)
lock = Lock()
EMPTY_HISTORY = hashlib.sha256(b'[]').hexdigest()
types = [('exp_entity', 'experiment-entities', ExperimentEntity), ('exp_source', 'experiment-sources', ExperimentSource), ('exp_metric', 'metrics', MetricDefinition),
         ('experiment', 'experiments', Experiment)]


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str, allow_nan=False)


def stamp(path):
    if not path.exists():
        return ''
    info = path.stat()
    return f'{info.st_mtime_ns}-{info.st_size}'


def manifest(session, item, identity):
    data = dict(id=item.id, name=item.name, version=item.version, fingerprint=identity.fingerprint, refs={})
    def ref(kind, value):
        if value:
            data['refs'][value] = resource_identity(kind, value, session).fingerprint
    if isinstance(item, ExperimentEntity):
        data.update(description=item.description)
    elif isinstance(item, ExperimentSource):
        for key, value in item.mapping.items():
            entity = value if key == 'entity' else key[5:] if key.startswith('unit:') else None
            if entity and entity != 'user':
                ref('exp_entity', entity)
        ref('dataset', item.dataset_id)
        data.update(kind=item.kind, dataset_id=item.dataset_id, mapping=item.mapping, description=item.description)
    elif isinstance(item, MetricDefinition):
        for spec in [item.definition, *(entry['definition'] for entry in item.history or [])]:
            for kind, value in (('exp_source', spec.get('fact_source_id')),
                                ('exp_metric', (spec.get('cuped') or {}).get('metric_id')),
                                ('exp_source', (spec.get('denominator') or {}).get('fact_source_id'))):
                if value and value not in data['refs']:
                    if spec is item.definition or session.get(ExperimentSource if kind == 'exp_source' else MetricDefinition, value):
                        ref(kind, value)
        data.update(owner=item.owner, definition=item.definition, status=item.status, history=item.history, description=item.description)
    else:
        doc = dict(item.document)
        doc.pop('notify', None)
        ref('exp_source', doc.get('assignment_source_id'))
        for values in doc['metrics'].values():
            for value in values:
                ref('exp_metric', value)
        data.update(owner=item.owner, key=item.key, status=item.status, document=doc, latest=item.latest_result_id)
    return data


def restore(session, kind, model, data, identity, item):
    from .api import EntityBody, SourceBody, MetricBody, ExperimentBody, validate_source, validate_metric, validate_references, document_of
    def resolve(value, cls, expected_kind):
        if not value:
            return None
        ref = session.scalar(select(ResourceIdentity).where(ResourceIdentity.fingerprint == data['refs'][value],
                                                            ResourceIdentity.kind == expected_kind))
        if not ref or not session.get(cls, ref.resource_id):
            raise ValueError('Missing reference')
        return ref.resource_id
    if kind == 'exp_entity':
        entity = EntityBody.model_validate(data)
        values = dict(description=entity.description)
    elif kind == 'exp_source':
        mapping = data['mapping']
        if mapping.get('entity') and mapping['entity'] != 'user':
            mapping['entity'] = resolve(mapping['entity'], ExperimentEntity, 'exp_entity')
        for key in list(mapping):
            if key.startswith('unit:') and key != 'unit:user':
                ref = resolve(key[5:], ExperimentEntity, 'exp_entity')
                mapping[f'unit:{ref}'] = mapping.pop(key)
        source = SourceBody.model_validate({**data, 'dataset_id': resolve(data['dataset_id'], Dataset, 'dataset')})
        values = dict(dataset_id=source.dataset_id, kind=source.kind, mapping=validate_source(session, source), description=source.description)
    elif kind == 'exp_metric':
        spec = data['definition']
        if (spec.get('cuped') or {}).get('metric_id'):
            spec['cuped']['metric_id'] = resolve(spec['cuped']['metric_id'], MetricDefinition, 'exp_metric')
        for part in [spec, spec.get('denominator') or {}]:
            if part.get('fact_source_id'):
                part['fact_source_id'] = resolve(part['fact_source_id'], ExperimentSource, 'exp_source')
        metric = MetricBody.model_validate(data)
        if data['status'] not in {'draft','certified','deprecated'}:
            raise ValueError('Invalid status')
        history = data.get('history') or []
        for entry in history:
            old = entry['definition']
            for part, key, cls, resource in ((old, 'fact_source_id', ExperimentSource, 'exp_source'),
                                             (old.get('denominator') or {}, 'fact_source_id', ExperimentSource, 'exp_source'),
                                             (old.get('cuped') or {}, 'metric_id', MetricDefinition, 'exp_metric')):
                if part.get(key) in data['refs']:
                    try:
                        part[key] = resolve(part[key], cls, resource)
                    except ValueError:
                        # A historical source may have been deleted since certification.
                        pass
        values = dict(owner=metric.owner, definition=validate_metric(session, metric.definition), status=data['status'],
                      history=history, description=metric.description)
    else:
        doc = data['document']
        doc['assignment_source_id'] = resolve(doc.get('assignment_source_id'), ExperimentSource, 'exp_source')
        for role, ids in doc['metrics'].items():
            doc['metrics'][role] = [resolve(value, MetricDefinition, 'exp_metric') for value in ids]
        if data['status'] not in {'draft','template','running','stopped','decided','aborted','archived'}:
            raise ValueError('Invalid status')
        doc['notify'] = (item.document.get('notify') if item else None) or {}
        body = ExperimentBody.model_validate({**doc, 'name':data['name'], 'key':data['key'], 'owner':data.get('owner','')})
        validate_references(session, body, doc, identity.resource_id)
        values = dict(key=body.key, owner=body.owner, document=document_of(body, doc), status=data['status'], next_run_at=None)
    if not item:
        item = model(id=identity.resource_id)
        session.add(item)
    for name, value in dict(values, name=data['name'], version=data['version']).items():
        setattr(item, name, value)
    session.flush()
    return item


def results(session, item, path, state, incoming):
    if path.is_symlink():
        raise ValueError('Invalid result path')
    query = select(ExperimentResult).where(ExperimentResult.experiment_id == item.id).order_by(ExperimentResult.created_at, ExperimentResult.id)
    ids = list(session.scalars(query.with_only_columns(ExperimentResult.id)))
    if incoming and path.is_file():
        known = set(ids)
        with path.open(encoding='utf8') as stream:
            for line in stream:
                if len(line) > settings.max_upload_bytes:
                    raise ValueError('Snapshot too large')
                row = json.loads(line)
                rid = str(UUID(row['id']))
                if row['experiment_id'] != incoming['id']:
                    raise ValueError('Wrong experiment')
                if rid in known:
                    continue
                if session.scalar(select(ExperimentResult.id).where(ExperimentResult.id == rid)):
                    continue
                for key in ('created_at','as_of'):
                    if row.get(key):
                        row[key] = datetime.fromisoformat(row[key])
                row['experiment_id'] = item.id
                session.add(ExperimentResult(**row))
                known.add(rid)
        session.flush()
        latest = session.get(ExperimentResult, incoming['latest']) if incoming.get('latest') else None
        local = session.get(ExperimentResult, item.latest_result_id) if item.latest_result_id else None
        if latest and latest.experiment_id == item.id and (not local or latest.created_at.replace(tzinfo=None) > local.created_at.replace(tzinfo=None)):
            item.latest_result_id = latest.id
        if len(known) != len(ids):
            ids = list(session.scalars(query.with_only_columns(ExperimentResult.id)))
    digest = hashlib.sha256(encode(ids).encode()).hexdigest()
    if state.get('ids') == digest and state.get('results') == stamp(path):
        return
    count = state.get('result_count', 0)
    append = (not incoming and path.is_file() and state.get('results') == stamp(path)
              and isinstance(count, int) and 0 < count < len(ids) and len(ids) - count <= 500
              and state.get('ids') == hashlib.sha256(encode(ids[:count]).encode()).hexdigest())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f'.{uuid4()}.tmp')
    try:
        if append:
            # Copy the unchanged prefix without decoding historical statistics or SQL.
            shutil.copyfile(path, tmp)
            query = query.where(ExperimentResult.id.in_(ids[count:]))
        with tmp.open('a' if append else 'w', encoding='utf8') as stream:
            for result in session.scalars(query.execution_options(yield_per=4)):
                row = {col.name:getattr(result,col.name) for col in ExperimentResult.__table__.columns}
                # No warehouse SQL, local file paths or notification endpoints in shared files.
                inputs = dict(row['inputs'])
                for key in ('sql','sql_zlib'):
                    inputs.pop(key, None)
                inputs['design'] = {k:v for k,v in inputs.get('design',{}).items() if k != 'notify'}
                row['inputs'] = inputs
                stream.write(encode(row)+'\n')
            stream.flush()
            os.fsync(stream.fileno())
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    state.update(ids=digest, result_count=len(ids), results=stamp(path))


def synchronize():
    if not lock.acquire(blocking=False):
        return
    try:
        for kind, directory, model in types:
            root = settings.experiment_root.parent / directory if kind != 'experiment' else settings.experiment_root
            if root.is_symlink():
                continue
            with SessionLocal.begin() as session:
                deleted = set(session.scalars(select(DeletedResource.id).where(DeletedResource.kind == kind)))
                files = {p.stem:p for p in root.glob('*.json')}
                identities = {row.resource_id: row for row in session.scalars(select(ResourceIdentity).where(ResourceIdentity.kind == kind))}
                by_fp = {row.fingerprint: row for row in identities.values()}
                versions = dict(session.execute(select(model.id, model.version)).all())
                latest, digests = {}, {}
                if kind == 'experiment':
                    latest = dict(session.execute(select(Experiment.id, Experiment.latest_result_id)).all())
                    r = ExperimentResult
                    history = select(r.experiment_id, r.id).order_by(r.experiment_id, r.created_at, r.id)
                    for owner, rows in groupby(session.execute(history.execution_options(yield_per=500)), key=lambda row: row[0]):
                        digests[owner] = hashlib.sha256(encode([row[1] for row in rows]).encode()).hexdigest()
                for rid in versions:
                    identity = identities.get(rid) or resource_identity(kind,rid,session)
                    fp = identity.fingerprint
                    by_fp[fp] = identity
                    if fp and all(c.isalnum() or c in '_-' for c in fp):
                        files.setdefault(fp, root / (fp+'.json'))
                for fp, path in files.items():
                    try:
                        identity = by_fp.get(fp)
                        result_path = path.with_suffix('.results.jsonl')
                        if identity and identity.resource_id in versions:
                            rid = identity.resource_id
                            state = identity.file_state or {}
                            if (state.get('version') == versions[rid] and state.get('manifest') == stamp(path)
                                    and state.get('latest') == latest.get(rid) and not path.is_symlink()
                                    and (kind != 'experiment' or (state.get('results') == stamp(result_path)
                                         and not result_path.is_symlink() and state.get('ids') == digests.get(rid, EMPTY_HISTORY)))):
                                continue
                        with session.begin_nested():
                            if path.is_symlink() or (path.exists() and path.stat().st_size > settings.max_upload_bytes):
                                raise ValueError('Invalid manifest')
                            identity = by_fp.get(fp) or session.scalar(select(ResourceIdentity).where(ResourceIdentity.fingerprint == fp))
                            if identity and identity.kind != kind:
                                raise ValueError('Wrong kind')
                            state = dict(identity.file_state or {}) if identity else {}
                            item = session.get(model, identity.resource_id) if identity else None
                            if isinstance(item, Experiment) and item.computing:
                                continue
                            incoming = None
                            if path.exists() and (stamp(path) != state.get('manifest') or not item or (kind=='experiment' and stamp(result_path)!=state.get('results'))):
                                incoming = json.loads(path.read_text('utf-8-sig'))
                                head = ResourceFile.model_validate(incoming)
                                if head.fingerprint != fp or str(head.id) in deleted:
                                    continue
                                identity = identity_for_file(kind,head,session)
                                if identity.resource_id in deleted:
                                    continue
                                item = session.get(model, identity.resource_id)
                                if not item or head.version > item.version:
                                    item = restore(session,kind,model,incoming,identity,item)
                                elif head.version == item.version:
                                    local = manifest(session,item,identity)
                                    if {**incoming,'latest':None} != {**local,'latest':None}:
                                        log.warning('Conflicting versions for %s, keeping both copies',fp)
                                        continue
                            if not item:
                                continue
                            if kind=='experiment':
                                results(session,item,result_path,state,incoming)
                            if incoming or not path.exists() or state.get('version')!=item.version or state.get('latest')!=getattr(item,'latest_result_id',None):
                                atomic_json(path,manifest(session,item,identity))
                                state.update(manifest=stamp(path),version=item.version,latest=getattr(item,'latest_result_id',None))
                            identity.file_state = state
                    except (OSError,ValueError,KeyError,TypeError,AttributeError,SQLAlchemyError,HTTPException):
                        log.warning('Skipped incomplete experiment resource %s',fp)
    finally:
        lock.release()
