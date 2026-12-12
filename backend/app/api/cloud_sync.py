"""Settings → cloud sync: machines share one WebDAV folder; changes made on either side reach the other (two-way).
Each sync: every other machine's newest upload not handled yet is merged here record by record against the content
both sides last shared (this machine's upload that the other had merged, named in its cloud-sync.json): a record
added, changed or deleted on only one side takes that side's state; changed on both, the higher version wins, else
this machine's edit. Passwords, the
local account, profile, settings and run state stay, and a local copy is kept first in data/cloud-sync-backups.
Then, if content here differs from the cloud, this machine uploads its full backup (no passwords) and keeps its
latest backups. Runs every 30 minutes when enabled, or on demand."""
import base64
import hashlib
from typing import BinaryIO
import json
import logging
import os
import re
import shutil
import socket
import sqlite3
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..settings import PROJECT_ROOT, settings
from .backup import DELETED_KEYS, LABELS, PRIMARY_KEYS, REPLACE_TABLES, UNIQUE_NAMES, build_backup, replace_backup

router = APIRouter(prefix='/api/settings/cloud-sync')
logger = logging.getLogger('mybi.cloud-sync')
CONFIG = PROJECT_ROOT / 'data' / 'cloud-sync.json'  # credentials stay on this machine (data/ is never committed)
FOLDER = 'MyBI'
INTERVAL = timedelta(minutes=30)
KEEP = 48
NAME = re.compile(r'MyBI-(.+)-(\d{8}T\d{6}Z)\.zip')
SYNC_STATE = 'cloud-sync.json'  # in each upload: the uploads of other machines merged into it
running = threading.Lock()


class SyncSettings(BaseModel):
    url: str
    username: str
    password: str | None = None  # None keeps the saved password
    enabled: bool = False


def read_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def write_config(config: dict):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    temporary = CONFIG.with_name(CONFIG.name + '.tmp')
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(CONFIG)


def payload(config: dict) -> dict:
    return {'available': True, 'url': config.get('url', ''), 'username': config.get('username', ''), 'has_password': bool(config.get('password')),
            'enabled': bool(config.get('enabled')), 'running': running.locked(), 'last_sync_at': config.get('last_sync_at'),
            'last_error': config.get('last_error'), 'last_result': config.get('last_result')}


def dav(config: dict, method: str, name: str = '', data: BinaryIO | None = None, headers: dict | None = None, *, output: BinaryIO | None = None) -> bytes:
    from ..dynamic import cipher
    password = cipher().decrypt(config['password'].encode()).decode()
    token = base64.b64encode(f"{config['username']}:{password}".encode()).decode()
    url = config['url'].rstrip('/') + '/' + FOLDER + '/' + urllib.parse.quote(name)
    request = urllib.request.Request(url, data=data, method=method, headers={'Authorization': 'Basic ' + token, **(headers or {})})
    with urllib.request.urlopen(request, timeout=300) as response:
        if output is not None:
            shutil.copyfileobj(response, output, length=1024 * 1024)
            return b''
        return response.read()


def remote_files(config: dict) -> list[str]:
    try:
        body = dav(config, 'PROPFIND', headers={'Depth': '1'})
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        dav(config, 'MKCOL')
        return []
    hrefs = [element.text or '' for element in ElementTree.fromstring(body).iter('{DAV:}href')]
    return [name for name in (urllib.parse.unquote(href.rstrip('/').rsplit('/', 1)[-1]) for href in hrefs) if NAME.fullmatch(name)]


def content_hash(zip_path: str) -> str:
    # Same content → same hash (the manifest only adds the export time).
    with zipfile.ZipFile(zip_path) as archive:
        return hashlib.sha256(json.dumps(sorted((item.filename, item.CRC, item.file_size) for item in archive.infolist() if item.filename not in ('manifest.json', SYNC_STATE))).encode()).hexdigest()


def stamp(name: str) -> str:
    return NAME.fullmatch(name)[2]


SAFETY = PROJECT_ROOT / 'data' / 'cloud-sync-backups'
SAFETY_KEEP = 5


def keep_local_copy(path):
    """Before another machine's content replaces this one, keep a full backup here (Settings → import restores it)."""
    SAFETY.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, SAFETY / f"MyBI-before-sync-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.zip")
    for old in sorted(SAFETY.glob('MyBI-before-sync-*.zip'))[:-SAFETY_KEEP]:
        old.unlink(missing_ok=True)


BASE = PROJECT_ROOT / 'data' / 'cloud-sync-base.db'  # what this machine and the cloud last agreed on (no passwords)
# Columns a run or the machine changes by itself: not edits, so they never decide which side wins.
VOLATILE = {
    'scheduled_queries': {'next_run_at', 'last_run_at', 'duration_seconds', 'row_count', 'last_error', 'lease_until', 'lease_token', 'run_pid', 'run_started_at'},
    'dynamic_sources': {'next_run_at', 'last_run_at', 'duration_seconds', 'last_error', 'lease_until', 'lease_token'},
    'experiments': {'next_run_at', 'last_run_at', 'duration_seconds', 'last_error', 'lease_until', 'lease_token'},
    'dataset_snapshots': {'storage_uri'},
    'resource_identities': {'local_id', 'file_state', 'updated_at'},
}


def save_base(zip_path: str):
    BASE.parent.mkdir(parents=True, exist_ok=True)
    temporary = BASE.with_name(BASE.name + '.tmp')
    with zipfile.ZipFile(zip_path) as archive, archive.open('database/mybi.db') as source, open(temporary, 'wb') as target:
        shutil.copyfileobj(source, target)
    temporary.replace(BASE)


def table_rows(db, table: str) -> dict:
    if not db.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone():
        return {}
    db.row_factory = sqlite3.Row
    try:
        # Immutable result payloads stay on disk. The merge only compares identity and ownership.
        fields = 'id, experiment_id, created_at' if table == 'experiment_results' else '*'
        rows = [dict(row) for row in db.execute(f'select {fields} from {table}')]
    finally:
        db.row_factory = None
    if table == 'resource_identities':
        return {(row['kind'], row['resource_id']): row for row in rows}
    return {row[PRIMARY_KEYS.get(table, 'id')]: row for row in rows}


def normal(table: str, row: dict | None, columns: set[str] | None = None):
    """A record's content for comparing sides: JSON in canonical form, without passwords and volatile columns.
    With columns, only those count (an upload from an older MyBI lacks newer columns: not an edit)."""
    if row is None:
        return None
    skip = VOLATILE.get(table, set())
    values = {}
    for name, value in row.items():
        if name in skip or (columns is not None and name not in columns):
            continue
        if isinstance(value, str) and value[:1] in '{[':
            try:
                parsed = json.loads(value)
                if isinstance(parsed, dict):
                    parsed.pop('password', None)
                    if name == 'config':
                        parsed.pop('sync_requires_connection', None)
                value = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            except ValueError:
                pass
        values[name] = value
    return json.dumps(values, ensure_ascii=False, sort_keys=True, default=str)


class OutdatedUpload(Exception):
    """The newest upload comes from an older MyBI: it is not merged."""


def outdated(remote, local) -> bool:
    tables = lambda db: {row[0] for row in db.execute("select name from sqlite_master where type='table'")}
    columns = lambda db, table: {row[1] for row in db.execute(f'pragma table_info({table})')}
    have = tables(remote)
    if 'deleted_resources' in tables(local) and 'deleted_resources' not in have:
        return True
    return any(table in have and columns(local, table) - columns(remote, table) for table in REPLACE_TABLES if table in tables(local))


def merge_remote(remote_zip: str, local_zip: str, base_db: Path | None = BASE) -> tuple[dict, bool]:
    """Merges another machine's upload into this machine record by record, three-way against base_db: the content
    both last shared (None: no common content yet). Returns (records taken from the cloud per kind, whether this
    machine holds changes the cloud lacks)."""
    handle, remote_db = tempfile.mkstemp(suffix='.db'); os.close(handle)
    handle, local_db = tempfile.mkstemp(suffix='.db'); os.close(handle)
    try:
        with zipfile.ZipFile(remote_zip) as archive, archive.open('database/mybi.db') as source, open(remote_db, 'wb') as target:
            shutil.copyfileobj(source, target)
        with zipfile.ZipFile(local_zip) as archive, archive.open('database/mybi.db') as source, open(local_db, 'wb') as target:
            shutil.copyfileobj(source, target)
        remote, local = sqlite3.connect(remote_db), sqlite3.connect(local_db)
        base = None
        try:
            # An older MyBI (missing tables / columns this one has) never takes in this machine's changes, so each of
            # its uploads looks like a fresh edit of every record it holds and would overwrite newer work here.
            if outdated(remote, local):
                raise OutdatedUpload
            # The reverse: an upload from a newer MyBI would lose the columns this one lacks (e.g. a report's upstream
            # tasks' report_id / targets) and spread that loss back. Stop until this machine is updated.
            if outdated(local, remote):
                raise HTTPException(409, '云端数据来自更新版本的 MyBI，请先更新本机 MyBI 再同步')
            base = sqlite3.connect(f'file:{base_db.as_posix()}?mode=ro', uri=True) if base_db and base_db.is_file() else None
            R = {table: table_rows(remote, table) for table in REPLACE_TABLES}
            L = {table: table_rows(local, table) for table in REPLACE_TABLES}
            B = {table: table_rows(base, table) for table in REPLACE_TABLES} if base else None
            # The other machine's ids for the same connection / department / user / role are this machine's ids.
            remap: dict[str, str] = {}
            me = next((key for key, row in L['directory_users'].items() if row.get('is_current')), None)
            for key, row in R['directory_users'].items():
                if me and row.get('is_current') and key != me:
                    remap[key] = me
            for table, unique in UNIQUE_NAMES.items():
                names = {row[unique]: key for key, row in L[table].items()}
                for key, row in R[table].items():
                    if names.get(row[unique], key) != key and key not in remap:
                        remap[key] = names[row[unique]]
            def rewrite(value):
                if isinstance(value, str):
                    for old, new in remap.items():
                        value = value.replace(old, new)
                return value
            if remap:
                R = {table: {rewrite(key) if isinstance(key, str) else tuple(rewrite(part) for part in key): {name: rewrite(value) for name, value in row.items()}
                             for key, row in rows.items()} for table, rows in R.items()}
            tombstones = lambda db: {row[0] for row in db.execute("select id from deleted_resources")} if db.execute("select 1 from sqlite_master where name='deleted_resources'").fetchone() else set()
            local_deleted, remote_deleted = tombstones(local), {rewrite(value) for value in tombstones(remote)}
            pulled: dict[str, int] = {}
            pushed = False
            merged: dict[str, list[dict]] = {}
            for table in REPLACE_TABLES:
                chosen = []
                # Compare only the columns both sides have: an older MyBI's upload lacks newer columns (for example a
                # report's upstream tasks' report_id / targets), which must keep this machine's values, not be cleared.
                shared = {row[1] for row in local.execute(f'pragma table_info({table})')} & {row[1] for row in remote.execute(f'pragma table_info({table})')}
                for key in set(L[table]) | set(R[table]):
                    l, r = L[table].get(key), R[table].get(key)
                    nl, nr = normal(table, l, shared), normal(table, r, shared)
                    owner = (l or r).get(DELETED_KEYS.get(table, ''))
                    if table == 'chart_comments' and (l or r).get('dashboard_id') == 'experiments':
                        owner = (l or r).get('chart_id')
                    if nl == nr:
                        side = 'local'
                    elif table.startswith('experiment') and r is None and owner not in remote_deleted:
                        # Absent optional tables and missing snapshots are not deletion records.
                        side, pushed = 'local', True
                    elif table.startswith('experiment') and l is None and owner not in local_deleted:
                        side = 'remote'
                        label = LABELS.get(table, table)
                        pulled[label] = pulled.get(label, 0) + 1
                    elif table in {'experiment_results', 'experiment_events'} and l and r:
                        side = 'local'
                    elif table == 'experiments' and l and r and l.get('latest_result_id') != r.get('latest_result_id') and normal(
                            table, l, shared - {'latest_result_id'}) == normal(table, r, shared - {'latest_result_id'}):
                        # Completing a run does not increment the experiment's design version.
                        def result_order(records, item):
                            result_id = item.get('latest_result_id')
                            result = records['experiment_results'].get(result_id)
                            if not result or result['experiment_id'] != key:
                                return '', ''
                            return result['created_at'] or '', result_id
                        if result_order(R, r) > result_order(L, l):
                            side = 'remote'
                            pulled[table] = pulled.get(table, 0) + 1
                        else:
                            side, pushed = 'local', True
                    elif l is None and owner in local_deleted:
                        # Deleted here: it never comes back from an upload that does not know the deletion yet.
                        side, pushed = 'local', True
                    else:
                        if B is not None:
                            nb = normal(table, B[table].get(key), shared)
                            local_changed, remote_changed = nl != nb, nr != nb
                        elif l is None:  # no base yet (first two-way sync): deletions are known from tombstones only
                            local_changed, remote_changed = owner in local_deleted, owner not in local_deleted
                        elif r is None:
                            local_changed, remote_changed = owner not in remote_deleted, owner in remote_deleted
                        else:
                            local_changed = remote_changed = True
                        if remote_changed and not local_changed:
                            side = 'remote'
                        elif local_changed and not remote_changed:
                            side = 'local'
                        elif l and r and 'version' in l and (r.get('version') or 0) != (l.get('version') or 0):
                            side = 'remote' if (r.get('version') or 0) > (l.get('version') or 0) else 'local'
                        else:
                            side = 'local' if B is not None else 'remote'  # without a base, the newer upload wins
                        if side == 'remote':
                            label = LABELS.get(table, table)
                            pulled[label] = pulled.get(label, 0) + 1
                        else:
                            pushed = True
                    # The cloud's record keeps this machine's values of the columns the cloud does not have.
                    row = l if side == 'local' else ({**l, **r} if l and r else r)
                    if row is not None and not (table == 'directory_users' and side == 'remote' and key == me):
                        chosen.append(row)
                merged[table] = chosen
            pulled.pop('resource_identities', None)
            if not pulled:
                return {}, pushed
            # The merged content goes into a copy of this machine's database (this machine's schema, so no column is
            # lost to an older upload's schema); the cloud's data files stay in the zip for new records.
            local.execute('ATTACH DATABASE ? AS incoming', (remote_db,))
            with local:
                for table in reversed(REPLACE_TABLES):
                    if table == 'experiment_results':
                        continue
                    if local.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone():
                        local.execute(f'delete from {table}')
                for table in REPLACE_TABLES:
                    names = [row[1] for row in local.execute(f'pragma table_info({table})')]
                    if not names:
                        continue
                    if table == 'experiment_results':
                        local.execute('CREATE TEMP TABLE selected_results (id TEXT PRIMARY KEY)')
                        local.executemany('INSERT INTO selected_results VALUES (?)', ((row['id'],) for row in merged[table]))
                        local.execute('DELETE FROM main.experiment_results WHERE id NOT IN (SELECT id FROM selected_results)')
                        if R[table]:
                            local.execute(f'INSERT INTO main.experiment_results ({", ".join(names)}) '
                                          f'SELECT {", ".join(names)} FROM incoming.experiment_results '
                                          'WHERE id IN (SELECT id FROM selected_results) AND id NOT IN (SELECT id FROM main.experiment_results)')
                        continue
                    used: set = set()
                    for row in merged[table]:
                        row = dict(row)
                        if table == 'resource_identities':
                            if row.get('number') is None:
                                row['number'] = row.get('local_id')
                            if row.get('local_id') in used:
                                row['local_id'] = None  # numbered anew; its user-facing number stays
                            used.add(row.get('local_id'))
                        local.execute(f'insert into {table} ({", ".join(names)}) values ({", ".join("?" for _ in names)})', [row.get(name) for name in names])
                # Deletions known on either side stay known (replace_backup adds these to this machine's).
                if remote.execute("select 1 from sqlite_master where name='deleted_resources'").fetchone() and local.execute("select 1 from sqlite_master where name='deleted_resources'").fetchone():
                    local.executemany('insert or ignore into deleted_resources (id, kind, deleted_at) values (?, ?, ?)',
                                      [(rewrite(value), kind, at) for value, kind, at in remote.execute('select id, kind, deleted_at from deleted_resources').fetchall()])
        finally:
            remote.close(); local.close()
            if base:
                base.close()
        # The merged database already exists on disk. Only new snapshot files come from the remote ZIP.
        replace_backup(remote_zip, merged_db=local_db)
        return pulled, pushed
    finally:
        for path in (remote_db, local_db):
            Path(path).unlink(missing_ok=True)


def common_base(config: dict, machine: str, remote_zip: str, files: list[str], target: Path) -> tuple[Path | None, str | None]:
    """The content this machine and the uploader last shared: this machine's own upload that the uploader had merged
    (named in the upload's SYNC_STATE). Comparing against this machine's latest content instead made every change
    the uploader had not received yet look like the uploader reverting it, so stale values overwrote newer ones.
    Returns (base database or None when the two share nothing yet, the acknowledged stamp)."""
    with zipfile.ZipFile(remote_zip) as archive:
        if SYNC_STATE not in archive.namelist():
            return BASE, None  # uploaded by a MyBI before this: what this machine last synced, as before
        ack = (json.loads(archive.read(SYNC_STATE)).get('merged') or {}).get(machine)
    if not ack:
        return None, None
    name = f'MyBI-{machine}-{ack}.zip'
    if name not in files:
        return BASE, ack  # shortcut: falls back to the last synced content if that upload was removed by hand
    with tempfile.TemporaryFile() as download:
        dav(config, 'GET', name, output=download)
        with zipfile.ZipFile(download) as archive, archive.open('database/mybi.db') as source, open(target, 'wb') as output:
            shutil.copyfileobj(source, output)
    return target, ack


def sync() -> dict:
    if not running.acquire(blocking=False):
        raise HTTPException(409, '正在同步，请稍后再试')
    config = read_config()
    try:
        if not (config.get('url') and config.get('username') and config.get('password')):
            raise HTTPException(422, '请先填写同步地址、账号和密码')
        machine = config.setdefault('machine', re.sub(r'[^A-Za-z0-9_]', '_', socket.gethostname())[:24] + '_' + uuid4().hex[:6])
        config['last_attempt_at'] = datetime.now(timezone.utc).isoformat()
        files = remote_files(config)
        if 'synced_stamp' not in config and (config.get('imported') or config.get('uploaded_hash')):
            # Upgrade from merge sync: the last merged or uploaded backup is where this machine stands.
            merged = [stamp(name) for name in (config.get('imported') or {}).values() if NAME.fullmatch(name)]
            config['synced_stamp'] = max(merged + [stamp(name) for name in files if NAME.fullmatch(name)[1] == machine], default='')
            config['synced_hash'] = config.get('uploaded_hash')
        config.pop('imported', None); config.pop('uploaded_hash', None)
        latest: dict[str, str] = {}  # each other machine's newest upload
        for name in files:
            owner = NAME.fullmatch(name)[1]
            if owner != machine and (owner not in latest or stamp(name) > stamp(latest[owner])):
                latest[owner] = name
        # Per machine: `seen` = its newest upload already handled, `merged` = its newest upload merged here (sent to the
        # others in SYNC_STATE), `acked` = this machine's upload that it had merged (kept in the cloud as common base).
        if 'seen' not in config:
            # Upgrade: uploads up to the last synced moment count as handled, as before.
            config['seen'] = {owner: config.get('synced_stamp', '') for owner in latest}
        seen, merged_from, acked = config['seen'], config.setdefault('merged', {}), config.setdefault('acked', {})
        pulled, merged, pushed, skipped = {}, False, False, None
        # Every other machine's newest upload not handled yet, oldest first; checking only the newest upload overall
        # missed one that landed just before this machine's own upload.
        for newest in sorted((name for owner, name in latest.items() if stamp(name) > seen.get(owner, '')), key=stamp):
            owner = NAME.fullmatch(newest)[1]
            handle, path = tempfile.mkstemp(suffix='.zip'); os.close(handle)
            handle, base_db = tempfile.mkstemp(suffix='.db'); os.close(handle)
            local = build_backup({})
            try:
                with open(path, 'wb') as download:
                    dav(config, 'GET', newest, output=download)
                base, ack = common_base(config, machine, path, files, Path(base_db))
                keep_local_copy(local)
                taken, sent = merge_remote(path, local, base)
                for label, count in taken.items():
                    pulled[label] = pulled.get(label, 0) + count
                pushed, merged = pushed or sent, True
                merged_from[owner] = stamp(newest)
                if ack:
                    acked[owner] = ack
            except OutdatedUpload:
                skipped = owner
                logger.warning('Skipped %s: uploaded by an older MyBI', newest)
            finally:
                for value in (path, base_db, local):
                    Path(value).unlink(missing_ok=True)
            seen[owner] = stamp(newest)
        path = build_backup({})
        try:
            digest = content_hash(path)
            # After a merge: upload when this machine holds changes the cloud lacks; otherwise when content here changed.
            uploaded = pushed if merged else digest != config.get('synced_hash')
            if uploaded:
                with zipfile.ZipFile(path, 'a') as archive:
                    archive.writestr(SYNC_STATE, json.dumps({'machine': machine, 'merged': merged_from}))
                moment = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
                name = f'MyBI-{machine}-{moment}.zip'
                with open(path, 'rb') as upload:
                    dav(config, 'PUT', name, upload, {'Content-Type': 'application/zip', 'Content-Length': str(os.fstat(upload.fileno()).st_size)})
                config['synced_stamp'] = moment
                files.append(name)
            config['synced_hash'] = digest
            save_base(path)
        finally:
            Path(path).unlink(missing_ok=True)
        # Old uploads go, except those another machine last merged: they are the common base for its next upload.
        own = sorted(name for name in files if NAME.fullmatch(name)[1] == machine)
        for name in own[:-KEEP]:
            if stamp(name) not in acked.values():
                dav(config, 'DELETE', name)
        machines = {NAME.fullmatch(name)[1] for name in files} - {machine}
        result = {'pulled': pulled or None, 'uploaded': uploaded, 'machines': len(machines), 'skipped': skipped}
        config.update(last_sync_at=datetime.now(timezone.utc).isoformat(), last_error=None, last_result=result)
        return result
    except Exception as error:
        detail = error.detail if isinstance(error, HTTPException) else f'同步失败：{error}'
        config['last_error'] = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        if isinstance(error, HTTPException):
            raise
        raise HTTPException(502, config['last_error']) from error
    finally:
        # Settings saved meanwhile (url / password / enabled) win over this run's copy.
        latest_settings = read_config()
        write_config({**config, **{key: latest_settings[key] for key in ('url', 'username', 'password', 'enabled') if key in latest_settings}})
        running.release()


def sync_if_due():
    """Called by the scheduler loop: starts a background sync every 30 minutes (counted from the last attempt)."""
    config = read_config()
    if not settings.cloud_sync or not config.get('enabled') or running.locked():
        return
    last = config.get('last_attempt_at')
    if last and datetime.now(timezone.utc) - datetime.fromisoformat(last) < INTERVAL:
        return
    def work():
        try:
            sync()
        except Exception:
            logger.warning('Cloud sync failed; see Settings → cloud sync.')
    threading.Thread(target=work, name='mybi-cloud-sync', daemon=True).start()


def require_available():
    if not settings.cloud_sync:
        raise HTTPException(404, '此版本不提供云同步')


@router.get('')
def get_settings():
    return payload(read_config()) if settings.cloud_sync else {'available': False}


@router.put('')
def save_settings(body: SyncSettings):
    from ..dynamic import cipher
    require_available()
    url = body.url.strip()
    if not re.fullmatch(r'https://\S+', url):
        raise HTTPException(422, '同步地址必须是 https:// 开头的 WebDAV 地址')
    if not body.username.strip():
        raise HTTPException(422, '请先填写同步地址、账号和密码')
    config = read_config()
    if body.url != config.get('url') or body.username != config.get('username'):
        for key in ('imported', 'uploaded_hash', 'synced_stamp', 'synced_hash', 'seen', 'merged', 'acked'):
            config.pop(key, None)  # another account starts over
        BASE.unlink(missing_ok=True)
    config.update(url=url, username=body.username.strip(), enabled=body.enabled)
    if body.password:
        config['password'] = cipher().encrypt(body.password.encode()).decode()
    if not config.get('password'):
        raise HTTPException(422, '请先填写同步地址、账号和密码')
    write_config(config)
    return payload(config)


@router.post('/run')
def run_now():
    require_available()
    sync()
    return payload(read_config())
