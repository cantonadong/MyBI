from fastapi.testclient import TestClient

from app.main import app
from app.storage import atomic_copy


def test_cache_replacement_and_deletion_preserve_snapshots(tmp_path):
    previous, current, cache = (tmp_path / name for name in ('first', 'second', 'cache/day'))
    previous.write_bytes(b'previous')
    current.write_bytes(b'current')
    atomic_copy(previous, cache, immutable=True)
    atomic_copy(current, cache, immutable=True)
    assert cache.read_bytes() == b'current'
    cache.unlink()
    assert previous.read_bytes() == b'previous'
    assert current.read_bytes() == b'current'


def test_compact_report_list_keeps_display_fields_and_idle_status():
    client = TestClient(app)
    report = client.post('/api/dashboards', json={'name': 'Summary', 'document': {'charts': [], 'datasets': []}}).json()
    row = next(item for item in client.get('/api/dashboards?compact=true').json() if item['id'] == report['id'])
    assert 'document' not in row
    for field in ('name', 'pages', 'owner', 'published', 'local_id', 'fingerprint'):
        assert row[field] == report[field]
    assert client.get(f"/api/scheduled-queries/reports/{report['id']}/running").json() is False


def test_export_across_batch_boundary():
    client = TestClient(app)
    text = 'region\tamount\n' + '\n'.join(f'North\t{i}' for i in range(2050))
    dataset = client.post('/api/imports/paste', json={'name': 'Batches', 'text': text}).json()
    rows = client.get(f"/api/datasets/{dataset['id']}/export-rows").json()['rows']
    assert sorted(row[1] for row in rows) == list(range(2050))


def test_report_archive_after_removing_a_column_preserves_rows_and_legend_order():
    client = TestClient(app)
    dataset = client.post('/api/imports/paste', json={
        'name': 'Grouped', 'text': 'region\tteam\tamount\tdrop\nA\tZ\t1\tx\nB\tY\t3\ty\nB\tZ\t2\tz'
    }).json()
    fields = ['region', 'team', 'amount']
    updated = client.patch(f"/api/datasets/{dataset['id']}/fields", json={
        'version': dataset['version'], 'field_order': fields
    }).json()
    assert updated['row_count'] == 3
    archive = client.post('/api/dashboards/export', json={
        'name': 'Sample', 'document': {'datasets': [updated], 'charts': []}
    })
    assert archive.status_code == 200
    imported = client.post('/api/dashboards/import', files={'file': ('sample.zip', archive.content)})
    assert imported.status_code == 201
    new_id = imported.json()['document']['datasets'][0]['id']
    assert new_id != dataset['id']
    result = client.post(f'/api/datasets/{new_id}/view-query', json={
        'fields': fields, 'dimension': 'region', 'second_dimension': 'team',
        'measure': 'amount', 'aggregation': 'sum', 'chart_type': 'bar'
    }).json()
    assert result['legend_order'] == ['Z', 'Y']
    assert [row['amount'] for row in result['rows']] == [1, 3, 2]
