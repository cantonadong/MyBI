"""Settings → export everything: one zip with the database (reports, datasets, scheduled tasks, connections, portals,
users / roles / permissions, profile, comments, published pages), all stored data files and the browser-side settings.

Passwords are never exported: they are removed from the database copy and the key that encrypts them is left out,
so saved connections and dynamic sources need their passwords entered again after a restore."""
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from ..settings import PROJECT_ROOT, settings

router = APIRouter(prefix='/api/settings')
FORMAT = 'mybi-backup'
# Tables whose JSON config may hold an encrypted password.
PASSWORD_TABLES = ('saved_connections', 'dynamic_sources', 'scheduled_queries')
# Small settings files kept beside the database; secret.key (password key), logs and temporary previews are excluded.
DATA_FILES = ('public-access.json', 'manager-locale.txt', 'shared-connections.json')


class ExportAll(BaseModel):
    # Settings kept in the browser (theme, number formats, display, auto-save, language …).
    local_settings: dict[str, str] = Field(default_factory=dict)


def database_path() -> Path:
    prefix = 'sqlite:///'
    if not settings.database_url.startswith(prefix):
        raise HTTPException(422, '当前数据库不支持全部导出')
    return Path(settings.database_url[len(prefix):])


def add_tree(archive: zipfile.ZipFile, root: Path, prefix: str):
    if not root.exists():
        return
    for path in root.rglob('*'):
        if path.is_file() and not path.name.endswith('.tmp'):
            archive.write(path, f'{prefix}/{path.relative_to(root).as_posix()}')


@router.post('/export-all')
def export_all(body: ExportAll):
    zip_path = build_backup(body.local_settings)
    filename = f"MyBI-backup-{datetime.now().strftime('%Y%m%d-%H%M')}.zip"
    return FileResponse(zip_path, media_type='application/zip', filename=filename, background=BackgroundTask(lambda: Path(zip_path).unlink(missing_ok=True)))


def build_backup(local_settings: dict[str, str]) -> str:
    """Writes the full backup to a temporary zip and returns its path; the caller deletes it."""
    handle, zip_path = tempfile.mkstemp(suffix='.zip'); os.close(handle)
    handle, db_copy = tempfile.mkstemp(suffix='.db'); os.close(handle)
    try:
        # A consistent copy even while the app keeps writing, then passwords are stripped from the copy only.
        # sqlite3's context manager only commits; the connections are closed explicitly so the copy can be zipped / deleted.
        source, target = sqlite3.connect(database_path()), sqlite3.connect(db_copy)
        try:
            source.backup(target)
            tables = {row[0] for row in target.execute("select name from sqlite_master where type='table'")}
            for table in PASSWORD_TABLES:
                if table in tables:
                    target.execute(f"update {table} set config = json_remove(config, '$.password', '$.sync_requires_connection') where json_valid(config)")
            if 'experiments' in tables:
                target.execute("UPDATE experiments SET document=json_replace(document,'$.notify.webhook','', '$.notify.email',json('false')) WHERE json_valid(document)")
            if 'experiment_results' in tables:
                target.execute("UPDATE experiment_results SET inputs=json_remove(inputs,'$.design.notify') WHERE json_valid(inputs)")
            target.commit()
            target.execute('vacuum')  # drop the stripped passwords from free pages too
        finally:
            source.close(); target.close()
        with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('manifest.json', json.dumps({
                'format': FORMAT, 'version': 1, 'created_at': datetime.now(timezone.utc).isoformat(),
                'contents': ['database', 'datasets', 'reports', 'snapshots', 'settings'],
                'local_settings': {key: value for key, value in local_settings.items() if key.startswith(('mybi.', 'data-workbench.'))},
            }, ensure_ascii=False, indent=2))
            archive.write(db_copy, 'database/mybi.db')
            add_tree(archive, settings.dataset_root, 'datasets')
            add_tree(archive, settings.report_root, 'reports')
            add_tree(archive, settings.snapshot_root, 'snapshots')
            for name in DATA_FILES:
                path = PROJECT_ROOT / 'data' / name
                if path.is_file():
                    archive.write(path, f'data/{name}')
    except BaseException:
        Path(zip_path).unlink(missing_ok=True)
        raise
    finally:
        Path(db_copy).unlink(missing_ok=True)
    return zip_path


# Import: content is merged (rows whose id already exists are kept as they are), settings are replaced.
# Order matters for references; tables with a unique name map a same-named existing row instead of adding a copy.
MERGE_TABLES = ('saved_connections', 'departments', 'directory_users', 'roles', 'datasets', 'dataset_snapshots', 'dynamic_sources',
                'scheduled_queries', 'dashboards', 'published_dashboards', 'report_permissions', 'portals', 'chart_comments',
                'experiment_entities', 'experiment_sources', 'experiment_metrics', 'experiments', 'experiment_results', 'experiment_events', 'experiment_allocations', 'experiment_permissions')
UNIQUE_NAMES = {'saved_connections': 'name', 'departments': 'name', 'directory_users': 'username', 'roles': 'name'}
PRIMARY_KEYS = {'dynamic_sources': 'dataset_id', 'report_permissions': 'report_id'}
LABELS = {'datasets': 'datasets', 'dashboards': 'reports', 'scheduled_queries': 'scheduled', 'saved_connections': 'connections', 'portals': 'portals',
          'directory_users': 'users', 'roles': 'roles', 'departments': 'departments', 'chart_comments': 'comments',
          'experiment_entities': 'experiment_entities', 'experiment_sources': 'experiment_sources', 'experiment_metrics': 'experiment_metrics', 'experiments': 'experiments'}


def columns(db, schema: str, table: str) -> list[str]:
    return [row[1] for row in db.execute(f'pragma {schema}.table_info({table})')]


@router.post('/import-all')
async def import_all(file: UploadFile = File(...)):
    handle, zip_path = tempfile.mkstemp(suffix='.zip'); os.close(handle)
    try:
        with open(zip_path, 'wb') as stream:
            shutil.copyfileobj(file.file, stream)
        return merge_backup(zip_path)
    finally:
        file.file.close()
        Path(zip_path).unlink(missing_ok=True)


# Rows that exist on both sides are replaced by the backup's row when its version is higher (cloud sync).
VERSIONED_TABLES = ('datasets', 'dashboards', 'experiments', 'experiment_metrics', 'experiment_entities', 'experiment_sources', 'experiment_allocations', 'experiment_permissions')
# Column naming the owning resource, per table: cloud sync skips rows of resources deleted on this machine.
DELETED_KEYS = {'dashboards': 'id', 'published_dashboards': 'id', 'report_permissions': 'report_id', 'chart_comments': 'dashboard_id',
                'datasets': 'id', 'dataset_snapshots': 'dataset_id', 'dynamic_sources': 'dataset_id', 'scheduled_queries': 'id', 'portals': 'id',
                'experiments': 'id', 'experiment_results': 'experiment_id', 'experiment_events': 'experiment_id', 'experiment_permissions': 'id', 'experiment_metrics': 'id', 'experiment_entities': 'id', 'experiment_sources': 'id'}


# Cloud sync replaces this machine's content with another machine's newer upload: every content table, in reference
# order (cleared in reverse). Machine-local things stay: passwords, the local account, profile, settings files, and
# the state of runs in progress here.
REPLACE_TABLES = ('resource_identities', *MERGE_TABLES)
RUN_STATE = {'scheduled_queries': ('lease_until', 'lease_token', 'run_pid', 'run_started_at'), 'dynamic_sources': ('lease_until', 'lease_token'),
             'experiments': ('lease_until', 'lease_token')}


def local_experiment_channels(document, local_document=None):
    """Never import a notification destination or enable email on a different machine."""
    data = json.loads(document)
    local = (json.loads(local_document).get('notify') or {}) if local_document else {}
    notify = data.get('notify')
    if notify is None and local:
        data['notify'] = notify = dict(local)
    if isinstance(notify, dict):
        notify['webhook'] = local.get('webhook') or ''
        notify['email'] = local.get('email') is True
    return json.dumps(data, separators=(',', ':'))


def copy_results(db, shared, *, merge=False, skip_deleted=False):
    # Immutable result payloads can be much larger than RAM. Keep the copy inside the import transaction.
    names = ', '.join(shared)
    fields = ', '.join("json_remove(src.inputs, '$.design.notify')" if name == 'inputs' else f'src.{name}' for name in shared)
    conditions = ['EXISTS (SELECT 1 FROM main.experiments e WHERE e.id = src.experiment_id)']
    if merge:
        conditions.append('NOT EXISTS (SELECT 1 FROM main.experiment_results r WHERE r.id = src.id)')
    if skip_deleted:
        conditions.append('NOT EXISTS (SELECT 1 FROM main.deleted_resources d WHERE d.id = src.experiment_id)')
    return db.execute(f'INSERT INTO main.experiment_results ({names}) SELECT {fields} '
                      f'FROM backup.experiment_results src WHERE {" AND ".join(conditions)}').rowcount


def validate_current_links(db):
    """Reject incomplete live references before committing a restore or cloud merge."""
    missing = db.execute("""SELECT 1 FROM main.datasets d LEFT JOIN main.dataset_snapshots s
        ON s.id=d.current_snapshot_id AND s.dataset_id=d.id
        WHERE d.current_snapshot_id IS NOT NULL AND s.id IS NULL LIMIT 1""").fetchone()
    if missing:
        raise HTTPException(422, '同步数据缺少当前快照，已取消导入')
    for (schema,) in db.execute("""SELECT s.schema_json FROM main.datasets d
            JOIN main.dataset_snapshots s ON s.id=d.current_snapshot_id
            WHERE instr(s.schema_json, '"derived"') > 0"""):
        fields = json.loads(schema)
        spec = fields[-1].get('derived') if fields else None
        if spec is None:
            continue
        for side in ('a', 'b'):
            source = spec.get(side) if isinstance(spec, dict) else None
            key = source.get('id') if isinstance(source, dict) else None
            if not isinstance(key, str) or not db.execute(
                    'SELECT 1 FROM main.datasets WHERE id=? AND current_snapshot_id IS NOT NULL', (key,)).fetchone():
                raise HTTPException(422, '衍生指标缺少来源数据集，已取消导入')
    if not db.execute("SELECT 1 FROM main.sqlite_master WHERE type='table' AND name='experiments'").fetchone():
        return
    if db.execute("""SELECT 1 FROM main.experiments e LEFT JOIN main.experiment_results r
            ON r.id=e.latest_result_id AND r.experiment_id=e.id
            WHERE e.latest_result_id IS NOT NULL AND r.id IS NULL LIMIT 1""").fetchone():
        raise HTTPException(422, '实验缺少最新结果，已取消导入')


def replace_backup(zip_path: str, *, merged_db: str | None = None) -> dict:
    from ..dynamic import cipher
    from ..storage import dataset_dir, write_dataset, write_report
    db_copy = merged_db
    if db_copy is None:
        handle, db_copy = tempfile.mkstemp(suffix='.db'); os.close(handle)
    copied: list[Path] = []
    archive = None
    try:
        try:
            archive = zipfile.ZipFile(zip_path)
            manifest = json.loads(archive.read('manifest.json'))
            if manifest.get('format') != FORMAT:
                raise ValueError
            if merged_db is None:
                with archive.open('database/mybi.db') as source, open(db_copy, 'wb') as target:
                    shutil.copyfileobj(source, target)
        except (zipfile.BadZipFile, KeyError, ValueError):
            raise HTTPException(422, '不是有效的 MyBI 全部导出文件') from None
        names = set(archive.namelist())
        db = sqlite3.connect(database_path())
        try:
            db.execute('attach database ? as backup', (db_copy,))
            backup_tables = {row[0] for row in db.execute("select name from backup.sqlite_master where type='table'")}
            local_tables = {row[0] for row in db.execute("select name from main.sqlite_master where type='table'")}
            tables = [table for table in REPLACE_TABLES if table in backup_tables and table in local_tables]
            # The other machine's own account is this machine's account (and a same-named user is too).
            remap: dict[str, str] = {}
            me = db.execute('select id, username from main.directory_users where is_current').fetchone()
            if me and 'directory_users' in backup_tables:
                for (other,) in db.execute('select id from backup.directory_users where is_current or username = ?', (me[1],)):
                    if other != me[0]:
                        remap[other] = me[0]
            def rewrite(value):
                if isinstance(value, str):
                    for old, new in remap.items():
                        value = value.replace(old, new)
                return value
            old_files = {(kind, resource_id): fingerprint for kind, resource_id, fingerprint in db.execute("select kind, resource_id, fingerprint from main.resource_identities where kind in ('dataset', 'report')")}
            old_datasets = {row[0] for row in db.execute('select id from main.datasets')}
            old_reports = {row[0] for row in db.execute('select id from main.dashboards')}
            plan: list[tuple[str, list[str], list[tuple]]] = []
            counts: dict[str, int] = {}
            for table in tables:
                shared = [name for name in columns(db, 'main', table) if name in columns(db, 'backup', table)]
                if table == 'experiment_results':
                    plan.append((table, shared, []))
                    continue
                key = PRIMARY_KEYS.get(table, 'local_id' if table == 'resource_identities' else 'id')
                local = {row[0]: dict(zip(shared, row[1:])) for row in db.execute(f'select {key}, {", ".join(shared)} from main.{table}')}
                rows, kept, pairs = [], set(), set()
                for row in db.execute(f'select {", ".join(shared)} from backup.{table}'):
                    item = dict(zip(shared, row))
                    if table == 'directory_users' and me and (item[key] in remap or item[key] == me[0]):
                        continue  # stands for this machine's account, which stays
                    item = {name: rewrite(value) for name, value in item.items()}
                    if table == 'resource_identities':
                        if (item['kind'], item['resource_id']) in pairs:
                            continue  # two accounts merged into this machine's account
                        pairs.add((item['kind'], item['resource_id']))
                    mine = local.get(item[key])
                    if table == 'experiments':
                        item['document'] = local_experiment_channels(item['document'], mine and mine.get('document'))
                    if table in PASSWORD_TABLES and isinstance(item.get('config'), str):
                        config = json.loads(item['config'])
                        config.pop('password', None)
                        local_config = json.loads(mine['config']) if mine and isinstance(mine.get('config'), str) else {}
                        endpoint = ('connection_id', 'host', 'port', 'database', 'user', 'redshift', 'tls', 'trust_server_certificate')
                        same_endpoint = all(local_config.get(k) == config.get(k) for k in endpoint)
                        config.pop('sync_requires_connection', None)
                        if same_endpoint and local_config.get('sync_requires_connection'):
                            config['sync_requires_connection'] = True
                        if same_endpoint and local_config.get('password'):
                            config['password'] = local_config['password']
                        elif table == 'saved_connections' or config.get('host'):
                            config['password'] = cipher().encrypt(b'').decode()
                            config['sync_requires_connection'] = True
                        item['config'] = json.dumps(config, ensure_ascii=False)
                    for name in RUN_STATE.get(table, ()):
                        if name in item:
                            item[name] = mine.get(name) if mine else None
                    if table == 'dataset_snapshots':
                        target = settings.dataset_root / str(item['dataset_id']) / 'snapshots' / f"{item['id']}.parquet"
                        source = next((name for name in (f"datasets/{item['dataset_id']}/snapshots/{item['id']}.parquet", f"snapshots/{PureWindowsPath(str(item['storage_uri'])).name}") if name in names), None)
                        if source is None and not target.is_file():
                            continue
                        if not target.is_file():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with archive.open(source) as data, open(target, 'wb') as output:
                                shutil.copyfileobj(data, output)
                            copied.append(target)
                        item['storage_uri'] = str(target.resolve())
                    kept.add(item[key])
                    rows.append(tuple(item[name] for name in shared))
                if table == 'directory_users' and me:
                    kept.add(me[0])
                # A run in progress here must not lose its row.
                if table in RUN_STATE and any(value.get('lease_token') and identity not in kept for identity, value in local.items()):
                    raise HTTPException(409, '本机有任务正在执行，完成后再同步')
                plan.append((table, shared, rows))
                if table != 'resource_identities':
                    counts[LABELS.get(table, table)] = len(rows)
            with db:
                for table, _, _ in reversed(plan):
                    db.execute(f'delete from main.{table}' + (' where not is_current' if table == 'directory_users' else ''))
                for table, shared, rows in plan:
                    if table == 'experiment_results':
                        counts[table] = copy_results(db, shared)
                        continue
                    db.executemany(f'insert into main.{table} ({", ".join(shared)}) values ({", ".join("?" for _ in shared)})', rows)
                validate_current_links(db)
                if 'deleted_resources' in backup_tables and 'deleted_resources' in local_tables:
                    db.execute('insert or ignore into main.deleted_resources (id, kind, deleted_at) select id, kind, deleted_at from backup.deleted_resources')
                removed = [(value, 'dataset') for value in old_datasets] + [(value, 'report') for value in old_reports]
                present = {row[0] for row in db.execute('select id from main.datasets union select id from main.dashboards')}
                db.executemany("insert or replace into main.deleted_resources (id, kind, deleted_at) values (?, ?, datetime('now'))", [item for item in removed if item[0] not in present])
            datasets = [row[0] for row in db.execute('select id from main.datasets')]
            reports = [row[0] for row in db.execute('select id from main.dashboards')]
            fingerprints = {(kind, resource_id): fingerprint for kind, resource_id, fingerprint in db.execute("select kind, resource_id, fingerprint from main.resource_identities where kind in ('dataset', 'report')")}
        finally:
            db.close()
    except BaseException:
        for path in copied:
            path.unlink(missing_ok=True)
        raise
    finally:
        if archive:
            archive.close()
        if merged_db is None:
            Path(db_copy).unlink(missing_ok=True)
    # Files follow the database: removed resources lose their files, renamed manifests lose the old name.
    for dataset_id in old_datasets - set(datasets):
        shutil.rmtree(dataset_dir(dataset_id), ignore_errors=True)
    for (kind, resource_id), fingerprint in old_files.items():
        if fingerprints.get((kind, resource_id)) != fingerprint:
            folder = dataset_dir(resource_id) if kind == 'dataset' else settings.report_root
            if kind == 'dataset' and resource_id not in datasets:
                continue
            (folder / f'{fingerprint}.json').unlink(missing_ok=True)
    for report_id in old_reports - set(reports):
        (settings.report_root / f'{report_id}.json').unlink(missing_ok=True)
    for dataset_id in datasets:
        write_dataset(dataset_id, touch=False)
    for report_id in reports:
        write_report(report_id)
    return {'counts': counts}


def merge_backup(zip_path: str, replace_settings: bool = True, newer_versions: bool = False, skip_deleted: bool = False) -> dict:
    """Merges a full backup into this machine. Import replaces settings; cloud sync keeps local settings, takes
    newer versions of existing datasets / reports and skips resources deleted here (skip_deleted). A manual import
    restores deleted resources and forgets their deletion."""
    from ..dynamic import cipher
    from ..storage import write_dataset, write_report
    handle, db_copy = tempfile.mkstemp(suffix='.db'); os.close(handle)
    copied: list[Path] = []
    updates: list[tuple[str, list[str], list[tuple]]] = []
    archive = None
    try:
        try:
            archive = zipfile.ZipFile(zip_path)
            manifest = json.loads(archive.read('manifest.json'))
            if manifest.get('format') != FORMAT:
                raise ValueError
            with archive.open('database/mybi.db') as source, open(db_copy, 'wb') as target:
                shutil.copyfileobj(source, target)
        except (zipfile.BadZipFile, KeyError, ValueError):
            raise HTTPException(422, '不是有效的 MyBI 全部导出文件') from None
        names = set(archive.namelist())
        db = sqlite3.connect(database_path())
        try:
            db.execute('attach database ? as backup', (db_copy,))
            backup_tables = {row[0] for row in db.execute("select name from backup.sqlite_master where type='table'")}
            # Old id → id on this machine, for rows matched by a unique name; applied to every later row's JSON text.
            remap: dict[str, str] = {}
            def rewrite(value):
                if isinstance(value, str):
                    for old, new in remap.items():
                        value = value.replace(old, new)
                return value
            counts: dict[str, int] = {}
            plan: list[tuple[str, list[str], list[tuple]]] = []
            local_tables = {row[0] for row in db.execute("select name from main.sqlite_master where type='table'")}
            deleted = {row[0] for row in db.execute('select id from main.deleted_resources')} if 'deleted_resources' in local_tables else set()
            restored: list[str] = []
            for table in MERGE_TABLES:
                if table not in backup_tables:
                    continue
                shared = [name for name in columns(db, 'main', table) if name in columns(db, 'backup', table)]
                if table == 'experiment_results':
                    plan.append((table, shared, []))
                    continue
                key = PRIMARY_KEYS.get(table, 'id')
                existing = {row[0] for row in db.execute(f'select {key} from main.{table}')}
                versions = dict(db.execute(f'select {key}, version from main.{table}').fetchall()) if newer_versions and table in VERSIONED_TABLES else {}
                newer = []
                unique = UNIQUE_NAMES.get(table)
                taken = {row[0]: row[1] for row in db.execute(f'select {unique}, {key} from main.{table}')} if unique else {}
                rows = []
                for row in db.execute(f'select {", ".join(shared)} from backup.{table}'):
                    item = dict(zip(shared, row))
                    owner = item.get(DELETED_KEYS.get(table, ''))
                    if table == 'chart_comments' and owner == 'experiments':
                        owner = item.get('chart_id')
                    if owner in deleted:
                        if skip_deleted:
                            continue
                        restored.append(owner)
                    if item[key] in existing:
                        if item[key] in versions and (item.get('version') or 0) > (versions[item[key]] or 0):
                            if table == 'experiments':
                                local_doc, lease, until = db.execute('SELECT document, lease_token, lease_until FROM main.experiments WHERE id=?', (item[key],)).fetchone()
                                item['document'] = local_experiment_channels(item['document'], local_doc)
                                item['lease_token'], item['lease_until'] = lease, until
                            newer.append(tuple(item[name] for name in shared if name != key) + (item[key],))
                        continue
                    if table == 'directory_users' and item.get('is_current'):
                        continue  # the local account belongs to this machine; its profile is replaced below
                    if unique and item[unique] in taken:
                        remap[item[key]] = taken[item[unique]]
                        continue
                    item = {name: rewrite(value) for name, value in item.items()}
                    if table == 'experiments':
                        item['document'] = local_experiment_channels(item['document'])
                    if table in PASSWORD_TABLES and isinstance(item.get('config'), str):
                        config = json.loads(item['config'])
                        config.pop('password', None)
                        if table == 'saved_connections' or config.get('host'):
                            config['password'] = cipher().encrypt(b'').decode()  # passwords are never exported
                            config['sync_requires_connection'] = True
                        item['config'] = json.dumps(config, ensure_ascii=False)
                    if 'lease_until' in item:
                        item['lease_until'], item['lease_token'] = None, None
                    if table == 'dataset_snapshots':
                        # Data file: from the dataset folder in the zip, else from the legacy snapshot folder.
                        target = settings.dataset_root / str(item['dataset_id']) / 'snapshots' / f"{item['id']}.parquet"
                        source = next((name for name in (f"datasets/{item['dataset_id']}/snapshots/{item['id']}.parquet", f"snapshots/{PureWindowsPath(str(item['storage_uri'])).name}") if name in names), None)
                        if source is None:
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if not target.exists():
                            with archive.open(source) as data, open(target, 'wb') as output:
                                shutil.copyfileobj(data, output)
                            copied.append(target)
                        item['storage_uri'] = str(target.resolve())
                    rows.append(tuple(item[name] for name in shared))
                    if unique:
                        taken[item[unique]] = item[key]
                plan.append((table, shared, rows))
                if newer:
                    updates.append((table, [name for name in shared if name != key], newer))
                counts[LABELS.get(table, table)] = len(rows)
            with db:
                for table, shared, rows in plan:
                    if table == 'experiment_results':
                        counts[table] = copy_results(db, shared, merge=True, skip_deleted=skip_deleted)
                        continue
                    db.executemany(f'insert into main.{table} ({", ".join(shared)}) values ({", ".join("?" for _ in shared)})', rows)
                for table, names_, rows in updates:
                    db.executemany(f'update main.{table} set {", ".join(name + " = ?" for name in names_)} where {PRIMARY_KEYS.get(table, "id")} = ?', rows)
                    counts[LABELS.get(table, table) + '_updated'] = len(rows)
                validate_current_links(db)
                if restored:
                    db.executemany('delete from main.deleted_resources where id = ?', [(value,) for value in set(restored)])
                # Settings are replaced: the profile row.
                if replace_settings and 'user_profile' in backup_tables:
                    shared = [name for name in columns(db, 'main', 'user_profile') if name in columns(db, 'backup', 'user_profile')]
                    profile = db.execute(f'select {", ".join(shared)} from backup.user_profile where id = 1').fetchone()
                    if profile:
                        db.execute('delete from main.user_profile where id = 1')
                        db.execute(f'insert into main.user_profile ({", ".join(shared)}) values ({", ".join("?" for _ in shared)})', profile)
                        values = dict(zip(shared, profile))
                        clash = db.execute('select 1 from main.directory_users where username = ? and not is_current', (values.get('display_name'),)).fetchone()
                        if not clash:
                            db.execute('update main.directory_users set username = ?, email = ? where is_current', (values.get('display_name'), values.get('email', '')))
            new_datasets = [row[shared.index('id')] for table, shared, rows in plan if table == 'datasets' for row in rows] + [row[-1] for table, _, rows in updates if table == 'datasets' for row in rows]
            new_reports = [row[shared.index('id')] for table, shared, rows in plan if table == 'dashboards' for row in rows] + [row[-1] for table, _, rows in updates if table == 'dashboards' for row in rows]
        finally:
            db.close()
        # Settings files are replaced too.
        for name in DATA_FILES if replace_settings else ():
            if f'data/{name}' in names and name != 'shared-connections.json':
                target = PROJECT_ROOT / 'data' / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(archive.read(f'data/{name}'))
    except BaseException:
        for path in copied:
            path.unlink(missing_ok=True)
        raise
    finally:
        if archive:
            archive.close()
        Path(db_copy).unlink(missing_ok=True)
    for dataset_id in new_datasets:
        write_dataset(dataset_id, touch=False)
    for report_id in new_reports:
        write_report(report_id)
    return {'counts': counts, 'local_settings': manifest.get('local_settings') or {}}
