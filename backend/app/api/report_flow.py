"""A report's refresh flow (定时任务 dialog in the report editor). Each dynamic dataset of the report may have upstream
tasks (SQL run on a saved connection), and each task may have upstream tasks of its own. One task may feed several
downstream nodes (e.g. a daily SQL job used by four datasets): links form a graph without cycles, and a shared task
runs once per run, every downstream waiting for it. The tasks feeding one node run in parallel, or one after another
when the node is listed in the report's refreshSchedule.serial. A run starts at the most upstream tasks; a node runs
once everything feeding it has succeeded, and the datasets refresh last. Datasets run their flows side by side (the
shared query slots bound how many queries run at once)."""
import re
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select, update

from ..db import SessionLocal
from ..dynamic import Schedule, SourceConfig, cancel_refreshes, refresh, stored_config, utc_iso, utc_now
from ..models import Dashboard, DynamicSource, ScheduledQuery
from .scheduled_queries import (active_runs, claim, release, report_dataset_ids, report_row, spawn_runner, stop_query)

router = APIRouter(prefix='/api/scheduled-queries/reports')
AUTO_NAME = re.compile(r'前置任务(\d+)')


class Run:
    """One run of a report's flow, kept in this process: what still waits, each task's outcome (a shared task runs once),
    and when each dataset refresh started."""
    def __init__(self, nodes):
        self.started = utc_now()
        self.nodes = set(nodes)  # what this run covers; a node's upstream tasks outside it are not run
        self.waiting = set(nodes)
        self.refreshing: dict[str, datetime] = {}
        self.done: dict[str, Event] = {}
        self.ok: dict[str, bool] = {}
        self.stop = Event()
        self.lock = Lock()

    def begin(self, node):
        with self.lock:
            self.waiting.discard(node)


# Report id -> its runs in progress: the whole flow or part of it, plus reruns of nodes that failed meanwhile.
runs: dict[str, list[Run]] = {}
runs_lock = Lock()


def report_or_404(session, report_id) -> Dashboard:
    report = session.get(Dashboard, report_id)
    if not report:
        raise HTTPException(404, '报表不存在')
    return report


def dynamic_ids(document, session) -> list[str]:
    ids = report_dataset_ids(document)
    found = set(session.scalars(select(DynamicSource.dataset_id).where(DynamicSource.dataset_id.in_(ids)))) if ids else set()
    return [value for value in ids if value in found]


def report_tasks(session, report_id) -> list[ScheduledQuery]:
    return list(session.scalars(select(ScheduledQuery).where(ScheduledQuery.report_id == report_id).order_by(ScheduledQuery.position, ScheduledQuery.name)))


def children_of(tasks) -> dict[str, list[str]]:
    """Node id -> the tasks feeding it, in position order."""
    result: dict[str, list[str]] = {}
    for task in tasks:
        for target in task.targets or []:
            result.setdefault(target, []).append(task.id)
    return result


def upstream_of(children, node) -> list[str]:
    """Every task that runs (directly or indirectly) before node."""
    found, stack = [], list(children.get(node, []))
    while stack:
        value = stack.pop()
        if value in found:
            continue
        found.append(value)
        stack.extend(children.get(value, []))
    return found


def downstream_of(tasks, node) -> list[str]:
    """Every task and dataset that runs (directly or indirectly) after node."""
    targets = {item.id: list(item.targets or []) for item in tasks}
    found, stack = [], list(targets.get(node, []))
    while stack:
        value = stack.pop()
        if value in found:
            continue
        found.append(value)
        stack.extend(targets.get(value, []))
    return found


def task_payload(item: ScheduledQuery, waiting: set[str]):
    return {'id': item.id, 'name': item.name, 'connection_id': item.config.get('connection_id'), 'sql': item.config.get('sql', ''),
            'targets': list(item.targets or []), 'position': item.position, 'last_run_at': utc_iso(item.last_run_at), 'duration_seconds': item.duration_seconds,
            'row_count': item.row_count, 'last_error': item.last_error, 'running': item.lease_token is not None,
            'started_at': utc_iso(item.run_started_at) if item.lease_token else None, 'waiting': item.id in waiting}


def flow_payload(report_id: str):
    with SessionLocal() as session:
        report = report_or_404(session, report_id)
        ids = dynamic_ids(report.document, session)
        sources = {item.dataset_id: item for item in session.scalars(select(DynamicSource).where(DynamicSource.dataset_id.in_(ids)))} if ids else {}
        with runs_lock:
            report_runs = list(runs.get(report_id, []))
        waiting = set().union(*(run.waiting for run in report_runs))
        refreshing = {key: value for run in report_runs for key, value in run.refreshing.items()}
        datasets = {}
        for dataset_id, source in sources.items():
            # Same rules as the scheduled-tasks page: last time = when the refresh finished.
            finished = source.last_run_at + timedelta(seconds=source.duration_seconds or 0) if source.last_run_at else None
            started = refreshing.get(dataset_id)
            datasets[dataset_id] = {'last_run_at': utc_iso(finished), 'duration_seconds': source.duration_seconds, 'last_error': source.last_error,
                                    'running': source.lease_token is not None, 'started_at': utc_iso(started) if source.lease_token and started else None,
                                    'waiting': dataset_id in waiting}
        # run_nodes: what the runs in progress cover, so the dialog shows progress only on the tabs they touch.
        return {'tasks': [task_payload(item, waiting) for item in report_tasks(session, report_id)], 'datasets': datasets, 'running': bool(report_runs),
                'run_nodes': sorted(set().union(*(run.nodes for run in report_runs)))}


@router.get('/{report_id}/flow')
def get_flow(report_id: str):
    return flow_payload(report_id)


@router.get('/{report_id}/running')
def flow_running(report_id: str):
    with runs_lock:
        if runs.get(report_id):
            return True
    with SessionLocal() as session:
        if session.scalar(select(ScheduledQuery.id).where(
                ScheduledQuery.report_id == report_id, ScheduledQuery.lease_token.is_not(None)).limit(1)):
            return True
        active = set(session.scalars(select(DynamicSource.dataset_id).where(DynamicSource.lease_token.is_not(None))))
        return bool(active and active.intersection(report_dataset_ids(report_or_404(session, report_id).document)))


class FlowTaskRequest(BaseModel):
    name: str = Field(default='', max_length=255)
    connection_id: str = Field(min_length=1, max_length=36)
    sql: str = Field(min_length=1, max_length=100000)
    feeds: str | None = Field(default=None, max_length=36)  # creating only: the dataset or task it runs before


def task_config(body: FlowTaskRequest):
    if not body.sql.strip():
        raise HTTPException(422, '请输入查询 SQL')
    return stored_config(SourceConfig(connection_id=body.connection_id, mode='sql', sql=body.sql))


def unique_name(session, report_id, name, own_id=None):
    names = {item.name for item in report_tasks(session, report_id) if item.id != own_id}
    if not name:  # blank: the next free 前置任务n of this report
        number = max([int(match[1]) for value in names if (match := AUTO_NAME.fullmatch(value))], default=0) + 1
        while f'前置任务{number}' in names:
            number += 1
        return f'前置任务{number}'
    if name in names:
        raise HTTPException(409, '同一报表内任务名称不能重复')
    return name


def check_link(session, report, tasks, upstream: str, downstream: str):
    nodes = set(dynamic_ids(report.document, session)) | {item.id for item in tasks}
    if downstream not in nodes or upstream not in {item.id for item in tasks}:
        raise HTTPException(422, '上游或下游任务不存在')
    # downstream must not already run before upstream, or the two would wait for each other.
    if upstream == downstream or downstream in upstream_of(children_of(tasks), upstream):
        raise HTTPException(422, '上下游不能形成循环')


@router.post('/{report_id}/tasks', status_code=201)
def create_task(report_id: str, body: FlowTaskRequest):
    config = task_config(body)
    with SessionLocal.begin() as session:
        report = report_or_404(session, report_id)
        tasks = report_tasks(session, report_id)
        if body.feeds not in set(dynamic_ids(report.document, session)) | {item.id for item in tasks}:
            raise HTTPException(422, '上游或下游任务不存在')
        position = max((item.position for item in tasks), default=-1) + 1
        session.add(ScheduledQuery(id=str(uuid4()), name=unique_name(session, report_id, body.name.strip()), config=config,
                                   schedule=Schedule().model_dump(), next_run_at=None, depends_on=[], report_id=report_id,
                                   targets=[body.feeds], position=position))
    return flow_payload(report_id)


@router.put('/{report_id}/tasks/{task_id}')
def save_task(report_id: str, task_id: str, body: FlowTaskRequest):
    config = task_config(body)
    with SessionLocal.begin() as session:
        item = session.get(ScheduledQuery, task_id)
        if not item or item.report_id != report_id:
            raise HTTPException(404, '定时任务不存在')
        item.name, item.config = unique_name(session, report_id, body.name.strip(), task_id), config
    return flow_payload(report_id)


class TargetsRequest(BaseModel):
    targets: list[str] = Field(min_length=1, max_length=1000)


@router.put('/{report_id}/tasks/{task_id}/targets')
def save_targets(report_id: str, task_id: str, body: TargetsRequest):
    # The downstream nodes one task feeds (下游关联): linking and unlinking in one save; at least one stays.
    with SessionLocal.begin() as session:
        report = report_or_404(session, report_id)
        tasks = report_tasks(session, report_id)
        item = next((task for task in tasks if task.id == task_id), None)
        if not item:
            raise HTTPException(404, '定时任务不存在')
        targets = list(dict.fromkeys(body.targets))
        for target in targets:
            check_link(session, report, tasks, task_id, target)
        item.targets = targets
    return flow_payload(report_id)


class UpstreamsRequest(BaseModel):
    upstreams: list[str] = Field(default_factory=list, max_length=1000)


@router.put('/{report_id}/nodes/{node_id}/upstreams')
def save_upstreams(report_id: str, node_id: str, body: UpstreamsRequest):
    # 关联上级: which existing tasks run before a dataset or task (links only; tasks are created and deleted elsewhere).
    with SessionLocal.begin() as session:
        report = report_or_404(session, report_id)
        tasks = report_tasks(session, report_id)
        wanted = set(body.upstreams)
        for upstream in wanted:
            check_link(session, report, tasks, upstream, node_id)
        for item in tasks:
            linked = node_id in (item.targets or [])
            if item.id in wanted and not linked:
                item.targets = [*(item.targets or []), node_id]
            elif item.id not in wanted and linked:
                if len(item.targets) == 1:
                    raise HTTPException(409, '只用于这里的上游任务不能取消关联，请删除它')
                item.targets = [target for target in item.targets if target != node_id]
    return flow_payload(report_id)


def remove_tasks(session, tasks, doomed: set[str]):
    """Deletes tasks; a task left feeding nothing existed only for them and goes too."""
    while True:
        orphans = {item.id for item in tasks if item.id not in doomed and item.targets and all(target in doomed for target in item.targets)}
        if not orphans:
            break
        doomed |= orphans
    if any(item.lease_token for item in tasks if item.id in doomed):
        raise HTTPException(409, '定时任务正在执行，请稍后再试')
    for item in tasks:
        if item.id not in doomed and any(target in doomed for target in item.targets or []):
            item.targets = [target for target in item.targets if target not in doomed]
    session.execute(delete(ScheduledQuery).where(ScheduledQuery.id.in_(doomed)))


@router.delete('/{report_id}/tasks/{task_id}')
def delete_task(report_id: str, task_id: str):
    with SessionLocal.begin() as session:
        tasks = report_tasks(session, report_id)
        if task_id not in {item.id for item in tasks}:
            raise HTTPException(404, '定时任务不存在')
        remove_tasks(session, tasks, {task_id})
    return flow_payload(report_id)


def delete_report_tasks(session, report_id):
    session.execute(delete(ScheduledQuery).where(ScheduledQuery.report_id == report_id))


def run_task(task_id: str, run: Run) -> bool:
    run.begin(task_id)
    if run.stop.is_set():
        return False
    try:
        token = claim(task_id)
    except HTTPException:
        return False
    try:
        spawn_runner(task_id, token).wait()
    except HTTPException:
        return False
    release(task_id, token, '定时任务执行失败，请检查服务日志')  # no-op when the runner recorded its result
    with SessionLocal() as session:
        item = session.get(ScheduledQuery, task_id)
        return bool(item) and not item.last_error and not run.stop.is_set()


def mark(task_id: str, run: Run, message: str):
    """Records why a task did not run."""
    run.begin(task_id)
    with SessionLocal.begin() as session:
        session.execute(update(ScheduledQuery).where(ScheduledQuery.id == task_id, ScheduledQuery.lease_token.is_(None)).values(
            last_error=message, last_run_at=utc_now(), duration_seconds=None, row_count=None))


def run_upstream(node: str, children, serial: set[str], run: Run) -> bool:
    kids = [kid for kid in children.get(node, []) if kid in run.nodes]
    if not kids:
        return True
    if node in serial:
        for index, kid in enumerate(kids):
            if not run_once(kid, children, serial, run):
                return False  # later ones stay waiting unless another node needs them; the run end marks them
        return True
    results = {}
    threads = [Thread(target=lambda value=kid: results.__setitem__(value, run_once(value, children, serial, run)), daemon=True) for kid in kids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return all(results.values())


def run_once(task_id: str, children, serial, run: Run) -> bool:
    """Runs a task after its upstream tasks; a task shared by several downstream nodes runs once and they all wait."""
    with run.lock:
        done = run.done.get(task_id)
        owner = done is None
        if owner:
            done = run.done[task_id] = Event()
    if not owner:
        done.wait()
        return run.ok.get(task_id, False)
    ok = False
    try:
        if run_upstream(task_id, children, serial, run):
            ok = run_task(task_id, run)
        else:
            mark(task_id, run, '已终止' if run.stop.is_set() else '上游任务失败')
    finally:
        run.ok[task_id] = ok
        done.set()
    return ok


def run_dataset(dataset_id: str, children, serial, run: Run, scheduled_after=None):
    ok = run_upstream(dataset_id, children, serial, run)
    run.begin(dataset_id)
    if ok and not run.stop.is_set():
        run.refreshing[dataset_id] = utc_now()
        try:
            refresh(dataset_id, force=True, scheduled_after=scheduled_after)
        except Exception:
            pass  # recorded on the dataset and shown in its status
        return
    # Not refreshed: record why, which also counts as this schedule's run (the scheduler does not start it again).
    with SessionLocal.begin() as session:
        session.execute(update(DynamicSource).where(DynamicSource.dataset_id == dataset_id, DynamicSource.lease_token.is_(None)).values(
            last_run_at=utc_now(), duration_seconds=None, last_error='已终止' if run.stop.is_set() else '上游任务失败'))


def start_flow(report_id: str, dataset_ids: list[str] | None = None, serial: list[str] | None = None, scheduled_after=None, nodes: set[str] | None = None, overlap: bool = False) -> bool:
    """Runs the flows of the given datasets (default: all dynamic datasets of the report), or exactly the given nodes
    (tasks and datasets, each after those of its upstream tasks that are among them), in the background; False when
    the report's flow is already running, unless overlap (a rerun of nodes no run in progress still covers)."""
    with SessionLocal() as session:
        report = report_or_404(session, report_id)
        all_ids = dynamic_ids(report.document, session)
        ids = [value for value in (dataset_ids if dataset_ids is not None else all_ids) if value in all_ids]
        tasks = report_tasks(session, report_id)
        plan = report.document.get('refreshSchedule') or {}
    serial_nodes = set(serial if serial is not None else plan.get('serial') or [])
    children = children_of(tasks)
    if nodes is None:
        nodes = set(ids)
        for value in ids:
            nodes.update(upstream_of(children, value))
    task_ids = {item.id for item in tasks}
    nodes = {value for value in nodes if value in task_ids or value in all_ids}
    # The run starts from its last nodes (those feeding nothing else in it); each pulls in what runs before it.
    feeds = {item.id: item.targets or [] for item in tasks}
    ends = [value for value in nodes if not any(target in nodes for target in feeds.get(value, []))]
    with runs_lock:
        if not overlap and (report_id in runs or 'report:' + report_id in active_runs):
            return False
        run = Run(nodes)
        runs.setdefault(report_id, []).append(run)
        active_runs.setdefault('report:' + report_id, run.started)

    def work():
        try:
            threads = [Thread(target=run_dataset, args=(value, children, serial_nodes, run, scheduled_after), daemon=True) if value in all_ids
                       else Thread(target=run_once, args=(value, children, serial_nodes, run), daemon=True) for value in ends]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            # Tasks never reached (a serial group stopped early) are marked, so their status says why they did not run.
            for task_id in list(run.waiting):
                if task_id in task_ids:
                    mark(task_id, run, '已终止' if run.stop.is_set() else '已跳过')
        finally:
            with runs_lock:
                runs[report_id].remove(run)
                if not runs[report_id]:
                    runs.pop(report_id, None)
                    active_runs.pop('report:' + report_id, None)
    Thread(target=work, daemon=True, name=f'report-flow-{report_id}').start()
    return True


class RunRequest(BaseModel):
    # The editor sends the dialog's current parallel/serial choice, which may not be saved yet.
    serial: list[str] | None = Field(default=None, max_length=1000)


@router.post('/{report_id}/run')
def run_report(report_id: str, body: RunRequest | None = None):
    if not start_flow(report_id, serial=body.serial if body else None):
        raise HTTPException(409, '定时任务正在执行，请稍后再试')
    with SessionLocal.begin() as session:
        return report_row(session.get(Dashboard, report_id), session) or flow_payload(report_id)


class NodeRunRequest(RunRequest):
    # single: only this task or dataset; upstream: its upstream tasks first; downstream: then everything after it.
    scope: Literal['single', 'upstream', 'downstream'] = 'upstream'


@router.post('/{report_id}/nodes/{node_id}/run')
def run_report_node(report_id: str, node_id: str, body: NodeRunRequest):
    with SessionLocal() as session:
        report = report_or_404(session, report_id)
        tasks = report_tasks(session, report_id)
        ids = dynamic_ids(report.document, session)
        if node_id not in set(ids) | {item.id for item in tasks}:
            raise HTTPException(404, '定时任务不存在')
        leased = {item.id for item in tasks if item.lease_token} | (set(session.scalars(
            select(DynamicSource.dataset_id).where(DynamicSource.dataset_id.in_(ids), DynamicSource.lease_token.is_not(None)))) if ids else set())
    nodes = {node_id}
    if body.scope == 'upstream':
        nodes.update(upstream_of(children_of(tasks), node_id))
    elif body.scope == 'downstream':
        nodes.update(downstream_of(tasks, node_id))
    # While a run is in progress, a node it has finished (e.g. failed) may run again: what it still runs or waits for is left out.
    with runs_lock:
        report_runs = list(runs.get(report_id, []))
    if report_runs:
        busy = leased | set().union(*(run.waiting for run in report_runs))
        if node_id in busy:
            raise HTTPException(409, '该节点正在执行或等待执行')
        nodes -= busy
    if not start_flow(report_id, serial=body.serial, nodes=nodes, overlap=bool(report_runs)):
        raise HTTPException(409, '定时任务正在执行，请稍后再试')
    return flow_payload(report_id)


@router.post('/{report_id}/stop')
def stop_report(report_id: str):
    # Stops the report's flow (tasks not started yet are skipped), its running tasks and its datasets' refreshes.
    with SessionLocal() as session:
        report = report_or_404(session, report_id)
        ids = report_dataset_ids(report.document)
        running = [item.id for item in report_tasks(session, report_id) if item.lease_token]
    with runs_lock:
        report_runs = list(runs.get(report_id, []))
    for run in report_runs:
        run.stop.set()
    for task_id in running:
        try:
            stop_query(task_id)
        except HTTPException:
            pass  # finished meanwhile
    if not cancel_refreshes(ids) and not report_runs and not running:
        raise HTTPException(409, '定时任务未在执行')
    with SessionLocal.begin() as session:
        return report_row(session.get(Dashboard, report_id), session) or flow_payload(report_id)
