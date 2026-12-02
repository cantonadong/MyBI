import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from datetime import datetime, timedelta
from threading import Thread
from time import perf_counter
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, or_, select, update

from ..db import SessionLocal
from ..dynamic import SourceConfig, dynamic_slot, execute, next_run, stored_config, utc_iso, utc_now
from ..query_core import query_result
from ..models import Dashboard, DynamicSource, ScheduledQuery
from ..settings import settings
from ..storage import report_path, resource_identity, rollback_files, write_report

router = APIRouter(prefix='/api/scheduled-queries')


class ScheduledQueryRequest(SourceConfig):
    name: str = Field(min_length=1, max_length=255)
    depends_on: list[str] = Field(default_factory=list, max_length=100)


def checked_dependencies(session, query_id, ids):
    ids = list(dict.fromkeys(ids))
    graph = {item.id: item.depends_on or [] for item in session.scalars(select(ScheduledQuery))}
    if any(value not in graph or value == query_id for value in ids):
        raise HTTPException(422, '前置任务不存在')
    graph[query_id] = ids
    pending, seen = list(ids), set()
    while pending:  # a predecessor chain leading back to this task would never run
        current = pending.pop()
        if current == query_id:
            raise HTTPException(422, '前置任务不能形成循环')
        if current not in seen:
            seen.add(current)
            pending += graph.get(current, [])
    return ids


def payload(item: ScheduledQuery, session):
    # local_id: the short auto-increment ID shown to users (shared sequence with datasets and reports).
    return {'id': item.id, 'local_id': resource_identity('scheduled', item.id, session).number, 'name': item.name, 'schedule': item.schedule,
            **{key: item.config.get(key) for key in ('connection_id', 'database', 'mode', 'sql', 'schema_name', 'object_name')},
            'depends_on': item.depends_on or [], 'duration_seconds': item.duration_seconds, 'row_count': item.row_count, 'last_error': item.last_error,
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
        return [payload(item, session) for item in session.scalars(select(ScheduledQuery).order_by(ScheduledQuery.name))]


@router.post('', status_code=201)
def create_query(body: ScheduledQueryRequest):
    config, schedule = validated(body)
    with SessionLocal.begin() as session:
        item = ScheduledQuery(id=str(uuid4()), name=body.name.strip(), config=config, schedule=schedule, next_run_at=next_run(schedule))
        item.depends_on = checked_dependencies(session, item.id, body.depends_on)
        session.add(item)
        session.flush()
        return payload(item, session)


@router.put('/{query_id}')
def save_query(query_id: str, body: ScheduledQueryRequest):
    config, schedule = validated(body)
    with SessionLocal.begin() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item:
            raise HTTPException(404, '定时任务不存在')
        item.name, item.config, item.schedule, item.next_run_at = body.name.strip(), config, schedule, next_run(schedule)
        item.depends_on = checked_dependencies(session, query_id, body.depends_on)
        return payload(item, session)


@router.delete('/{query_id}', status_code=204)
def delete_query(query_id: str):
    token = claim(query_id)
    with SessionLocal.begin() as session:
        session.execute(delete(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token))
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


def release(query_id: str, token: str | None, error: str):
    """Record a run that ended without reporting (runner crashed or vanished)."""
    with SessionLocal.begin() as session:
        item = session.get(ScheduledQuery, query_id)
        if not item or item.lease_token is None or (token and item.lease_token != token):
            return
        finished = utc_now()
        session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == item.lease_token).values(
            lease_token=None, lease_until=None, run_pid=None, run_started_at=None, last_error=error, last_run_at=finished,
            next_run_at=next_run(item.schedule) if item.next_run_at and item.next_run_at.replace(tzinfo=None) <= finished.replace(tzinfo=None) else item.next_run_at))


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
    _execute_task(config, values)
    # last_run_at is when the latest run finished (success or failure).
    finished = utc_now()
    values['last_run_at'] = finished
    if values['duration_seconds'] is None:
        values['duration_seconds'] = (finished.replace(tzinfo=None) - started.replace(tzinfo=None)).total_seconds()
    with SessionLocal.begin() as session:
        session.execute(update(ScheduledQuery).where(ScheduledQuery.id == query_id, ScheduledQuery.lease_token == token).values(lease_token=None, lease_until=None, run_pid=None, run_started_at=None, next_run_at=next_run(schedule), **values))


def _execute_task(config, values):
    try:
        if config.get('mode') == 'sql':
            # Tasks run maintenance SQL (DELETE/INSERT) that must commit and may return no rows.
            started = perf_counter()
            with dynamic_slot(), query_result(config, config['sql'], read_only=False) as (result, _):
                values['row_count'] = result['row_count']
            values['duration_seconds'] = perf_counter() - started
        else:
            preview, values['duration_seconds'] = execute(config)
            values['row_count'] = len(preview.rows)
    except Exception as error:
        detail = error.detail if isinstance(error, HTTPException) else '定时任务执行失败，请检查服务日志'
        if isinstance(detail, dict):
            values['duration_seconds'] = detail.get('duration_seconds')
        values['last_error'] = (json.dumps(detail, ensure_ascii=False) if isinstance(detail, dict) else str(detail))[:2000]


def predecessors_done(depends_on, last_run_at, tasks):
    # Each predecessor must have finished without error after the dependent's last run (and not be running again).
    # Deleted predecessors no longer block.
    for value in depends_on or []:
        before = tasks.get(value)
        if before and (before.lease_token or before.last_error or not before.last_run_at
                       or (last_run_at and before.last_run_at <= last_run_at)):
            return False
    return True


def due_ids(now):
    with SessionLocal() as session:
        tasks = {item.id: item for item in session.scalars(select(ScheduledQuery))}
        due = session.scalars(select(ScheduledQuery.id).where(
            ScheduledQuery.next_run_at <= now,
            or_(ScheduledQuery.lease_until.is_(None), ScheduledQuery.lease_until <= now),
        ).order_by(ScheduledQuery.next_run_at))
        return [value for value in due if predecessors_done(tasks[value].depends_on, tasks[value].last_run_at, tasks)]


def report_predecessors_done(document, session):
    # The report's last refresh is its oldest dataset refresh; a never-refreshed dataset means it has not run yet.
    ids = report_dataset_ids(document)
    runs = [source.last_run_at for source in session.scalars(select(DynamicSource).where(DynamicSource.dataset_id.in_(ids)))] if ids else []
    last = None if not runs or None in runs else min(runs)
    tasks = {item.id: item for item in session.scalars(select(ScheduledQuery))}
    return predecessors_done(document.get('refreshSchedule', {}).get('depends_on'), last, tasks)

# Report refresh schedules ("每日定时查询" in a report) are listed on the scheduled-tasks page with the owning report.
def report_dataset_ids(document):
    ids = [source['id'] for source in document.get('datasets', []) if source.get('id')]
    ids += [chart['datasetId'] for chart in document.get('charts', []) if chart.get('datasetId')]
    return list(dict.fromkeys(ids))


def report_row(report: Dashboard, session):
    plan = report.document.get('refreshSchedule')
    ids = report_dataset_ids(report.document)
    sources = list(session.scalars(select(DynamicSource).where(DynamicSource.dataset_id.in_(ids)))) if ids else []
    if not plan or not sources:
        return None
    runs = [source for source in sources if source.last_run_at]
    errors = [source.last_error for source in sources if source.last_error]
    # A dataset's last_run_at is when its refresh started; the report's last run finished when the latest refresh did.
    finished = max((source.last_run_at + timedelta(seconds=source.duration_seconds or 0) for source in runs), default=None)
    started = active_runs.get('report:' + report.id)
    return {'id': report.id, 'local_id': resource_identity('report', report.id, session).number, 'name': report.name, 'schedule': plan,
            'depends_on': plan.get('depends_on') or [], 'dataset_count': len(sources), 'last_run_at': utc_iso(finished),
            'duration_seconds': sum(source.duration_seconds or 0 for source in runs) if runs else None,
            'last_error': errors[0] if errors else None, 'running': started is not None or any(source.lease_token is not None for source in sources),
            'started_at': utc_iso(started)}


@router.get('/reports')
def list_report_schedules():
    with SessionLocal.begin() as session:
        return [row for row in (report_row(report, session) for report in session.scalars(select(Dashboard).order_by(Dashboard.name))) if row]


@router.post('/reports/{report_id}/run')
def run_report_schedule(report_id: str):
    from ..dynamic import refresh
    with SessionLocal() as session:
        report = session.get(Dashboard, report_id)
        if not report:
            raise HTTPException(404, '报表不存在')
        ids = [source.dataset_id for source in session.scalars(select(DynamicSource).where(DynamicSource.dataset_id.in_(report_dataset_ids(report.document))))]
    if 'report:' + report_id in active_runs:
        raise HTTPException(409, '定时任务正在执行，请稍后再试')
    active_runs['report:' + report_id] = utc_now()

    def work():
        try:
            for dataset_id in ids:
                try:
                    refresh(dataset_id, force=True)
                except Exception:
                    pass  # the failure is recorded on the dataset and shown in the row status
        finally:
            active_runs.pop('report:' + report_id, None)
    Thread(target=work, daemon=True, name=f'report-refresh-{report_id}').start()
    with SessionLocal.begin() as session:
        return report_row(session.get(Dashboard, report_id), session)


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


class ReportDependencies(BaseModel):
    depends_on: list[str] = Field(default_factory=list, max_length=100)


@router.put('/reports/{report_id}/depends')
def save_report_dependencies(report_id: str, body: ReportDependencies):
    with ExitStack() as files, SessionLocal.begin() as session:
        report = session.get(Dashboard, report_id)
        if not report or not report.document.get('refreshSchedule'):
            raise HTTPException(404, '报表不存在')
        ids = list(dict.fromkeys(body.depends_on))
        if any(not session.get(ScheduledQuery, value) for value in ids):
            raise HTTPException(422, '前置任务不存在')
        files.enter_context(rollback_files([report_path(report_id, session), settings.report_root / f'{report_id}.json']))
        report.document = {**report.document, 'refreshSchedule': {**report.document['refreshSchedule'], 'depends_on': ids}}
        report.version += 1
        session.flush()
        write_report(report_id, session)
        return report_row(report, session)
