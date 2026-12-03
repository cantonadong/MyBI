import logging
from datetime import timezone
from threading import Event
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
    while not stop.is_set():
        try:
            now = utc_now()
            with SessionLocal() as session:
                reports = list(session.scalars(select(Dashboard)))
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
                    if due > local or not report_predecessors_done(report.document, session):
                        continue
                    cutoff = due.astimezone(timezone.utc)
                    candidates = session.scalars(select(DynamicSource.dataset_id).where(
                        DynamicSource.dataset_id.in_(sources),
                        or_(DynamicSource.last_run_at.is_(None), DynamicSource.last_run_at < cutoff),
                        or_(DynamicSource.lease_until.is_(None), DynamicSource.lease_until <= now),
                    ))
                    pending = [identity for identity in candidates if not session.get(DynamicSource, identity).config.get('sync_requires_connection')]
                    if pending:
                        flows.append((report.id, pending, cutoff))
                ids = list(session.scalars(select(DynamicSource.dataset_id).where(
                    DynamicSource.next_run_at <= now,
                    or_(DynamicSource.lease_until.is_(None), DynamicSource.lease_until <= now),
                ).order_by(DynamicSource.next_run_at)))
                ids = [identity for identity in ids if identity not in managed]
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
                with SessionLocal() as session:
                    source = session.get(DynamicSource, dataset_id)
                    if not source or source.config.get('sync_requires_connection'):
                        continue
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
