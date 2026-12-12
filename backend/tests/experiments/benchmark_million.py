import time
from datetime import datetime
import duckdb
from app.experiments.sql_builder import Build, Dialect, Relation, path_literal
from app.main import app  # register tables in disposable storage
from app.db import SessionLocal
from app.experiments.models import Experiment
from app.experiments.runner import compute, analyse, pack_sql, unpack_sql
import json


def test_million(tmp_path):
    a, f = [path_literal(str(tmp_path / (k+'.parquet'))) for k in ['a','f']]
    amounts = ', '.join(f'i % {n+13} as value{n}' for n in range(10))
    with duckdb.connect() as c:
        c.execute('set threads=2')
        c.execute("set memory_limit='512MB'")
        c.execute(f"copy (select i as uid, 'sample' as exp, if(i%2=0,'A','B') as var, TIMESTAMP '2026-01-02' as ts from range(1000000) x(i)) to {a} (format parquet)")
        c.execute(f"copy (select i as uid, TIMESTAMP '2026-01-03' as ts, {amounts} from range(1000000) x(i)) to {f} (format parquet)")
    metrics = [(str(i),dict(type='mean',fact_source_id='F',value=dict(aggregation='sum',column=f'value{i}'))) for i in range(10)]
    cols = ['uid','exp','ts','var'] + [f'value{i}' for i in range(10)]
    rel = {k:Relation(f'read_parquet({p})',{v:v for v in cols}) for k,p in [('A',a),('F',f)]}
    src = {'assignment':dict(id='A',mapping=dict(unit='uid',timestamp='ts',experiment_key='exp',variant='var')), 'F':dict(id='F',mapping=dict(unit='uid',timestamp='ts'))}
    d = Dialect('duckdb')
    definitions = {key: {'name': key, 'definition': definition} for key, definition in metrics}
    design = benchmark_design()
    experiment = Experiment(id='benchmark', key='sample', document=design)
    baseline_peak = process_peak()
    wall, cpu = time.perf_counter(), time.process_time()
    builder = Build(d,rel,src,'sample',['A','B'],datetime(2026,1,1),datetime(2026,1,5),'exclude',metrics)
    prepared = (builder.start, builder.end, definitions, None, src, d, None, {}, builder)
    with SessionLocal() as session:
        result = compute(session, experiment, prepared=prepared)
    analysis, health = analyse(design, definitions, result['raw_stats'], result['raw_health'], None, builder.end, False)
    sql = result['sql']
    packed = pack_sql(sql)
    payload = json.dumps({'analysis': analysis, 'health': health, 'stats': result['raw_stats'],
                          'inputs': packed}, separators=(',', ':')).encode()
    elapsed, cpu_seconds = time.perf_counter() - wall, time.process_time() - cpu
    peak = process_peak()
    assert unpack_sql(packed) == sql
    assert analysis['units'] == {'A': 500000, 'B': 500000}
    assert len(analysis['comparisons']) == 10
    print({'case': 'local_1M_10', 'seconds': elapsed, 'cpu_seconds': cpu_seconds,
           'process_peak_before_bytes': baseline_peak, 'process_peak_after_bytes': peak,
           'result_json_bytes': len(payload), 'raw_sql_bytes': len(json.dumps(sql).encode()),
           'packed_sql_bytes': len(json.dumps(packed).encode())})
    assert elapsed < 30


def benchmark_design():
    return {'variants': [{'key': 'A', 'weight': .5, 'is_control': True}, {'key': 'B', 'weight': .5}],
            'metrics': {'primary': [str(i) for i in range(10)]}, 'stats': {'test': 'fixed'}}


def process_peak():
    """Process lifetime high-water mark, includes native DuckDB allocations and fixture creation."""
    import sys
    if sys.platform != 'win32':
        import resource
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024)
    import ctypes as ct
    from ctypes import wintypes
    class Counters(ct.Structure):
        _fields_ = [('size', wintypes.DWORD), ('faults', wintypes.DWORD), ('peak', ct.c_size_t),
                    ('rest', ct.c_size_t * 7)]
    counters = Counters()
    counters.size = ct.sizeof(counters)
    read = ct.WinDLL('psapi', use_last_error=True).GetProcessMemoryInfo
    read.argtypes = [wintypes.HANDLE, ct.POINTER(Counters), wintypes.DWORD]
    if not read(wintypes.HANDLE(-1), ct.byref(counters), counters.size):
        raise ct.WinError(ct.get_last_error())
    return counters.peak


def test_warehouse_statistics_only():
    """Synthetic sufficient statistics. No network or warehouse latency is measured."""
    n = 5_000_000
    units = {'A': n, 'B': n}
    definitions = {str(i): {'name': str(i), 'definition': {'type': 'mean'}} for i in range(10)}
    raw = {'units': units, 'metrics': {key: {
        variant: {'n': n, 'sy': n * mean, 'syy': n * mean ** 2 + (n - 1) * 25}
        for variant, mean in [('A', 10), ('B', 10.01 + int(key) * .01)]} for key in definitions}}
    wall, cpu = time.perf_counter(), time.process_time()
    analysis, health = analyse(benchmark_design(), definitions, raw, {'units': units, 'all': 2 * n},
                               None, datetime(2026, 1, 5), False)
    elapsed = time.perf_counter() - wall
    print({'case': 'synthetic_statistics_10M_10', 'seconds': elapsed, 'cpu_seconds': time.process_time() - cpu})
    assert analysis['total_units'] == 10_000_000 and len(analysis['comparisons']) == 10
    assert all('welch_p' in row for row in analysis['comparisons'])
    assert elapsed < 1
