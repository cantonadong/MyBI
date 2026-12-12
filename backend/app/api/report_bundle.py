"""Report export/import as a zip: the report document, every dataset it uses, static data and dynamic source settings."""
import io
import json
import re
import shutil
import tempfile
import threading
import zipfile
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

import pyarrow.parquet as pq
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..db import SessionLocal
from ..dynamic import Schedule, next_run, refresh
from ..models import Dashboard, Dataset, DatasetSnapshot, DynamicSource, SavedConnection
from ..settings import settings
from ..storage import dataset_dir, dataset_manifest_path, rollback_files, write_dataset
from .dashboards import SaveDashboard, create_dashboard
from .datasets import DerivedMetric, get_pair, snapshot_path

router = APIRouter(prefix='/api/dashboards')
FORMAT = 'mybi-report'
DYNAMIC_KEYS = {'connection_id', 'redshift', 'host', 'port', 'database', 'user', 'tls', 'trust_server_certificate', 'mode', 'sql', 'schema_name', 'object_name', 'field_settings', 'annotation_fields', 'annotation_merge', 'sync_requires_connection'}


class ExportReport(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    document: dict


def dataset_ids(document: dict) -> list[str]:
    return list(dict.fromkeys([chart['datasetId'] for chart in document.get('charts', []) if chart.get('datasetId')] + [source['id'] for source in document.get('datasets', []) if isinstance(source, dict) and source.get('id')]))


def file_part(name: str) -> str:
    """A name usable as a Windows / macOS file or folder name."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '_', name or '').strip(' .')
    return cleaned[:80] or 'untitled'


@router.get('/{report_id}/export-sql')
def export_sql(report_id: str):
    """The report's SQL as a zip: one numbered folder per tab, in it one numbered folder per group of dynamic datasets
    sharing upstream tasks (a dataset with its own chain is a group of one), holding the SQL in run order."""
    from .report_flow import children_of, report_tasks
    with SessionLocal() as session:
        report = session.get(Dashboard, report_id)
        if not report:
            raise HTTPException(404, '报表不存在')
        name, document = report.name, report.document
        ids = dataset_ids(document)
        sources = {item.dataset_id: dict(item.config) for item in session.scalars(select(DynamicSource).where(DynamicSource.dataset_id.in_(ids)))} if ids else {}
        names = {item.id: item.name for item in session.scalars(select(Dataset).where(Dataset.id.in_(ids)))} if ids else {}
        linked = report_tasks(session, report_id)
        tasks = {item.id: {'name': item.name, 'sql': (item.config or {}).get('sql', ''), 'position': item.position} for item in linked}
        feeders = children_of(linked)

    def own_sql(config: dict) -> str:
        if config.get('sql'):
            return config['sql']
        if config.get('object_name'):  # a table / view source
            return f"SELECT * FROM {'.'.join(part for part in (config.get('schema_name'), config['object_name']) if part)};"
        return ''

    def upstream(dataset_id: str) -> dict[str, int]:
        # Task -> longest path to the dataset, so a task always comes after everything that runs before it.
        depth: dict[str, int] = {}
        def walk(node: str, level: int, trail: frozenset):
            for task_id in feeders.get(node, []):
                if task_id in trail or task_id not in tasks:
                    continue
                if level > depth.get(task_id, 0):
                    depth[task_id] = level
                walk(task_id, level + 1, trail | {task_id})
        walk(dataset_id, 1, frozenset())
        return depth

    def bundles(members: list[str]) -> list[tuple[str, list[tuple[str, str]]]]:
        """Datasets of one tab grouped by shared upstream tasks: each group is one folder holding the tasks (most
        upstream first) and then its datasets in tab order. A group's folder is named after its dataset, or after
        its most upstream task when several datasets share it."""
        groups: list[tuple[list[str], dict[str, int]]] = []
        for dataset_id in members:
            depth = upstream(dataset_id)
            joined = [group for group in groups if set(group[1]) & set(depth)]
            merged_ids, merged_depth = [dataset_id], dict(depth)
            for group in joined:
                groups.remove(group)
                merged_ids = group[0] + merged_ids
                for task_id, level in group[1].items():
                    merged_depth[task_id] = max(level, merged_depth.get(task_id, 0))
            groups.append((sorted(merged_ids, key=members.index), merged_depth))
        groups.sort(key=lambda group: members.index(group[0][0]))
        result = []
        for dataset_ids_, depth in groups:
            order = sorted(depth, key=lambda task_id: (-depth[task_id], tasks[task_id]['position'], tasks[task_id]['name']))
            steps = [(tasks[task_id]['name'], tasks[task_id]['sql']) for task_id in order] + [(names.get(value, value), own_sql(sources[value])) for value in dataset_ids_]
            title = names.get(dataset_ids_[0], dataset_ids_[0]) if len(dataset_ids_) == 1 or not order else tasks[order[0]]['name']
            result.append((title, steps))
        return result

    tabs = [tab for tab in document.get('tabs') or [] if isinstance(tab, dict)] or [{'id': 'main', 'name': '标签页 1'}]
    folders = {folder.get('id'): folder.get('datasetIds') or [] for folder in document.get('datasetFolders') or [] if isinstance(folder, dict)}
    placed: set[str] = set()
    groups: list[tuple[str, list[str]]] = []
    for tab in tabs:
        members = [value for value in folders.get(tab.get('id'), []) if value in sources and value not in placed]
        placed.update(members)
        if members:
            groups.append((tab.get('name') or '', members))
    rest = [value for value in ids if value in sources and value not in placed]
    if rest:
        groups.append(('未分组', rest))
    if not groups:
        raise HTTPException(422, '报表中没有动态数据集，没有可导出的 SQL')
    root = file_part(name)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for tab_index, (tab_name, members) in enumerate(groups, 1):
            for group_index, (title, steps) in enumerate(bundles(members), 1):
                folder = f'{root}/{tab_index:02d}_{file_part(tab_name)}/{group_index:02d}_{file_part(title)}'
                for step_index, (step_name, sql) in enumerate(steps, 1):
                    archive.writestr(f'{folder}/{step_index:02d}_{file_part(step_name)}.sql', (sql or '').rstrip() + '\n')
    filename = quote(f'{name} SQL.zip')
    return Response(buffer.getvalue(), media_type='application/zip', headers={'Content-Disposition': f"attachment; filename=\"report-sql.zip\"; filename*=UTF-8''{filename}"})


def export_path():
    with tempfile.TemporaryDirectory() as folder:
        yield Path(folder) / 'report.zip'


@router.post('/export')
def export_report(body: ExportReport, path_out: Path = Depends(export_path)):
    document = {key: value for key, value in body.document.items() if key != '_mybi'}
    entries = []
    ids = dataset_ids(document)
    with SessionLocal() as session:
        query = (select(Dataset.id, Dataset.name, DatasetSnapshot, DynamicSource, SavedConnection.name)
                 .select_from(Dataset)
                 .join(DatasetSnapshot, Dataset.current_snapshot_id == DatasetSnapshot.id)
                 .outerjoin(DynamicSource, DynamicSource.dataset_id == Dataset.id)
                 .outerjoin(SavedConnection, SavedConnection.id == DynamicSource.config['connection_id'].as_string())
                 .where(Dataset.id.in_(ids), DatasetSnapshot.status == 'SUCCEEDED'))
        records = {key: (name, snapshot, source, connection) for key, name, snapshot, source, connection in session.execute(query)}
    with zipfile.ZipFile(path_out, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for source_id in ids:
            if source_id not in records:
                continue
            name, snapshot, source, connection = records[source_id]
            path = snapshot_path(snapshot)
            entry = {'id': source_id, 'name': name, 'schema': snapshot.schema_json, 'kind': 'dynamic' if source else 'static'}
            if source:
                # Settings only, never the password; the data is fetched again after import.
                entry['dynamic'] = {'config': {key: value for key, value in source.config.items() if key != 'password'}, 'schedule': source.schedule, 'connection_name': connection}
                table = pq.read_schema(path).empty_table()
                data = io.BytesIO(); pq.write_table(table, data)
                archive.writestr(f'datasets/{source_id}.parquet', data.getvalue())
            else:
                archive.write(path, f'datasets/{source_id}.parquet')
            entries.append(entry)
        archive.writestr('report.json', json.dumps({'format': FORMAT, 'version': 1, 'name': body.name, 'document': document, 'datasets': entries}, ensure_ascii=False, indent=2))
    filename = quote(f'{body.name}.zip')
    return FileResponse(path_out, media_type='application/zip', headers={'Content-Disposition': f"attachment; filename=\"report.zip\"; filename*=UTF-8''{filename}"})


def create_dataset(name: str, parquet, schema: list, on_create=None) -> str:
    identity, snapshot_id = str(uuid4()), str(uuid4())
    root = dataset_dir(identity) / 'snapshots'
    root.mkdir(parents=True, exist_ok=True)
    candidate, published = root / f'.{snapshot_id}.parquet.tmp', root / f'{snapshot_id}.parquet'
    try:
        with pq.ParquetWriter(candidate, parquet.schema_arrow) as writer:
            for batch in parquet.iter_batches():
                writer.write_batch(batch)
        candidate.replace(published)
        with ExitStack() as files, SessionLocal.begin() as session:
            dataset = Dataset(id=identity, name=name)
            session.add(dataset); session.flush()
            session.add(DatasetSnapshot(id=snapshot_id, dataset_id=identity, schema_json=schema, row_count=parquet.metadata.num_rows, storage_uri=str(published.resolve())))
            session.flush()
            dataset.current_snapshot_id = snapshot_id
            files.enter_context(rollback_files([dataset_manifest_path(identity, session)]))
            if on_create:
                on_create(session, identity)
            write_dataset(identity, session)
    except Exception:
        candidate.unlink(missing_ok=True); published.unlink(missing_ok=True)
        raise
    return identity


def refresh_quietly(dataset_id: str):
    try:
        refresh(dataset_id, force=True)
    except Exception:
        pass  # refresh records last_error on the source; the dataset page shows it


@router.post('/import', status_code=201)
def import_report(file: UploadFile = File(...)):
    if file.file.seek(0, io.SEEK_END) > settings.max_upload_bytes:
        raise HTTPException(413, '文件过大')
    try:
        with zipfile.ZipFile(file.file) as archive:
            return import_archive(archive, file.filename)
    except zipfile.BadZipFile:
        raise HTTPException(422, '不是有效的 MyBI 报表导出文件') from None


def import_archive(archive, filename):
    try:
        bundle = json.loads(archive.read('report.json'))
    except (zipfile.BadZipFile, KeyError, ValueError):
        raise HTTPException(422, '不是有效的 MyBI 报表导出文件') from None
    if not isinstance(bundle, dict) or bundle.get('format') != FORMAT or not isinstance(bundle.get('document'), dict) or not isinstance(bundle.get('datasets'), list):
        raise HTTPException(422, '不是有效的 MyBI 报表导出文件')
    ids, warnings, refreshes = {}, [], []
    entries = bundle['datasets']
    if any(not isinstance(entry, dict) or not isinstance(entry.get('schema'), list)
           or not entry['schema'] or not all(isinstance(f, dict) for f in entry['schema']) for entry in entries):
        raise HTTPException(422, '导出文件中的数据集已损坏')
    for entry in sorted(entries, key=lambda item: 'derived' in item['schema'][-1]):
        try:
            old_id = str(UUID(str(entry['id'])))
            schema, name = entry['schema'], str(entry['name'])[:255]
        except (KeyError, ValueError, TypeError, OSError):
            raise HTTPException(422, '导出文件中的数据集已损坏') from None
        if 'derived' in schema[-1]:
            definition = schema[-1].pop('derived')
            try:
                spec = DerivedMetric.model_validate({**definition, 'name': name})
            except (ValueError, TypeError):
                raise HTTPException(422, '衍生指标配置无效') from None
            if spec.a.id in ids and spec.b.id in ids:
                spec.a.id, spec.b.id = ids[spec.a.id], ids[spec.b.id]
                # The newly imported sources have new snapshots. Require a fresh calculation.
                schema[-1]['derived'] = spec.model_dump(exclude={'name', 'dataset_id', 'version'})
            else:
                warnings.append({'dataset': name, 'code': 'derived_snapshot_only'})
        on_create = None
        if entry.get('kind') == 'dynamic':
            dynamic = entry.get('dynamic') or {}
            # Untrusted file: keep only known settings (never a password) and a valid schedule.
            config = {key: value for key, value in dict(dynamic.get('config') or {}).items() if key in DYNAMIC_KEYS}
            try:
                schedule = Schedule.model_validate(dynamic.get('schedule') or {}).model_dump()
            except ValueError:
                raise HTTPException(422, '导出文件中的数据集已损坏') from None
            with SessionLocal() as session:
                if config.get('connection_id') and not session.get(SavedConnection, config['connection_id']):
                    match = session.scalar(select(SavedConnection).where(SavedConnection.name == dynamic.get('connection_name'))) if dynamic.get('connection_name') else None
                    if match:
                        config['connection_id'] = match.id
                    else:
                        warnings.append({'dataset': name, 'code': 'connection_missing'})
            if not config.get('connection_id'):
                warnings.append({'dataset': name, 'code': 'password_required'})
            on_create = lambda session, dataset_id, config=config, schedule=schedule: session.add(DynamicSource(dataset_id=dataset_id, config=config, schedule=schedule, next_run_at=next_run(schedule)))
        with tempfile.SpooledTemporaryFile(max_size=4 * 1024 * 1024) as data:
            try:
                with archive.open(f'datasets/{old_id}.parquet') as source:
                    shutil.copyfileobj(source, data)
                data.seek(0)
                with pq.ParquetFile(data) as parquet:
                    if [field.get('name') for field in schema] != parquet.schema_arrow.names:
                        raise HTTPException(422, '导出文件中的数据集已损坏')
                    new_id = create_dataset(name, parquet, schema, on_create)
            except (KeyError, ValueError, TypeError, OSError) as error:
                if isinstance(error, OSError) and error.errno is not None:
                    raise
                raise HTTPException(422, '导出文件中的数据集已损坏') from None
        ids[old_id] = new_id
        if entry.get('kind') == 'dynamic':
            refreshes.append(new_id)
    text = json.dumps(bundle['document'], ensure_ascii=False)
    for old_id, new_id in ids.items():
        text = text.replace(old_id, new_id)
    document = json.loads(text)
    for dataset in document.get('datasets', []):
        if isinstance(dataset, dict) and dataset.get('derived') and dataset.get('id') in ids.values():
            item, snapshot = get_pair(dataset['id'])
            dataset.update(snapshot_id=snapshot.id, version=item.version)
            if 'derived' in snapshot.schema_json[-1]:
                dataset['derived'] = snapshot.schema_json[-1]['derived']
            else:
                dataset.pop('derived')
                dataset['import_method'] = 'upload'
    report = create_dashboard(SaveDashboard(name=str(bundle.get('name') or filename or 'Report')[:255], document=document))
    for dataset_id in refreshes:
        threading.Thread(target=refresh_quietly, args=(dataset_id,), daemon=True).start()
    return {**report, 'import_warnings': warnings}
