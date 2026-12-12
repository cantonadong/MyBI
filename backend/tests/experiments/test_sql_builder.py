"""Generated SQL: literal safety and a DuckDB end-to-end run checked against a direct Python computation."""
import random
from datetime import datetime, timedelta

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from fastapi import HTTPException

from app.experiments.runner import metric_rows
from app.experiments.sql_builder import Build, Dialect, Relation, literal, path_literal

BASE = datetime(2026, 11, 1)


@pytest.mark.parametrize('value', ['a\\b', 'x\x00y'])
def test_literal_rejects_escape_characters(value):
    with pytest.raises(HTTPException):
        literal(value)


def test_literal_doubles_quotes():
    assert literal("o'brien") == "'o''brien'"


@pytest.fixture()
def warehouse(tmp_path):
    random.seed(7)
    exposures, facts, expected = [], [], {'a': [], 'b': []}
    for index in range(2000):
        unit, variant = f'u{index:04d}', 'a' if index % 2 else 'b'
        exposed = BASE + timedelta(hours=index % 200)
        exposures.append((unit, 'exp', variant, exposed.isoformat(sep=' ')))
        total = 0.0
        for day in range(-3, 10):
            if random.random() < 0.4:
                amount = round(random.random() * 10, 2)
                facts.append((unit, (exposed + timedelta(days=day, minutes=5)).isoformat(sep=' '), amount))
                if 0 <= day < 7:
                    total += amount
        expected[variant].append(total)
    pq.write_table(pa.table({'uid': [r[0] for r in exposures], 'exp': [r[1] for r in exposures], 'var': [r[2] for r in exposures], 'ts': [r[3] for r in exposures]}), tmp_path / 'a.parquet')
    pq.write_table(pa.table({'uid': [r[0] for r in facts], 'ts': [r[1] for r in facts], 'amount': [r[2] for r in facts]}), tmp_path / 'f.parquet')
    relations = {'A': Relation(f"read_parquet({path_literal(str(tmp_path / 'a.parquet'))})", {k: k for k in ('uid', 'exp', 'var', 'ts')}),
                 'F': Relation(f"read_parquet({path_literal(str(tmp_path / 'f.parquet'))})", {k: k for k in ('uid', 'ts', 'amount')})}
    sources = {'A': {'id': 'A', 'mapping': {'unit': 'uid', 'timestamp': 'ts', 'experiment_key': 'exp', 'variant': 'var'}},
               'F': {'id': 'F', 'mapping': {'unit': 'uid', 'timestamp': 'ts'}}}
    sources['assignment'] = sources['A']
    return relations, sources, expected


def test_first_exposure_defines_audience_and_segment(warehouse):
    relations, sources, _ = warehouse
    relations['A'] = Relation("""(SELECT *, 'exp' AS exp FROM (VALUES
        ('in','a','2026-11-01','NZ'), ('in','a','2026-11-02','AU'),
        ('out','a','2026-11-01','AU'), ('out','a','2026-11-02','NZ'),
        ('multi','a','2026-11-01','NZ'), ('multi','b','2026-11-02','AU'),
        ('unknown','b','2026-11-01',NULL), ('unknown','b','2026-11-02','NZ')
    ) AS t(uid, var, ts, country))""", {k: k for k in ('uid', 'var', 'ts', 'country', 'exp')})
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE, BASE + timedelta(days=3),
                  slice_field='country', audience=[{'column': 'country', 'values': ['NZ']}])
    with duckdb.connect() as db:
        def units():
            return db.execute('WITH ' + ', '.join(build.prefix()) + ' SELECT unit_id, variant, seg FROM units ORDER BY unit_id').fetchall()
        assert units() == [('in', 'a', 'NZ')]
        build.multiple_exposure = 'first'
        assert units() == [('in', 'a', 'NZ'), ('multi', 'a', 'NZ')]
        build.audience = []
        assert units()[-1] == ('unknown', 'b', None)


def test_audience_and_calculated_metric(warehouse):
    relations, sources, expected = warehouse
    definition = {'type': 'mean', 'fact_source_id': 'F', 'value': {'expression': '[amount] * 2', 'aggregation': 'sum'},
                  'window': {'length_hours': 168}}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1),
                  BASE + timedelta(days=30), metrics=[('m', definition)],
                  audience=[{'column': 'var', 'op': 'in', 'values': ['a']}])
    sql, layout = build.metrics_sql()
    with duckdb.connect() as db:
        cursor = db.execute(sql)
        result = metric_rows([column[0] for column in cursor.description], cursor.fetchall(), layout, False)[0]['']
    assert set(result['units']) == {'a'}
    assert result['metrics']['m']['a']['sy'] == pytest.approx(2 * sum(expected['a']))


def test_retention_denominators_follow_complete_windows(warehouse):
    relations, sources, _ = warehouse
    relations['A'].sql = """(SELECT uid, 'exp' AS exp, var, TIMESTAMP '2026-11-01' + hr * INTERVAL '1 hour' AS ts
        FROM (VALUES ('a1','a',0), ('a2','a',24), ('b1','b',0), ('b2','b',12), ('b3','b',24)) AS x(uid,var,hr))"""
    relations['F'].sql = """(SELECT uid, TIMESTAMP '2026-11-01' + hr * INTERVAL '1 hour' AS ts, 1 AS amount
        FROM (VALUES ('a1',24), ('a2',47), ('b1',48), ('b2',36), ('b3',71)) AS x(uid,hr))"""
    metric = {'type': 'retention', 'fact_source_id': 'F', 'retention': {'day_from': 1, 'day_to': 1}}
    for hours, expected in [(48, {'a': (1, 1), 'b': (1, 0)}), (72, {'a': (2, 1), 'b': (3, 2)})]:
        build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE,
                      BASE + timedelta(hours=hours), metrics=[('d1', metric)])
        sql, layout = build.metrics_sql()
        with duckdb.connect() as db:
            cursor = db.execute(sql)
            result = metric_rows([col[0] for col in cursor.description], cursor.fetchall(), layout, False)[0]['']
        assert {key: (cell['n'], cell['sy']) for key, cell in result['metrics']['d1'].items()} == expected


def test_local_quantile_bootstrap(warehouse):
    from statistics import median
    from app.experiments.bootstrap import summarize
    relations, sources, expected = warehouse
    definition = {'type': 'quantile', 'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'},
                  'window': {'length_hours': 168}}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1),
                  BASE + timedelta(days=30), metrics=[('m', definition)], quantile={'q': 0.5})
    sql, _ = build.metrics_sql()
    with duckdb.connect() as db:
        cells, matched, latest = summarize(db.execute(sql).fetchall(), 0.5, 'm', 'b')
    for key, values in expected.items():
        assert cells[key]['q'] == pytest.approx(median(values))
        assert cells[key]['n'] == len(values)
        assert cells[key]['bootstrap_variance'] > 0
    assert matched > 0 and latest
    assert 'bootstrap_difference_ci' not in cells['b']
    low, high = cells['a']['bootstrap_difference_ci']
    assert low < high
    constant = [('a', 12, 100, 100, 100, None), ('b', 5, 120, 120, 120, None)]
    assert summarize(constant, 0.9, 'm', 'b')[0]['a']['bootstrap_difference_ci'] == [7, 7]


@pytest.mark.parametrize('mixed', [False, True])
def test_quantile_segments_keep_arm_counts(warehouse, mixed):
    from app.experiments.runner import segment_results
    from app.experiments.stats import slices
    relations, sources, expected = warehouse
    base = {'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'}, 'window': {'length_hours': 168}}
    metrics = {'p50': {'definition': {**base, 'type': 'quantile'}}}
    ordinary = []
    if mixed:
        metrics['mean'] = {'definition': {**base, 'type': 'mean'}}
        ordinary.append(('mean', metrics['mean']['definition']))
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1),
                  BASE + timedelta(days=30), metrics=ordinary, slice_field='exp')
    design = {'variants': [{'key': 'a'}, {'key': 'b', 'is_control': True}], 'metrics': {'primary': list(metrics)}}
    buckets, _ = segment_results(build, metrics, design, None)
    assert buckets['exp']['units'] == {key: len(values) for key, values in expected.items()}
    result = slices(design, metrics, {'exp': buckets})['exp']
    assert result['correction'] == 'bh'
    assert {row['metric'] for row in result['segments'][0]['comparisons']} == set(metrics)


def test_remote_sparse_quantiles_match_local_bootstrap(warehouse, monkeypatch):
    from app.experiments import runner
    relations, sources, _ = warehouse
    definition = {'type': 'quantile', 'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'},
                  'window': {'length_hours': 168}, 'quantile': {'q': 0.9}}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1),
                  BASE + timedelta(days=30), slice_field='exp')
    metrics = {'p90': {'definition': definition}}
    design = {'variants': [{'key': 'a'}, {'key': 'b', 'is_control': True}]}
    local, _ = runner.segment_results(build, metrics, design, None)
    execute = runner.run_sql
    def remote_query(dialect, config, sql, consume=None):
        headers, rows = execute(Dialect('duckdb'), config, sql)
        assert len(rows) == 2
        return consume(rows) if consume else (headers, rows)
    monkeypatch.setattr(runner, 'run_sql', remote_query)
    build.dialect = Dialect('postgres')
    remote, sql = runner.segment_results(build, metrics, design, None)
    assert 'ranked_quantiles' in sql and 'rn IN (' in sql
    assert remote == local


def test_event_quantile_resamples_units_and_filters_windows(warehouse):
    from app.experiments import runner
    relations, sources, _ = warehouse
    relations['A'].sql = """(SELECT uid, 'exp' AS exp, var, TIMESTAMP '2026-11-01' AS ts FROM
        (VALUES ('a1','a'), ('a2','a'), ('b1','b'), ('b2','b'), ('b3','b')) AS x(uid,var))"""
    relations['F'].sql = """(SELECT uid, TIMESTAMP '2026-11-01' + hr * INTERVAL '1 hour' AS ts, amount FROM
        (VALUES ('a1',1,1), ('a1',2,2), ('a2',1,10), ('a1',0,30), ('b1',1,4), ('b2',2,6),
                ('b2',3,80), ('b3',2,NULL)) AS x(uid,hr,amount))"""
    definition = {'type': 'quantile', 'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'},
                  'window': {'delay_hours': 1, 'length_hours': 2}, 'quantile': {'q': 0.5, 'level': 'event'}}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE, BASE + timedelta(days=1),
                  slice_field='exp')
    buckets, _ = runner.segment_results(build, {'m': {'definition': definition}}, {'variants': [{'key': 'a', 'is_control': True}]}, None)
    assert buckets['exp']['units'] == {'a': 2, 'b': 3}
    cells = buckets['exp']['metrics']['m']
    assert cells['a']['q'] == 2 and cells['a']['events'] == 3
    assert cells['b']['q'] == 5 and cells['b']['n'] == 2
    assert cells['a']['lo'] == 1.5 and cells['a']['hi'] == 10
    assert 'bootstrap_difference_ci' in cells['b']


def test_overlap_uses_other_window_and_first_exposure(warehouse):
    relations, sources, _ = warehouse
    relations['A'].sql = """(SELECT uid, exp, var, TIMESTAMP '2026-11-01' + hr * INTERVAL '1 hour' AS ts FROM
        (VALUES ('u','first','a',0), ('u','other','a',0), ('u','other','b',1), ('u','other','a',2))
        AS x(uid,exp,var,hr))"""
    build = Build(Dialect('duckdb'), relations, sources, 'first', ['a', 'b'], BASE, BASE + timedelta(days=1))
    build.other = Build(build.dialect, relations, sources, 'other', ['a','b'], BASE + timedelta(hours=1), build.end, 'first')
    with duckdb.connect() as db:
        assert db.execute('WITH ' + ', '.join(build.prefix()) + ' SELECT seg FROM units').fetchall() == [('b',)]


def test_mean_metric_matches_python(warehouse):
    relations, sources, expected = warehouse
    definition = {'type': 'mean', 'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'}, 'window': {'delay_hours': 0, 'length_hours': 168}, 'direction': 'increase'}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1), BASE + timedelta(days=30), 'exclude', [('m', definition)])
    sql, layout = build.metrics_sql()
    cursor = duckdb.connect().execute(sql)
    result = metric_rows([column[0] for column in cursor.description], cursor.fetchall(), layout, False)[0]['']
    for variant, values in expected.items():
        cell = result['metrics']['m'][variant]
        assert cell['n'] == len(values)
        assert abs(cell['sy'] - sum(values)) < 1e-6
        assert abs(cell['syy'] - sum(value * value for value in values)) < 1e-4


def test_aa_split_is_deterministic_and_balanced(warehouse):
    relations, sources, _ = warehouse
    definition = {'type': 'proportion', 'fact_source_id': 'F', 'proportion': {'min_count': 1}, 'direction': 'increase'}
    build = Build(Dialect('duckdb'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1), BASE + timedelta(days=30), 'exclude', [('m', definition)], aa_salts=5)
    sql, layout = build.metrics_sql()
    connection = duckdb.connect()
    first = connection.execute(sql).fetchall()
    assert sorted(first) == sorted(connection.execute(sql).fetchall())
    cursor = connection.execute(sql)
    buckets = metric_rows([column[0] for column in cursor.description], cursor.fetchall(), layout, True)[0]
    assert len(buckets) == 5
    for bucket in buckets.values():
        assert sum(bucket['units'].values()) == 1000          # control only
        assert 400 < bucket['units']['a'] < 600


def test_warehouse_scorecard_combines_health_audit_and_quantiles(warehouse, monkeypatch):
    from app.experiments import runner

    relations, sources, _ = warehouse
    mean = {'type': 'mean', 'fact_source_id': 'F', 'value': {'column': 'amount', 'aggregation': 'sum'},
            'window': {'length_hours': 168}}
    metrics = {'mean': {'definition': mean}}
    for level in ('unit', 'event'):
        metrics[level] = {'definition': {**mean, 'type': 'quantile', 'quantile': {'level': level, 'q': 0.5}}}
    build = Build(Dialect('postgres'), relations, sources, 'exp', ['a', 'b'], BASE - timedelta(days=1),
                  BASE + timedelta(days=30), metrics=[('mean', mean)])
    execute = runner.run_sql
    counts = []

    def remote_query(dialect, config, sql):
        headers, rows = execute(Dialect('duckdb'), config, sql)
        counts.append(len(rows))
        return headers, rows

    monkeypatch.setattr(runner, 'run_sql', remote_query)
    audit = ('SELECT 2000 AS audited_count, 1 AS audited_errors', {})
    buckets, _, health, _ = runner.warehouse_results(build, metrics, 'a', None, audit)
    assert audit[1] == {'count': 2000, 'errors': 1}
    assert sum(int(n) for kind, _, _, n in health if kind == 'daily') == 2000
    assert buckets['']['metrics']['unit']['a']['n'] == 1000
    assert buckets['']['metrics']['event']['b']['q'] is not None
    build.slice_field = 'exp'
    slices, _, _, _ = runner.warehouse_results(build, metrics, 'a', None)
    for key in metrics:
        for arm in build.variants:
            for field, value in buckets['']['metrics'][key][arm].items():
                assert slices['exp']['metrics'][key][arm][field] == pytest.approx(value)
    assert counts == [2, 2]
