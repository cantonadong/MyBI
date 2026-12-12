"""Experiment API: validation, optimistic locking, start guard, copy, power, and webhook validation."""
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def body(**changes):
    value = {'name': 'Button colour', 'key': 'button_colour',
             'variants': [{'key': 'control', 'weight': 0.5, 'is_control': True}, {'key': 'green', 'weight': 0.5}]}
    return {**value, **changes}


def test_organization_defaults_and_explicit_overrides(monkeypatch):
    monkeypatch.setenv('MYBI_EXPERIMENT_DEFAULTS', '{"test":"fixed","alpha":0.02,"cuped":false,"power":0.9}')
    defaults = client.get('/api/experiments/stats-defaults').json()
    assert defaults['test'] == 'fixed' and not defaults['cuped']
    item = client.post('/api/experiments', json=body(stats={'alpha': 0.05, 'cuped': True})).json()
    assert item['document']['stats'] == {**defaults, 'alpha': 0.05, 'cuped': True}
    monkeypatch.setenv('MYBI_EXPERIMENT_DEFAULTS', '{"planned_units":100}')
    assert client.get('/api/experiments/stats-defaults').status_code == 503
    assert client.get('/api/experiments/' + item['id']).json()['document']['stats'] == item['document']['stats']


def test_create_read_and_version_conflict():
    created = client.post('/api/experiments', json=body())
    assert created.status_code == 201
    item = created.json()
    assert item['status'] == 'draft'
    loaded = client.get('/api/experiments/' + item['id']).json()
    assert loaded['document']['variants'][1]['key'] == 'green'
    stale = client.put('/api/experiments/' + item['id'], json=body(name='Renamed', version=item['version'] - 1))
    assert stale.status_code == 409


def test_variant_validation():
    assert client.post('/api/experiments', json=body(variants=[{'key': 'a', 'weight': 0.5, 'is_control': True}, {'key': 'a', 'weight': 0.5}])).status_code == 422
    assert client.post('/api/experiments', json=body(variants=[{'key': 'a', 'weight': 0.5}, {'key': 'b', 'weight': 0.5}])).status_code == 422
    assert client.post('/api/experiments', json=body(variants=[{'key': 'a', 'weight': 0.4, 'is_control': True}, {'key': 'b', 'weight': 0.4}])).status_code == 422


def test_start_requires_assignment_metric_and_hypothesis():
    item = client.post('/api/experiments', json=body(key='start_guard')).json()
    started = client.post(f"/api/experiments/{item['id']}/transition", json={'action': 'start'})
    assert started.status_code == 422
    assert client.get('/api/experiments/' + item['id']).json()['status'] == 'draft'


def test_copy_is_a_draft():
    item = client.post('/api/experiments', json=body(key='copy_source')).json()
    copy = client.post(f"/api/experiments/{item['id']}/copy")
    assert copy.status_code == 201
    assert copy.json()['status'] == 'draft' and copy.json()['id'] != item['id']


def test_draft_cannot_backfill_and_can_be_deleted():
    item = client.post('/api/experiments', json=body(key='delete_me')).json()
    assert client.post(f"/api/experiments/{item['id']}/backfill").status_code in {409, 422}
    assert client.delete('/api/experiments/' + item['id']).status_code == 204
    assert client.get('/api/experiments/' + item['id']).status_code == 404


def test_unknown_dependency_is_rejected():
    assert client.post('/api/experiments', json=body(key='depends', depends_on=['missing-task'])).status_code == 422


def test_webhook_must_be_http():
    assert client.post('/api/experiments/notify-test', json={'webhook': 'ftp://example.com/hook', 'style': 'generic'}).status_code == 422


def test_mail_capability_only(monkeypatch):
    monkeypatch.setenv('MYBI_SMTP_HOST', 'smtp.example.invalid')
    monkeypatch.setenv('MYBI_SMTP_PORT', '465')
    monkeypatch.setenv('MYBI_SMTP_FROM', 'lab@example.invalid')
    monkeypatch.setenv('MYBI_EXPERIMENT_MAIL_TO', 'team@example.invalid')
    monkeypatch.setenv('MYBI_SMTP_USER', 'lab')
    monkeypatch.delenv('MYBI_SMTP_PASSWORD', raising=False)
    assert client.get('/api/experiments/notify-channels').json() == {'email': False}
    monkeypatch.setenv('MYBI_SMTP_PASSWORD', 'private')
    assert client.get('/api/experiments/notify-channels').json() == {'email': True}


def test_deadline_once_without_scheduled_calculation(monkeypatch):
    from app.db import SessionLocal
    from app.experiments import notify
    from app.experiments.models import Experiment, ExperimentEvent
    from sqlalchemy import delete

    sent = []
    monkeypatch.setattr(notify, 'deliver', lambda *args: sent.append(args))
    with SessionLocal.begin() as session:
        item = Experiment(key='deadline', name='Deadline', status='running', document={
            'end': '2020-01-01T09:00', 'timezone': 'UTC', 'notify': {'events': ['deadline'], 'language': 'en'}})
        session.add(item)
        session.flush()
        key = item.id
    try:
        notify.deadlines()
        notify.deadlines()
        assert sum(title == '[MyLab experiment] Deadline' for _, title, _ in sent) == 1
    finally:
        with SessionLocal.begin() as session:
            session.execute(delete(ExperimentEvent).where(ExperimentEvent.experiment_id == key))
            session.delete(session.get(Experiment, key))


def test_power_endpoint():
    result = client.post('/api/experiments/power', json={'kind': 'proportion', 'mean': 0.05, 'mde': 0.05, 'sequential': False}).json()
    assert abs(result['total_units'] - 238_606) <= 2


def test_template_excluded_from_insights_and_hypothesis_searchable():
    item = client.post('/api/experiments', json=body(key='searchable', hypothesis={'change': 'green button'})).json()
    before = client.get('/api/experiments/insights').json()['total']
    template = client.post(f"/api/experiments/{item['id']}/copy?as_template=true").json()
    assert template['status'] == 'template'
    assert client.get('/api/experiments/insights').json()['total'] == before
    rows = client.get('/api/experiments').json()
    assert next(row for row in rows if row['id'] == item['id'])['hypothesis']['change'] == 'green button'


def test_experiment_discussion_lifecycle():
    item = client.post('/api/experiments', json=body(key='discussion')).json()
    path = f"/api/dashboards/experiments/charts/{item['id']}/comments"
    assert client.post(path, json={'content': 'Check the baseline'}).status_code == 201
    assert client.get(path).json()[0]['content'] == 'Check the baseline'
    assert client.delete('/api/experiments/' + item['id']).status_code == 204
    assert client.get(path).json() == []
    assert client.post(path, json={'content': 'Missing'}).status_code == 404


def test_holdout_requires_two_arms_and_is_not_aa():
    invalid = body(global_holdout=True, is_aa=True)
    assert client.post('/api/experiments', json=invalid).status_code == 422


def test_alert_pages_and_pruned_snapshot():
    from app.db import SessionLocal
    from app.experiments.models import ExperimentEvent
    key = client.post('/api/experiments', json=body()).json()['id']
    with SessionLocal.begin() as session:
        for i in range(11):
            session.add(ExperimentEvent(experiment_id=key, kind='alert', detail={'text': str(i), 'result_id': 'gone'}))
    path = f'/api/experiments/{key}/events'
    assert len(client.get(path).json()) == 12
    first = client.get(path + '?page=0&alerts=true').json()
    last = client.get(path + '?page=1&alerts=true').json()
    assert first['total'] == 11 and len(first['items']) == 10 and len(last['items']) == 1
    assert len({row['id'] for row in first['items'] + last['items']}) == 11
    assert all(row['kind'] == 'alert' and not row['snapshot'] for row in first['items'])
    assert client.get(path + '?page=-1').status_code == 422


def test_sequential_and_guardrail_alerts():
    from app.experiments.notify import changes, TEXT
    result = {'settings': {'test': 'sequential'}, 'comparisons': [
        {'role': 'primary', 'significant': True}, {'role': 'guardrail', 'guardrail': 'fail'}]}
    assert {key for key, _ in changes('manual', None, result, [], TEXT['en'])} == {'significant', 'guardrail'}
    assert 'guardrail' not in dict(changes('manual', {'analysis': result}, result, [], TEXT['en']))


def test_insights_without_experiments_data():
    response = client.get('/api/experiments/insights')
    assert response.status_code == 200
    assert 'ship_rate' in response.json()
