"""Synthetic list benchmark. Excludes fixture creation from the timings."""
from time import perf_counter, process_time
import tracemalloc
from sqlalchemy import event
from app.main import app
from app.db import SessionLocal, engine
from app.experiments.models import Experiment, ExperimentResult
from app.experiments.api import list_experiments
from app.storage import resource_identity

def test_list_cost():
    with SessionLocal.begin() as s:
        for i in range(120):
            item = Experiment(name=str(i), key=str(i))
            s.add(item)
            s.flush()
            resource_identity('experiment', item.id, s)
            result = ExperimentResult(experiment_id=item.id, stats={'unused':'x'*150000},
                                      inputs={'sql':'X'*50000}, analysis={'total_units':2000, 'slices': {'country': {'unused': 'y' * 100000}}})
            s.add(result)
            s.flush()
            item.latest_result_id = result.id
    calls=[]
    def count(*args):
        calls.append(1)
    list_experiments()
    event.listen(engine,'before_cursor_execute',count)
    tracemalloc.start()
    wall, cpu=perf_counter(), process_time()
    try:
        for i in range(5):
            rows=list_experiments()
        wall, cpu=perf_counter()-wall,process_time()-cpu
        peak=tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        event.remove(engine,'before_cursor_execute',count)
    assert len(rows)>=120
    assert len(calls) == 10
    assert sum((item['latest'] or {}).get('total_units') == 2000 for item in rows) >= 120
    print('120 rows / query: %.1fms wall %.1fms CPU %.2fMiB peak Python allocations %.1f SQL'%(wall*200,cpu*200,peak/1048576,len(calls)/5))
