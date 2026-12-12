"""Integrated local warehouse, allocation, lifecycle and statistical checks."""
import random
import time
from datetime import datetime, timedelta, timezone
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi.testclient import TestClient
from app.main import app
from app.public_access import public_app
from app.db import SessionLocal
from app.models import Dataset, DatasetSnapshot
from app.experiments import assignment, runner, stats

client = TestClient(app)
base = '/api/experiments'
endpoint = base + '/assignment-spec'


def post(path, **data):
    response = client.post(path, json=data)
    assert response.is_success, response.text
    return response.json()


@pytest.fixture()
def experiment(tmp_path):
    now = datetime.now(timezone.utc).replace(tzinfo=None).replace(microsecond=0)
    start = now - timedelta(days=5)
    sources = []
    for kind, fields in [('assignment', ['uid','ts','test','branch','country']), ('fact', ['uid','ts','amount'])]:
        path = tmp_path / (kind + '.parquet')
        schema = [{'name': f, 'type': 'number' if f == 'amount' else 'string'} for f in fields]
        with SessionLocal.begin() as session:
            data = Dataset(name=kind)
            session.add(data)
            session.flush()
            snapshot = DatasetSnapshot(dataset_id=data.id, storage_uri=str(path), row_count=2000, schema_json=schema)
            session.add(snapshot)
            session.flush()
            data.current_snapshot_id = snapshot.id
        mapping = dict(unit='uid', timestamp='ts')
        if kind == 'assignment':
            mapping.update(experiment_key='test', variant='branch')
        sources.append(post('/api/experiment-sources', name=kind, kind=kind, dataset_id=data.id, mapping=mapping)['id'])
    metrics = []
    for kind in ['mean', 'ratio', 'retention', 'proportion', 'quantile']:
        definition = dict(type=kind, fact_source_id=sources[1], value=dict(aggregation='sum', column='amount'))
        if kind == 'ratio':
            definition['denominator'] = dict(aggregation='count')
        metrics.append(post('/api/experiment-metrics', name=kind, definition=definition)['id'])
    item = post(base, name='Checkout V2', key='checkout', start=start.isoformat(), assignment_source_id=sources[0],
                hypothesis={'change': 'Simplify checkout'}, slices=['country'],
                metrics={'primary': metrics[:1], 'secondary': metrics[1:4], 'guardrail': metrics[4:]},
                variants=[{'key':'A','weight':0.5,'is_control':True},{'key':'B','weight':0.5}])
    path = base + '/' + item['id']
    config = client.get(endpoint).json()
    rule = dict(experiment_id=item['id'], layer=item['id'], targeting={'country':['NZ','AU']})
    config = post(endpoint, version=config['version'], **rule, start=0, end=5000)
    first = config['layers'][-1]['rules'][0]['ranges']
    assert client.post(endpoint, json=dict(version=config['version'], **rule, start=0, end=9000)).status_code == 409
    config = post(endpoint, version=config['version'], **rule, start=5000, end=10000)
    layer = config['layers'][-1]
    assert layer['rules'][0]['ranges'][:2] == first
    assert client.post(path+'/transition', json={'action':'start'}).status_code == 422
    post(path+'/transition', action='start', skip_power=True)
    rows, facts = [], []
    for i in range(2000):
        country = 'NZ' if i%2 else 'AU'
        variant = assignment.expected(config, layer, layer['rules'][0], str(i), {'country':country})
        at = start + timedelta(minutes=i)
        rows.append(dict(uid=str(i), ts=at.isoformat(), test='checkout', branch=variant, country=country))
        facts.append(dict(uid=str(i),ts=(at + timedelta(days=1)).isoformat(),amount=i%17 + (3 if variant=='B' else 0)))
    pq.write_table(pa.Table.from_pylist(rows), tmp_path/'assignment.parquet')
    pq.write_table(pa.Table.from_pylist(facts), tmp_path/'fact.parquet')
    return item, path, rows


def test_runner(experiment, tmp_path):
    item, path, rows = experiment
    params = dict(layer=item['id'], unit='0', attrs='{"country":"AU"}')
    assert client.get(base+'/assign', params=params).json()['variant'] == rows[0]['branch']
    assert client.get(base+'/assign', params={**params,'attrs':'{}'}).json()['variant'] is None
    assert TestClient(public_app).get('/assign', params=params).status_code == 404
    rid, analysis, checks = runner.store(item['id'], 'manual')
    assert len(analysis['comparisons']) == 5 and analysis['total_units'] == 2000
    assert next(c for c in checks if c['code']=='assignment_mismatch')['value'] == 0
    for route in ('/results', '/results/'+rid+'/sql', '/trend', '/events', '/tile', '/sample', '/exposure-days', '/overlaps'):
        r = client.get(path+route)
        assert r.is_success, (route, r.text)
    assert client.post(path+'/results/'+rid+'/reanalyze',json={'overrides':{'alpha':0.1}}).is_success
    template = post(path+'/copy?as_template=true')
    assert not template['start'] and template['status']=='template'
    assert client.post(base+'/'+template['id']+'/run').status_code==409
    assert post(base+'/'+template['id']+'/copy')['status']=='draft'
    for row in rows[:3]:
        row['branch'] = 'A' if row['branch']=='B' else 'B'
    pq.write_table(pa.Table.from_pylist(rows), tmp_path/'assignment.parquet')
    _, changed, checks = runner.store(item['id'], 'manual')
    assert next(c for c in checks if c['code']=='assignment_mismatch')['severity']=='critical'
    assert changed['summary']['recommendation'] == 'investigate'
    post(path+'/transition',action='stop')
    for _ in range(100):
        current = client.get(path).json()
        if not current['running']:
            break
        time.sleep(.1)
    assert current['result']['kind']=='final', current['last_error']
    assert client.get(base+'/assign', params=params).json()['variant'] is None
    assert client.post(path+'/transition', json={'action':'archive'}).status_code == 409
    assert client.put(path+'/decision', json={'type':'iterate','reason':'   '}).status_code == 422
    assert client.put(path+'/decision', json={'type':'iterate','reason':'Check logs','result_id':'old'}).status_code == 409
    decided = client.put(path+'/decision', json={'type':'iterate','reason':'Check logs','result_id':current['result']['id']})
    assert decided.json()['decision']['result_id'] == current['result']['id']
    knowledge = client.get(base+'/insights').json()['decisions']
    comparisons = next(row for row in knowledge if row['id'] == item['id'])['comparisons']
    assert {c['metric_id'] for c in comparisons} == set(metrics)
    assert post(path+'/transition', action='archive')['status']=='archived'


def test_sync_and_permissions(experiment):
    from app.experiments.folders import synchronize
    from app.experiments.api import tile_payload
    from app.experiments.models import Experiment, ExperimentResult
    from app.settings import settings
    from fastapi import HTTPException
    from sqlalchemy import delete
    from app.models import Role
    item,path,_ = experiment
    rid,_,_ = runner.store(item['id'], 'manual')
    with SessionLocal.begin() as s:
        model = s.get(Experiment,item['id'])
        model.latest_result_id=rid
        model.document={**model.document,'notify':{'webhook':'https://example.invalid/secret'}}
        role=Role(name='Analysts')
        s.add(role)
        s.flush()
    acl='/api/experiment-permissions/'+item['id']
    assert client.put(acl,json={'role_ids':[role.id]}).is_success
    with pytest.raises(HTTPException):
        tile_payload(item['id'],public=True)
    assert client.put(acl,json={}).is_success
    assert tile_payload(item['id'],public=True)['id']==item['id']
    synchronize()
    root=settings.experiment_root
    assert any(root.glob('*.results.jsonl'))
    assert not any('example.invalid' in f.read_text('utf8') for f in root.glob('*'))
    with SessionLocal.begin() as s:
        s.execute(delete(ExperimentResult).where(ExperimentResult.experiment_id==item['id']))
        s.delete(s.get(Experiment,item['id']))
    synchronize()
    loaded=client.get(path).json()
    assert loaded['result']['id']==rid
    assert client.delete(path).is_success
    synchronize()
    assert client.get(path).status_code==404


def test_holdout_and_public(experiment):
    item,path,rows=experiment
    config=client.get(endpoint).json()
    layer=config['layers'][-1]
    rule=layer['rules'][0]
    assert assignment.expected({**config,'holdout':10000},layer,rule,'0',{'country':'AU'}) is None
    assert client.post(endpoint,json={'version':config['version'],'holdout':500}).status_code==409
    assert client.post(endpoint,json={'version':0, 'public':True}).status_code==409
    other=post(path+'/copy')
    assert client.post(endpoint,json={'version':config['version'],'experiment_id':other['id'],'layer':item['id']}).status_code==409
    current=post(endpoint,version=config['version'],public=True)
    response=TestClient(public_app).get('/assign',params=dict(layer=item['id'],unit='0',attrs='{"country":"AU"}'))
    assert response.json()['variant']==rows[0]['branch']
    assert TestClient(public_app).get(endpoint).status_code==404
    post(endpoint,version=current['version'],public=False)


def test_game_sdk(experiment):
    import json
    import subprocess
    import runpy
    item,_,rows=experiment
    spec=client.get(endpoint).json()
    script="""import {assign,bucket} from '../demo/mylab/assignment.mjs';
import fs from 'node:fs';
const {spec,units,vectors,layer}=JSON.parse(fs.readFileSync(0,'utf8'));
console.log(JSON.stringify({buckets:vectors.map(id=>bucket('MyLab',id)),
variants:units.map(([uid,country])=>assign(spec,layer,uid,{country}).variant)}));"""
    vectors=json.loads(open('../demo/mylab/vectors.json', encoding='utf8').read())
    units=[[row['uid'],row['country']] for row in rows]
    out=subprocess.run(['node','--input-type=module','-e',script],input=json.dumps(dict(spec=spec,units=units,vectors=list(vectors),layer=item['id'])),text=True,capture_output=True,check=True)
    result=json.loads(out.stdout)
    pure=runpy.run_path('../demo/mylab/assignment.py')['bucket']
    assert result['buckets']==list(vectors.values())==[pure('MyLab',unit) for unit in vectors]
    assert result['variants']==[row['branch'] for row in rows]


def test_backup(experiment, tmp_path):
    import sqlite3, zipfile
    from pathlib import Path
    from app.api.backup import build_backup
    from app.experiments.models import Experiment
    item,path,_=experiment
    with SessionLocal.begin() as s:
        model = s.get(Experiment,item['id'])
        model.document={**model.document,'notify':{'webhook':'https://example.invalid/token'}}
    rid, _, _ = runner.store(item['id'],'manual')
    archive = Path(build_backup({}))
    try:
        with zipfile.ZipFile(archive) as z:
            backup=z.read('database/mybi.db')
        assert b'example.invalid/token' not in backup
        db=sqlite3.connect(':memory:')
        db.deserialize(backup)
        assert db.execute('select id from experiment_results where id=?',(rid,)).fetchone()
        assert db.execute('select version from experiment_allocations').fetchone()
        db.close()
    finally:
        archive.unlink()
