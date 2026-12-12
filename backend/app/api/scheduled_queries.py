import json
import os
import re
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from datetime import datetime, timedelta
from threading import Event, Thread
from time import perf_counter, sleep
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select, update

from ..db import SessionLocal
from ..experiments.models import Experiment, ExperimentEvent
from ..dynamic import SourceConfig, dynamic_slot, execute, next_run, stored_config, utc_iso, utc_now
from ..query_core import query_cancel, query_result
from ..models import Dashboard, DynamicSource, ResourceIdentity, ScheduledQuery, remember_deleted
from ..settings import settings
from ..storage import current_owner, report_path, resource_identity, rollback_files, write_report

router = APIRouter(prefix='/api/scheduled-queries')


class ScheduledQueryRequest(SourceConfig):
    name: str = Field(min_length=1, max_length=255)
    depends_on: list[str] = Field(default_factory=list, max_length=100)
    # Downstream nodes (tasks or report refreshes) that wait for this one; None leaves them unchanged.
    downstream: list[str] | None = Field(default=None, max_length=100)


# Upstream/downstream links form one graph whose nodes are scheduled tasks and report refresh schedules
# ("每日定时查询"). A node's depends_on lists its upstream nodes; downstream is the reverse view.
def link_graph(session):
    # A report's own upstream tasks (report_id set) are not nodes: they run inside that report's refresh.
    tasks = {item.id: item for item in session.scalars(select(ScheduledQuery).where(ScheduledQuery.report_id.is_(None)))}
    reports = {item.id: item for item in session.scalars(
        select(Dashboard).where(Dashboard.document['refreshSchedule'].as_string().is_not(None)))
        if isinstance(item.document.get('refreshSchedule'), dict)}
    graph = {key: list(item.depends_on or []) for key, item in tasks.items()}
    graph.update({key: list(item.document['refreshSchedule'].get('depends_on') or []) for key, item in reports.items()})
    graph.update({key: list(values or []) for key, values in session.execute(
        select(Experiment.id, Experiment.document['depends_on']).where(Experiment.status.in_(['draft', 'running'])))})
    return tasks, reports, graph


def downstream_map(graph):
    result = {}
    for key, values in graph.items():
        for value in values:
            result.setdefault(value, []).append(key)
    return result


def apply_links(session, files, node_id, upstream, downstream=None):
    """Set a node's upstream (and optionally downstream) links, rejecting unknown nodes and cycles; returns its upstream."""
    tasks, reports, graph = link_graph(session)
    original = graph.copy()
    graph.setdefault(node_id, [])
    upstream = list(dict.fromkeys(upstream))
    if any(value not in graph or value == node_id for value in upstream):
        raise HTTPException(422, '上游任务不存在')
    graph[node_id] = upstream
    if downstream is not None:
        downstream = set(downstream)
        if any(value not in graph or value == node_id for value in downstream):
            raise HTTPException(422, '下游任务不存在')
        for key, values in graph.items():
            if key != node_id and (key in downstream) != (node_id in values):
                graph[key] = values + [node_id] if key in downstream else [value for value in values if value != node_id]
    ensure_acyclic(graph)
    changed = []
    for key, values in graph.items():
        if key not in tasks and key not in reports and key != node_id and original.get(key) != values:
            experiment = session.get(Experiment, key)
            if (experiment.document.get('depends_on') or []) != values:
                if len(values) > 10 or experiment.computing:
                    raise HTTPException(409, '实验正在计算或前置任务超过 10 个')
                experiment.document = {**experiment.document, 'depends_on': values}
                experiment.version += 1
                session.add(ExperimentEvent(experiment_id=key, kind='update', actor=current_owner(session), detail={'fields': ['depends_on']}))
        elif key in tasks and (tasks[key].depends_on or []) != values:
            tasks[key].depends_on = values
        elif key in reports and (reports[key].document['refreshSchedule'].get('depends_on') or []) != values:
            report = reports[key]
            files.enter_context(rollback_files([report_path(key, session), settings.report_root / f'{key}.json']))
            report.document = {**report.document, 'refreshSchedule': {**report.document['refreshSchedule'], 'depends_on': values}}
            report.version += 1
            changed.append(key)
    session.flush()
    for key in changed:
        write_report(key, session)
    return upstream


def ensure_acyclic(graph):
    state = {}
    def visit(key):  # a chain leading back to a node would never run
        if state.get(key) == 1:
            raise HTTPException(422, '上下游不能形成循环')
        if state.get(key) == 2:
            return
        state[key] = 1
        for value in graph.get(key, []):
            if value in graph:
                visit(value)
        state[key] = 2
    for key in graph:
        visit(key)


@router.get('/experiments')
def experiment_nodes():
    with SessionLocal() as session:
        query = (select(Experiment.id, ResourceIdentity.number, Experiment.name, Experiment.document['depends_on'])
                 .outerjoin(ResourceIdentity, (ResourceIdentity.kind == 'experiment') & (ResourceIdentity.resource_id == Experiment.id))
                 .where(Experiment.status.in_(['draft', 'running'])).order_by(Experiment.name))
        return [{'id': key, 'local_id': number, 'name': name, 'depends_on': dependencies or [], 'kind': 'experiment'}
                for key, number, name, dependencies in session.execute(query)]


def payload(item: ScheduledQuery, session, graph=None, downstream=None):
    # local_id: the short auto-increment ID shown to users (shared sequence with datasets and reports).
    graph = graph if graph is not None else link_graph(session)[2]
    downstream = downstream if downstream is not None else downstream_map(graph)
    return {'id': item.id, 'local_id': resource_identity('scheduled', item.id, session).number, 'name': item.name, 'schedule': item.schedule,
            **{key: item.config.get(key) for key in ('connection_id', 'database', 'mode', 'sql', 'schema_name', 'object_name')},
            'depends_on': [value for value in item.depends_on or [] if value in graph], 'downstream': downstream.get(item.id, []),
            'duration_seconds': item.duration_seconds, 'row_count': item.row_count, 'last_error': item.last_error,
            'last_run_at': utc_iso(item.last_run_at), 'next_run_at': utc_iso(item.next_run_at),
            'running': item.lease_token is not None, 'started_at': utc_iso(item.run_started_at) if item.lease_token else None}


def validated(body: ScheduledQueryRequest):
    # Same rules as dynamic datasets: saved connection only, query executed through the shared core.
    if not body.connection_id:
        raise HTTPException(422, '请选择已保存的连接')
    if not body.name.strip():
        raise HTTPException(422, '名称不能为空')
    return stored_config(body), body.schedule.model_dump()


@router.get('')
def list_queries():
    with SessionLocal.begin() as session:
        tasks, _, graph = link_graph(session)
        downstream = downstream_map(graph)
        return [payload(item, session, graph, downstream) for item in sorted(tasks.values(), key=lambda item: item.name)]


@router.post('', status_code=201)
def create_query(body: ScheduledQueryRequest):
    config, schedule = validated(body)
    with ExitStack() as files, SessionLocal.begin() as session:
        item = ScheduledQuery(id=str(uuid4()), name=body.name.strip(), config=config, schedule=schedule, next_run_at=next_run(schedule))
        item.depends_on = apply_links(session, files, item.id, body.depends_on, body.downstream)
        session.add(item)
        session.flush()
        return payload(item, session)


@router.put('/{query_id}')
def save_query(query_id: str, body: ScheduledQueryRequest):
    config, schedule = validated(body)
    with ExitStack() as files, SessionLocal.begin() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item:
            raise HTTPException(404, '定时任务不存在')
        item.name, item.config, item.schedule, item.next_run_at = body.name.strip(), config, schedule, next_run(schedule)
        item.depends_on = apply_links(session, files, query_id, body.depends_on, body.downstream)
        return payload(item, session)


@router.delete('/{query_id}', status_code=204)
def delete_query(query_id: str):
    token = claim(query_id)
    with SessionLocal.begin() as session:
        session.execute(delete(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token))
        remember_deleted(session, 'scheduled', query_id)
        for item in session.scalars(select(ScheduledQuery)):
            if query_id in (item.depends_on or []):
                item.depends_on = [value for value in item.depends_on if value != query_id]


# Start times of report refreshes started from the page (for the live elapsed time), kept per process.
active_runs: dict[str, datetime] = {}

# Each task run executes in its own detached process (app.task_runner), so restarting or updating the service
# does not stop a running task; the run's lease, pid and start time live in the database.


def spawn_runner(query_id: str, token: str):
    backend = Path(__file__).resolve().parents[2]
    log = settings.snapshot_root.parent / 'logs' / 'task-runner.log'
    log.parent.mkdir(parents=True, exist_ok=True)
    detached = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
    try:
        with log.open('ab') as output:
            process = subprocess.Popen([sys.executable, '-c', f'import sys; sys.path.insert(0, {str(backend)!r}); from app.task_runner import main; main()', query_id, token],
                                       cwd=os.getcwd(), stdin=subprocess.DEVNULL, stdout=output, stderr=output, **detached)
    except OSError:
        release(query_id, token, '定时任务执行失败，请检查服务日志')
        raise HTTPException(503, '定时任务执行失败，请检查服务日志') from None
    with SessionLocal.begin() as session:
        session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token).values(run_pid=process.pid))
    return process


def release(query_id: str, token: str | None, error: str) -> bool:
    """Record a run that ended without reporting (runner crashed, vanished or was stopped); True if it was still leased."""
    with SessionLocal.begin() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item or item.lease_token is None or (token and item.lease_token != token):
            return False
        finished = utc_now()
        result = session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == item.lease_token).values(
            lease_token=None, lease_until=None, run_pid=None, run_started_at=None, last_error=error, last_run_at=finished,
            duration_seconds=(finished.replace(tzinfo=None) - item.run_started_at.replace(tzinfo=None)).total_seconds() if item.run_started_at else None,
            next_run_at=next_run(item.schedule) if item.next_run_at and item.next_run_at.replace(tzinfo=None) <= finished.replace(tzinfo=None) else item.next_run_at))
        return result.rowcount == 1


def kill_runner(pid: int):
    """Last resort when a stopped runner does not exit on its own: end it and its children."""
    if not process_alive(pid):
        return
    if os.name == 'nt':
        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        import signal
        try:
            os.killpg(pid, signal.SIGKILL)  # the runner leads its own session (start_new_session)
        except (ProcessLookupError, PermissionError):
            pass


def process_alive(pid: int | None) -> bool:
    if not pid:
        return False
    if os.name == 'nt':
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def release_orphaned_runs():
    # Called at service start: runs whose runner process is gone were interrupted; live runners keep going.
    with SessionLocal() as session:
        leased = [(item.id, item.lease_token, item.run_pid) for item in session.scalars(select(ScheduledQuery).where(ScheduledQuery.lease_token.is_not(None)))]
    for query_id, token, pid in leased:
        if not process_alive(pid):
            release(query_id, token, '执行被中断（服务重启），请重新执行')


@router.post('/{query_id}/run')
def run_now(query_id: str):
    spawn_runner(query_id, claim(query_id))
    with SessionLocal.begin() as session:
        return payload(session.get(ScheduledQuery, query_id), session)


STOP_GRACE_SECONDS = 15


@router.post('/{query_id}/stop')
def stop_query(query_id: str):
    # Releasing the lease ends the run: the runner notices, cancels its query on the database and exits; one that has
    # not exited after the grace period is killed.
    with SessionLocal() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item:
            raise HTTPException(404, '定时任务不存在')
        token, pid = item.lease_token, item.run_pid
    if not token or not release(query_id, token, '已手动终止'):
        raise HTTPException(409, '定时任务未在执行')
    if pid:
        def finish():
            for _ in range(STOP_GRACE_SECONDS * 2):
                if not process_alive(pid):
                    return
                sleep(0.5)
            kill_runner(pid)
        Thread(target=finish, daemon=True, name=f'task-stop-{query_id}').start()
    with SessionLocal.begin() as session:
        return payload(session.get(ScheduledQuery, query_id), session)


def claim(query_id: str, due_only=False):
    now = utc_now()
    token = str(uuid4())
    conditions = [ScheduledQuery.id == query_id, or_(ScheduledQuery.lease_until.is_(None), ScheduledQuery.lease_until <= now)]
    if due_only:
        conditions.append(ScheduledQuery.next_run_at <= now)
    with SessionLocal.begin() as session:
        if not session.get(ScheduledQuery, query_id):
            raise HTTPException(404, '定时任务不存在')
        result = session.execute(update(ScheduledQuery).where(*conditions).values(lease_token=token, lease_until=now + timedelta(seconds=settings.dynamic_timeout_seconds + 120), run_pid=None, run_started_at=now))
        if result.rowcount != 1:
            raise HTTPException(409, '定时任务正在执行，请稍后再试')
    return token


def run_query(query_id: str, due_only=False):
    """Scheduler: run in a detached process and wait, so due tasks still run one after another."""
    token = claim(query_id, due_only)
    spawn_runner(query_id, token).wait()
    release(query_id, token, '定时任务执行失败，请检查服务日志')  # no-op when the runner recorded its result


def execute_claimed(query_id: str, token: str):
    """Runs inside the runner process: execute and record the outcome on the task."""
    with SessionLocal() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item or item.lease_token != token:
            return
        config, schedule, started = item.config, item.schedule, item.run_started_at or utc_now()
    values = {'row_count': None, 'last_error': None, 'duration_seconds': None}
    def renew(seconds):  # keep the lease while waiting to retry, so the scheduler does not start the task again
        with SessionLocal.begin() as session:
            session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token).values(lease_until=utc_now() + timedelta(seconds=seconds + settings.dynamic_timeout_seconds + 120)))
    # A stop releases the lease (stop_query); losing it cancels the query here, which also cancels it on the database.
    cancellation, finished = Event(), Event()
    def watch_lease():
        while not finished.wait(1):
            try:
                with SessionLocal() as session:
                    if session.scalar(select(ScheduledQuery.lease_token).where(ScheduledQuery.id == query_id)) != token:
                        cancellation.set()
                        return
            except Exception:
                pass  # a busy database only delays the check
    watcher = Thread(target=watch_lease, daemon=True)
    watcher.start()
    context = query_cancel.set(cancellation)
    try:
        _execute_task(config, values, renew)
    finally:
        query_cancel.reset(context)
        finished.set()
    if cancellation.is_set():
        return
    # last_run_at is when the latest run finished (success or failure).
    finished = utc_now()
    values['last_run_at'] = finished
    if values['duration_seconds'] is None:
        values['duration_seconds'] = (finished.replace(tzinfo=None) - started.replace(tzinfo=None)).total_seconds()
    with SessionLocal.begin() as session:
        session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token).values(lease_token=None, lease_until=None, run_pid=None, run_started_at=None, next_run_at=next_run(schedule), **values))


SERIALIZABLE_RETRY_DELAYS = (10, 30, 60)  # seconds before each retry
_OWN_COMMIT = re.compile(r'\b(commit|rollback)\b|(^|;)\s*(end|abort)\s*(transaction|work)?\s*(;|$)', re.IGNORECASE)


def _serializable_conflict(error):
    # Redshift ERROR 1023 "Serializable isolation violation": a concurrent transaction on the same table won and this
    # one was rolled back. Retrying later is the documented fix.
    detail = error.detail if isinstance(error, HTTPException) else None
    message = str(detail.get('message', '') if isinstance(detail, dict) else detail or '')
    return 'serializable isolation violation' in message.lower()


def _execute_task(config, values, renew=None):
    try:
        if config.get('mode') == 'sql':
            # Tasks run maintenance SQL (DELETE/INSERT) that must commit and may return no rows. The script runs as one
            # transaction, so a serializable conflict rolls all of it back and the whole script can run again — unless
            # it commits on its own, when an earlier part may already be saved.
            retries = () if _OWN_COMMIT.search(config['sql']) else SERIALIZABLE_RETRY_DELAYS
            started = perf_counter()
            for attempt in range(len(retries) + 1):
                try:
                    with dynamic_slot(), query_result(config, config['sql'], read_only=False) as (result, _):
                        values['row_count'] = result['row_count']
                    break
                except HTTPException as error:
                    if attempt >= len(retries) or not _serializable_conflict(error):
                        raise
                    if renew:
                        renew(retries[attempt])
                    cancellation = query_cancel.get()
                    if cancellation.wait(retries[attempt]) if cancellation else sleep(retries[attempt]):
                        raise HTTPException(499, '查询已取消')
            values['duration_seconds'] = perf_counter() - started
        else:
            preview, values['duration_seconds'] = execute(config)
            values['row_count'] = len(preview.rows)
    except Exception as error:
        detail = error.detail if isinstance(error, HTTPException) else '定时任务执行失败，请检查服务日志'
        if isinstance(detail, dict):
            values['duration_seconds'] = detail.get('duration_seconds')
        values['last_error'] = (json.dumps(detail, ensure_ascii=False) if isinstance(detail, dict) else str(detail))[:2000]


def report_state(document, session):
    # A report refresh is busy while any of its datasets refreshes, failed if any failed, and last finished when its
    # oldest dataset refresh ran (a never-refreshed dataset means it has not run yet).
    ids = report_dataset_ids(document)
    sources = session.execute(select(DynamicSource.lease_token, DynamicSource.last_error, DynamicSource.last_run_at)
                              .where(DynamicSource.dataset_id.in_(ids))).all() if ids else []
    runs = [source.last_run_at for source in sources]
    return (any(source.lease_token for source in sources), any(source.last_error for source in sources),
            None if not runs or None in runs else min(runs))


def node_states(session, ids):
    """Only load predecessors of due jobs, never unrelated task SQL or report documents."""
    if not ids:
        return {}
    states = {key: (busy, bool(error), finished) for key, busy, error, finished in session.execute(
        select(ScheduledQuery.id, ScheduledQuery.lease_token.is_not(None), ScheduledQuery.last_error, ScheduledQuery.last_run_at)
        .where(ScheduledQuery.report_id.is_(None), ScheduledQuery.id.in_(ids)))}
    for key, document in session.execute(select(Dashboard.id, Dashboard.document).where(Dashboard.id.in_(ids))):
        if isinstance(document.get('refreshSchedule'), dict):
            states[key] = report_state(document, session)
    states.update({key: (busy, bool(error), finished) for key, busy, error, finished in session.execute(
        select(Experiment.id, Experiment.computing, Experiment.last_error, Experiment.last_run_at)
        .where(Experiment.id.in_(ids), Experiment.status.in_(['draft', 'running'])))})
    return states


def predecessors_done(depends_on, last_run_at, states):
    # Each upstream node must have finished without error after the dependent's last run (and not be running again).
    # Deleted upstream nodes no longer block.
    for value in depends_on or []:
        before = states.get(value)
        if before and (before[0] or before[1] or not before[2] or (last_run_at and before[2] <= last_run_at)):
            return False
    return True


def due_ids(now):
    with SessionLocal() as session:
        due = session.execute(select(ScheduledQuery.id, ScheduledQuery.depends_on, ScheduledQuery.last_run_at).where(
            ScheduledQuery.report_id.is_(None), ScheduledQuery.next_run_at <= now,
            or_(ScheduledQuery.lease_until.is_(None), ScheduledQuery.lease_until <= now),
        ).order_by(ScheduledQuery.next_run_at)).all()
        states = node_states(session, {key for _, deps, _ in due for key in deps or []})
        return [key for key, deps, last in due if predecessors_done(deps, last, states)]


def report_predecessors_done(document, session):
    deps = document.get('refreshSchedule', {}).get('depends_on')
    return not deps or predecessors_done(deps, report_state(document, session)[2], node_states(session, deps))


# Report refresh schedules ("每日定时查询" in a report) are listed on the scheduled-tasks page with the owning report.
def report_dataset_ids(document):
    ids = [source['id'] for source in document.get('datasets', []) if source.get('id')]
    ids += [chart['datasetId'] for chart in document.get('charts', []) if chart.get('datasetId')]
    return list(dict.fromkeys(ids))


def report_row(report: Dashboard, session):
    return next(report_rows([report], session, link_graph(session)[2]), None)


def report_rows(reports, session, graph):
    if not reports:
        return
    downstream = downstream_map(graph)
    datasets = {report.id: report_dataset_ids(report.document) for report in reports}
    ids = {key for keys in datasets.values() for key in keys}
    query = select(DynamicSource.dataset_id, DynamicSource.last_run_at, DynamicSource.last_error,
                   DynamicSource.duration_seconds, DynamicSource.lease_token).where(DynamicSource.dataset_id.in_(ids))
    statuses = {row.dataset_id: row for row in session.execute(query)}
    busy = set(session.scalars(select(ScheduledQuery.report_id).where(
        ScheduledQuery.report_id.in_(datasets.keys()), ScheduledQuery.lease_token.is_not(None))))
    numbers = dict(session.execute(select(ResourceIdentity.resource_id, ResourceIdentity.number).where(
        ResourceIdentity.kind == 'report', ResourceIdentity.resource_id.in_(datasets.keys()))).all())
    for report in reports:
        plan = report.document.get('refreshSchedule')
        sources = [statuses[key] for key in datasets[report.id] if key in statuses]
        if not plan or not sources:
            continue
        runs = [source for source in sources if source.last_run_at]
        errors = [source.last_error for source in sources if source.last_error]
        # A dataset's last_run_at is when its refresh started; the report's last run finished when the latest refresh did.
        finished = max((source.last_run_at + timedelta(seconds=source.duration_seconds or 0) for source in runs), default=None)
        started = active_runs.get('report:' + report.id)
        number = numbers[report.id] if report.id in numbers else resource_identity('report', report.id, session).number
        yield {'id': report.id, 'local_id': number, 'name': report.name, 'schedule': plan,
                'depends_on': [value for value in plan.get('depends_on') or [] if value in graph], 'downstream': downstream.get(report.id, []), 'dataset_count': len(sources), 'last_run_at': utc_iso(finished),
                'duration_seconds': sum(source.duration_seconds or 0 for source in runs) if runs else None,
                'last_error': errors[0] if errors else None, 'running': started is not None or report.id in busy or any(source.lease_token is not None for source in sources),
                'started_at': utc_iso(started)}


@router.get('/reports')
def list_report_schedules():
    with SessionLocal.begin() as session:
        _, reports, graph = link_graph(session)
        return list(report_rows(sorted(reports.values(), key=lambda item: item.name), session, graph))


class ReportScheduleToggle(BaseModel):
    enabled: bool


@router.put('/reports/{report_id}/enabled')
def toggle_report_schedule(report_id: str, body: ReportScheduleToggle):
    with ExitStack() as files, SessionLocal.begin() as session:
        report = session.get(Dashboard, report_id)
        if not report or not report.document.get('refreshSchedule'):
            raise HTTPException(404, '报表不存在')
        files.enter_context(rollback_files([report_path(report_id, session), settings.report_root / f'{report_id}.json']))
        report.document = {**report.document, 'refreshSchedule': {**report.document['refreshSchedule'], 'enabled': body.enabled}}
        report.version += 1
        session.flush()
        write_report(report_id, session)
        return report_row(report, session)


class ReportScheduleUpdate(BaseModel):
    enabled: bool
    time: str
    timezone: str
    serial: list[str] = Field(default_factory=list, max_length=1000)


@router.put('/reports/{report_id}/schedule')
def update_report_schedule(report_id: str, body: ReportScheduleUpdate):
    """The 定时任务 window opened from the scheduled-tasks list: the report's refresh time, zone, switch and run order."""
    from ..dynamic import Schedule
    schedule = Schedule.model_validate({'enabled': body.enabled, 'time': body.time, 'timezone': body.timezone}).model_dump()
    with ExitStack() as files, SessionLocal.begin() as session:
        report = session.get(Dashboard, report_id)
        if not report:
            raise HTTPException(404, '报表不存在')
        files.enter_context(rollback_files([report_path(report_id, session), settings.report_root / f'{report_id}.json']))
        current = report.document.get('refreshSchedule') if isinstance(report.document.get('refreshSchedule'), dict) else {}
        report.document = {**report.document, 'refreshSchedule': {**current, **schedule, 'depends_on': current.get('depends_on') or [], 'serial': [value for value in body.serial if isinstance(value, str)]}}
        report.version += 1
        session.flush()
        write_report(report_id, session)
        return report_row(report, session)


class ReportDependencies(BaseModel):
    depends_on: list[str] = Field(default_factory=list, max_length=100)
    downstream: list[str] | None = Field(default=None, max_length=100)


@router.put('/reports/{report_id}/depends')
def save_report_dependencies(report_id: str, body: ReportDependencies):
    with ExitStack() as files, SessionLocal.begin() as session:
        report = session.get(Dashboard, report_id)
        if not report or not report.document.get('refreshSchedule'):
            raise HTTPException(404, '报表不存在')
        apply_links(session, files, report_id, body.depends_on, body.downstream)
        return report_row(report, session)
