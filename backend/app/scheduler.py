import logging
from datetime import timezone
from threading import Event
from time import monotonic
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select

from .db import SessionLocal
from .dynamic import Schedule, refresh, utc_now
from .models import Dashboard, DynamicSource
from .api.cloud_sync import sync_if_due
from .api.report_flow import start_flow
from .api.scheduled_queries import due_ids, report_predecessors_done, run_query

logger = logging.getLogger('mybi.scheduler')


def run(stop: Event):
    next_sync = 0
    next_deadline_check = 0
    while not stop.is_set():
        if monotonic() >= next_sync:
            try:
                from .experiments.folders import synchronize
                synchronize()
            except Exception:
                logger.exception('Unable to synchronize experiment folders')
            next_sync = monotonic() + 60
        try:
            now = utc_now()
            with SessionLocal() as session:
                reports = session.scalars(select(Dashboard).where(
                    Dashboard.document['refreshSchedule'].as_string().is_not(None)))
                available = select(DynamicSource.dataset_id).where(
                    DynamicSource.config['sync_requires_connection'].as_boolean().is_not(True),
                    or_(DynamicSource.lease_until.is_(None), DynamicSource.lease_until <= now))
                managed = set()
                flows: list[tuple[str, list[str], object]] = []
                for report in reports:
                    if 'refreshSchedule' not in report.document:
                        continue
                    plan = Schedule.model_validate(report.document['refreshSchedule'])
                    sources = {source['id'] for source in report.document.get('datasets', [])}
                    sources.update(chart['datasetId'] for chart in report.document.get('charts', []) if chart.get('datasetId'))
                    managed.update(sources)
                    if not plan.enabled:
                        continue
                    local = now.astimezone(ZoneInfo(plan.timezone))
                    hour, minute = map(int, plan.time.split(':'))
                    due = local.replace(hour=hour, minute=minute, second=0, microsecond=0, fold=0)
                    if due > local or not sources:
                        continue
                    cutoff = due.astimezone(timezone.utc)
                    pending = list(session.scalars(available.where(
                        DynamicSource.dataset_id.in_(sources),
                        or_(DynamicSource.last_run_at.is_(None), DynamicSource.last_run_at < cutoff))))
                    if pending and report_predecessors_done(report.document, session):
                        flows.append((report.id, pending, cutoff))
                due_sources = available.where(DynamicSource.next_run_at <= now).order_by(DynamicSource.next_run_at)
                ids = [identity for identity in session.scalars(due_sources) if identity not in managed]
            # A due report runs its flow in the background (upstream tasks first, then its datasets); one still running
            # is left alone, and a dataset already refreshed since the due time is not refreshed again.
            for report_id, dataset_ids, cutoff in flows:
                try:
                    start_flow(report_id, dataset_ids, scheduled_after=cutoff)
                except Exception:
                    logger.warning('Scheduled refresh of report %s could not start.', report_id)
            for dataset_id in ids:
                if stop.is_set():
                    break
                try:
                    refresh(dataset_id, force=True, due_only=True)
                except Exception:
                    logger.warning('Scheduled refresh failed for dataset %s; see dataset execution status.', dataset_id)
            for query_id in due_ids(utc_now()):
                if stop.is_set():
                    break
                try:
                    run_query(query_id, due_only=True)
                except Exception:
                    logger.warning('Scheduled query %s was skipped; it may be running elsewhere.', query_id)
        except Exception:
            logger.exception('Unable to poll scheduled datasets')
        try:
            from .experiments.runner import run_due
            run_due()
        except Exception:
            logger.exception('Unable to start scheduled experiment computations')
        if monotonic() >= next_deadline_check:
            next_deadline_check = monotonic() + 60
            try:
                from .experiments.notify import deadlines
                deadlines()
            except Exception:
                logger.exception('Unable to check experiment deadlines')
        try:
            sync_if_due()
        except Exception:
            logger.exception('Unable to start cloud sync')
        stop.wait(15)


if __name__ == '__main__':
    import signal
    logging.basicConfig(level=logging.INFO)
    shutdown = Event()
    signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
    signal.signal(signal.SIGINT, lambda *_: shutdown.set())
    run(shutdown)
