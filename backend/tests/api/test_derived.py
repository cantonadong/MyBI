from fastapi.testclient import TestClient

from app.main import app


def test_arpdau_aggregates_before_matching_and_protects_sources():
    client = TestClient(app)
    def source(name, text):
        return client.post('/api/imports/paste', json={'name': name, 'text': text}).json()['id']

    nk = source('nk', 'market\trev\nAU\t4\nAU\t6\nNZ\t2\nUS\t5')
    prod = source('prod', 'country\tdau\nAU\t1\nAU\t3\nNZ\t0\nCA\t1')
    body = {'name': 'Revenue per active user', 'metric': 'ARPDAU', 'formula': '[A] / [B]',
            'a': {'id': nk, 'field': 'rev', 'dimensions': ['market']},
            'b': {'id': prod, 'field': 'dau', 'dimensions': ['country']}}
    expected = [['AU', 2.5], ['CA', None], ['NZ', None], ['US', None]]
    assert client.post('/api/imports/derived?preview=true', json=body).json()['rows'] == expected
    result = client.post('/api/imports/derived', json=body).json()
    assert client.get(f"/api/datasets/{result['id']}/export-rows").json()['rows'] == expected
    assert client.delete(f'/api/datasets/{nk}?confirm_references=true').status_code == 409
    body.update(dataset_id=result['id'], version=result['version'])
    assert client.post('/api/imports/derived', json=body).json()['id'] == result['id']
    assert client.post('/api/imports/derived', json=body).status_code == 409
