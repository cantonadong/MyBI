"""Runner end to end on local snapshots (DuckDB): pasted exposure and event datasets, sources, a metric, an experiment;
results are stored synchronously with runner.store (no background thread)."""
import random
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.experiments import runner
from app.main import app

client = TestClient(app)
BASE = datetime(2026, 11, 1)


def paste(name, header, rows):
    text = '\t'.join(header) + '\n' + '\n'.join('\t'.join(str(value) for value in row) for row in rows)
    response = client.post('/api/imports/paste', json={'name': name, 'text': text})
    assert response.status_code == 201, response.text
    return response.json()['id']


@pytest.fixture(scope='module')
def experiment():
    rng = random.Random(3)
    exposures, events = [], []
    for index in range(600):
        unit, variant = f'u{index:04d}', 'control' if index % 2 else 'b'
        exposed = BASE + timedelta(hours=index % 96)
        exposures.append((unit, 'runner_test', variant, exposed.strftime('%Y-%m-%dT%H:%M:%S')))
        for day in range(-5, 12):
            if rng.random() < 0.35:
                amount = round(rng.expovariate(1 / 5) * (1.2 if variant == 'b' else 1.0), 2)
                events.append((unit, (exposed + timedelta(days=day, minutes=7)).strftime('%Y-%m-%dT%H:%M:%S'), amount))
    exposure_id = paste('exposures', ['uid', 'exp', 'var', 'ts'], exposures)
    event_id = paste('events', ['uid', 'ts', 'amount'], events)
    assignment = client.post('/api/experiment-sources', json={'name': 'exposures', 'kind': 'assignment', 'dataset_id': exposure_id,
                                                               'mapping': {'unit': 'uid', 'timestamp': 'ts', 'experiment_key': 'exp', 'variant': 'var'}})
    assert assignment.status_code == 201, assignment.text
    fact = client.post('/api/experiment-sources', json={'name': 'events', 'kind': 'fact', 'dataset_id': event_id, 'mapping': {'unit': 'uid', 'timestamp': 'ts'}})
    assert fact.status_code == 201, fact.text
    metric = client.post('/api/experiment-metrics', json={'name': 'revenue', 'definition': {
        'type': 'mean', 'fact_source_id': fact.json()['id'], 'value': {'column': 'amount', 'aggregation': 'sum'},
        'window': {'delay_hours': 0, 'length_hours': 168}, 'cuped': {'enabled': True, 'pre_days': 5}}})
    assert metric.status_code == 201, metric.text
    created = client.post('/api/experiments', json={
        'name': 'Runner test', 'key': 'runner_test', 'assignment_source_id': assignment.json()['id'],
        'variants': [{'key': 'control', 'weight': 0.5, 'is_control': True}, {'key': 'b', 'weight': 0.5}],
        'hypothesis': {'change': 'Higher price anchor'}, 'metrics': {'primary': [metric.json()['id']]},
        'start': '2026-11-01T00:00', 'end': '2026-11-20T00:00', 'timezone': 'UTC'})
    assert created.status_code == 201, created.text
    return created.json()['id']


def test_power_baseline(experiment, monkeypatch):
    monkeypatch.setattr(runner, 'local_now', lambda zone: BASE + timedelta(days=20))
    item = client.get('/api/experiments/' + experiment).json()
    response = client.post('/api/experiments/power/baseline?days=20', json={
        **item['document'], 'key': item['key'], 'name': item['name']})
    assert response.status_code == 200, response.text
    assert response.json()['daily_units'] == 30
    assert response.json()['sd'] > 0


def test_new_key_can_estimate_baseline_from_source(experiment, monkeypatch):
    monkeypatch.setattr(runner, 'local_now', lambda zone: BASE + timedelta(days=15))
    item = client.get('/api/experiments/' + experiment).json()
    body = {**item['document'], 'name': 'New campaign', 'key': 'not-yet-running'}
    response = client.post('/api/experiments/power/baseline?days=20&population=true', json=body)
    assert response.status_code == 200, response.text
    assert response.json()['daily_units'] == 30
    assert client.post('/api/experiments/power/baseline?days=20', json=body).status_code == 422


def test_warehouse_sample_confirmation_precedes_query(experiment, monkeypatch):
    original = runner.prepare
    def remote(*args, **kwargs):
        data = list(original(*args, **kwargs))
        data[5] = runner.Dialect('postgres')
        return tuple(data)
    monkeypatch.setattr(runner, 'prepare', remote)
    monkeypatch.setattr(runner, 'run_sql', lambda *args, **kwargs: pytest.fail('unconfirmed read'))
    result = client.get('/api/experiments/' + experiment + '/sample').json()
    assert result == {'requires_confirmation': True, 'limit': min(100, runner.settings.dynamic_max_rows)}


def test_daily_history_and_cached_result(experiment, monkeypatch):
    from app.db import SessionLocal
    from app.experiments.models import Experiment
    path = '/api/experiments/' + experiment
    runner.store(experiment, 'manual')
    result_id, _, _ = runner.store(experiment, 'manual')
    with SessionLocal.begin() as session:
        session.get(Experiment, experiment).latest_result_id = result_id
    assert len(client.get(path + '/trend').json()) == 1
    history = client.get(path + '/results').json()
    assert len(history) >= 2
    page = client.get(path + '/results?page=0').json()
    assert page == {'items': history[:10], 'total': len(history), 'page': 0}
    assert client.get(path + '/results?page=-1').status_code == 422
    detail = client.get(path).json()
    snapshot = client.get(path + '/results/' + result_id).json()
    assert detail['result'] == snapshot and snapshot['daily']
    listed = next(row for row in client.get('/api/experiments').json() if row['id'] == experiment)
    assert detail['latest'] == listed['latest'] == next(row for row in history if row['id'] == result_id)
    assert client.get(path + '/results/' + result_id + '/sql').json()['metrics']
    starts = []
    monkeypatch.setattr(runner, 'start', lambda *args: starts.append(args))
    assert client.post(path + '/run').json()['result_id'] == result_id
    assert not starts
    assert client.post(path + '/run?force=true').status_code == 202
    assert len(starts) == 1


def test_entity_reference_and_preview(experiment):
    base = '/api/experiment-sources'
    entity = client.post(base + '/entities', json={'name': 'Device'}).json()
    sources = client.get(base).json()
    assignment = client.get('/api/experiments/' + experiment).json()['document']['assignment_source_id']
    source = next(item for item in sources if item['id'] == assignment)
    assert client.get(f'{base}/{assignment}/preview').json()['count'] == 600
    created = client.post(base, json={**source, 'name': 'Devices', 'mapping': {**source['mapping'], 'entity': entity['id']}})
    assert created.status_code == 201
    path = base + '/entities/' + entity['id']
    assert client.delete(path).status_code == 409
    assert client.delete(base + '/' + created.json()['id']).status_code == 204
    assert client.delete(path).status_code == 204


def test_store_computes_units_and_lift(experiment):
    _, analysis, health = runner.store(experiment, 'manual')
    item = analysis['comparisons'][0]
    assert item['total_units'] == 600
    assert item['lift'] > 0
    assert {check['code'] for check in health} >= {'srm'}
    assert next(check for check in health if check['code'] == 'srm')['severity'] == 'ok'


def test_sequential_keys_isolate_metric_and_source_changes():
    from types import SimpleNamespace
    doc = {'assignment_source_id': 'a', 'variants': [{'key': 'a', 'is_control': True}, {'key': 'b'}]}
    item = SimpleNamespace(document=doc, key='checkout', status='running')
    computed = {'start': BASE, 'metrics': {k: {'definition': {'fact_source_id': k}} for k in ('x', 'y')},
                'sources': {k: {'dataset_id': k, 'mapping': {}} for k in ('a', 'x', 'y')}}
    original = runner.sequential_keys(item, computed)
    computed['metrics']['x']['definition']['format'] = {'decimals': 3}
    assert runner.sequential_keys(item, computed) == original
    computed['sources']['x']['mapping']['timestamp'] = 'new_time'
    changed = runner.sequential_keys(item, computed)
    assert changed['x'] != original['x'] and changed['y'] == original['y']
    doc['variants'][0]['is_control'] = False
    doc['variants'][1]['is_control'] = True
    assert all(value != changed[key] for key, value in runner.sequential_keys(item, computed).items())


def test_sequential_p_never_increases_along_results(experiment):
    first = runner.store(experiment, 'manual')[1]
    first['comparisons'][0]['p_sequential'] = 0.0
    second = runner.store(experiment, 'manual', previous_analysis=first)[1]['comparisons'][0]
    assert second['p_sequential'] == 0.0 and 'sequential_reset' not in second['flags']
    first['sequential_keys'][second['metric']] = 'different-source'
    changed = runner.store(experiment, 'manual', previous_analysis=first)[1]['comparisons'][0]
    assert 'sequential_reset' in changed['flags'] and changed['p_sequential'] > 0
    first['sequential_keys'] = {}
    legacy = runner.store(experiment, 'manual', previous_analysis=first)[1]['comparisons'][0]
    assert 'sequential_reset' in legacy['flags']


def test_diagnostic_cancel_is_scoped_and_releases_lease(experiment):
    previous = runner.query_cancel.get()
    with pytest.raises(HTTPException) as stopped:
        with runner.diagnostic(experiment, 'current'):
            with pytest.raises(HTTPException) as busy:
                runner.claim(experiment)
            assert busy.value.status_code == 409
            assert not runner.cancel(experiment, 'old')
            assert not runner.query_cancel.get().is_set()
            assert runner.cancel(experiment, 'current')
    assert stopped.value.status_code == 499
    assert runner.query_cancel.get() is previous
    assert not runner.cancel(experiment, 'current')
    assert runner.release(experiment, runner.claim(experiment))


def test_lease_conflict(experiment):
    token = runner.claim(experiment)
    try:
        with pytest.raises(HTTPException) as error:
            runner.claim(experiment)
        assert error.value.status_code == 409
    finally:
        runner.release(experiment, token)


def test_expired_lease_cannot_replace_new_run(experiment):
    from app.db import SessionLocal
    from app.experiments.models import Experiment
    path = '/api/experiments/' + experiment
    old = runner.claim(experiment)
    with SessionLocal.begin() as session:
        session.get(Experiment, experiment).lease_until = runner.utc_now() - timedelta(seconds=1)
    assert not client.get(path + '/running').json()['running']
    assert not client.get(path).json()['running']
    current = runner.claim(experiment)
    try:
        assert not runner.release(experiment, old, last_error='stale')
        assert client.get(path + '/running').json()['running']
    finally:
        runner.release(experiment, current)


@pytest.mark.parametrize('cancelled', [False, True])
def test_failed_run_retains_last_success(experiment, monkeypatch, cancelled):
    from threading import Event
    from app.db import SessionLocal
    from app.experiments.models import Experiment
    path = '/api/experiments/' + experiment
    result_id, _, _ = runner.store(experiment, 'manual')
    with SessionLocal.begin() as session:
        session.get(Experiment, experiment).latest_result_id = result_id
    token = runner.claim(experiment)
    cancellation = Event()
    runner.run_cancels[experiment] = cancellation
    def fail(*args, **kwargs):
        if cancelled:
            assert runner.cancel(experiment)
            assert runner.query_cancel.get().is_set()
            raise HTTPException(499, '计算已取消或超时')
        raise HTTPException(502, 'warehouse offline')
    monkeypatch.setattr(runner, 'run_sql', fail)
    runner.execute(experiment, token, 'manual', cancellation)
    detail = client.get(path).json()
    listed = next(item for item in client.get('/api/experiments').json() if item['id'] == experiment)
    assert detail['result']['id'] == listed['latest']['id'] == result_id
    assert detail['last_error'] == listed['last_error'] == ('计算已取消或超时' if cancelled else 'warehouse offline')
    assert not detail['running'] and not listed['running'] and not runner.cancel(experiment)
    with SessionLocal.begin() as session:
        session.get(Experiment, experiment).last_error = None


def test_diagnostics(experiment):
    sample = runner.unit_sample(experiment, 10)
    assert len(sample['rows']) == 10 and sample['rows'][0]['unit_id'] == 'u0000'
    days = runner.exposure_days(experiment, 5)
    assert days['points'][0]['day'] == 'D0' and days['points'][0]['comparisons']
    aa = runner.simulate_aa(experiment, 10)
    assert aa['salts'] == 10 and aa['metrics'][0]['runs'] == 10
    for metric in aa['metrics']:
        assert len(metric['p_bins']) == 10 and sum(metric['p_bins']) == metric['runs']
        assert 0 <= metric['significant'] <= metric['runs']


def test_template_never_runs(experiment):
    template = client.post(f'/api/experiments/{experiment}/copy?as_template=true')
    assert template.status_code == 201 and template.json()['status'] == 'template'
    assert client.post(f"/api/experiments/{template.json()['id']}/run").status_code == 409
    draft = client.post(f"/api/experiments/{template.json()['id']}/copy").json()
    assert draft['status'] == 'draft' and draft['name'] == 'Runner test'


def test_experiment_dependency_cycle(experiment):
    from contextlib import ExitStack
    from app.api.scheduled_queries import apply_links
    from app.db import SessionLocal
    from app.models import ScheduledQuery

    with SessionLocal() as session, ExitStack() as files:
        task = ScheduledQuery(name='ETL', config={}, depends_on=[experiment])
        session.add(task)
        session.flush()
        with pytest.raises(HTTPException) as error:
            apply_links(session, files, experiment, [task.id])
        assert error.value.status_code == 422 and '循环' in error.value.detail


def test_publish_frozen_and_live_tiles(experiment):
    charts = [{'id': str(index), 'config': {'type': 'experiment', 'experimentId': experiment,
                                           'freezeExperiment': frozen}}
              for index, frozen in enumerate([True, True, False])]
    report = client.post('/api/dashboards', json={'name': 'Experiment report', 'document': {'charts': charts}}).json()
    path = '/api/dashboards/' + report['id']
    published = client.post(path + '/publish', json={'version': report['version']})
    assert published.is_success, published.text
    document = client.get(path + '/published').json()['document']
    first, second, live = [chart['config'] for chart in document['charts']]
    snapshot = first['experimentSnapshot']
    assert snapshot['id'] == experiment and snapshot == second['experimentSnapshot']
    assert not {'hypothesis', 'sql', 'sources', 'stats'} & snapshot.keys()
    assert 'experimentSnapshot' not in live and 'experimentSnapshots' not in document


def test_public_annotation_does_not_grant_live_results(experiment):
    from app.public_access import public_app
    from app.db import SessionLocal
    from app.experiments.models import ExperimentPermission
    public = TestClient(public_app)
    document = {'tabs': [{'id': 'week', 'name': 'Week', 'experimentAnnotations': [experiment]}],
                'charts': [{'id': 'fixed', 'config': {'type': 'experiment', 'experimentId': experiment,
                                                       'freezeExperiment': True}}]}
    report = client.post('/api/dashboards', json={'name': 'Annotated report', 'document': document}).json()
    assert client.post('/api/dashboards/' + report['id'] + '/publish', json={'version': report['version']}).is_success
    path = '/api/public/' + report['id']
    assert public.get(path + '/experiments/' + experiment + '/tile').status_code == 404
    ids = {'ids': [experiment, 'missing']}
    notes = public.post(path + '/experiments/annotations', json=ids).json()
    assert len(notes) == 1 and notes[0]['id'] == experiment
    assert set(notes[0]) == {'id', 'name', 'key', 'status', 'start', 'end', 'decision'}
    with SessionLocal.begin() as session:
        session.add(ExperimentPermission(id=experiment, role_ids=['restricted']))
    try:
        assert public.post(path + '/experiments/annotations', json=ids).json() == []
        view = public.get(path + '/published').json()
        assert view['document']['charts'][0]['config']['experimentSnapshot'] is None
    finally:
        with SessionLocal.begin() as session:
            session.delete(session.get(ExperimentPermission, experiment))
