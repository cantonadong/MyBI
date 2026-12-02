"""Settings → cloud sync: machines share one WebDAV folder. Each sync merges the newest backup of every other machine
(new items are added, an item on both sides takes the higher version; local settings stay), then uploads this
machine's full backup (no passwords) and keeps its latest backups. Runs every 30 minutes when enabled, or on demand.
Deletions are not synced."""
import base64
import hashlib
import json
import logging
import re
import socket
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
from .backup import build_backup, merge_backup

router = APIRouter(prefix='/api/settings/cloud-sync')
logger = logging.getLogger('mybi.cloud-sync')
CONFIG = PROJECT_ROOT / 'data' / 'cloud-sync.json'  # credentials stay on this machine (data/ is never committed)
FOLDER = 'MyBI'
INTERVAL = timedelta(minutes=30)
KEEP = 48
NAME = re.compile(r'MyBI-(.+)-(\d{8}T\d{6}Z)\.zip')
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


def dav(config: dict, method: str, name: str = '', data: bytes | None = None, headers: dict | None = None) -> bytes:
    from ..dynamic import cipher
    password = cipher().decrypt(config['password'].encode()).decode()
    token = base64.b64encode(f"{config['username']}:{password}".encode()).decode()
    url = config['url'].rstrip('/') + '/' + FOLDER + '/' + urllib.parse.quote(name)
    request = urllib.request.Request(url, data=data, method=method, headers={'Authorization': 'Basic ' + token, **(headers or {})})
    with urllib.request.urlopen(request, timeout=300) as response:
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
        return hashlib.sha256(json.dumps(sorted((item.filename, item.CRC, item.file_size) for item in archive.infolist() if item.filename != 'manifest.json')).encode()).hexdigest()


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
        latest: dict[str, str] = {}
        for name in files:
            owner = NAME.fullmatch(name)[1]
            latest[owner] = max(latest.get(owner, ''), name)
        imported = config.setdefault('imported', {})
        counts: dict[str, int] = {}
        for owner, name in sorted(latest.items()):
            if owner == machine or name <= imported.get(owner, ''):
                continue
            handle, path = tempfile.mkstemp(suffix='.zip')
            try:
                with open(handle, 'wb') as stream:
                    stream.write(dav(config, 'GET', name))
                for key, value in merge_backup(path, replace_settings=False, newer_versions=True)['counts'].items():
                    if value:
                        counts[key] = counts.get(key, 0) + value
            finally:
                Path(path).unlink(missing_ok=True)
            imported[owner] = name
        path = build_backup({})
        try:
            digest = content_hash(path)
            uploaded = digest != config.get('uploaded_hash')
            if uploaded:
                name = f"MyBI-{machine}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.zip"
                dav(config, 'PUT', name, Path(path).read_bytes(), {'Content-Type': 'application/zip'})
                config['uploaded_hash'] = digest
                files.append(name)
        finally:
            Path(path).unlink(missing_ok=True)
        own = sorted(name for name in files if NAME.fullmatch(name)[1] == machine)
        for name in own[:-KEEP]:
            dav(config, 'DELETE', name)
        result = {'merged': counts, 'uploaded': uploaded, 'machines': len(latest.keys() - {machine})}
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
        config.pop('imported', None); config.pop('uploaded_hash', None)  # another account starts over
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
