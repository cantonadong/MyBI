from dataclasses import replace
from pathlib import Path
from zipfile import ZipFile

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app import folder_sync, storage
from app.api import backup, cloud_sync, datasets
from app.db import Base
from app.models import Dataset


def test_derived_round_trip_and_incomplete_restore(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, 'PROJECT_ROOT', tmp_path)
    engines, archives = [], []

    def switch(name):
        root = tmp_path / name
        root.mkdir(exist_ok=True)
        config = replace(backup.settings, database_url='sqlite:///' + (root / 'meta.db').as_posix(),
                         dataset_root=root / 'datasets', report_root=root / 'reports', snapshot_root=root / 'snapshots')
        engine = create_engine(config.database_url)
        engines.append(engine)
        Base.metadata.create_all(engine)
        sessions = sessionmaker(engine, expire_on_commit=False)
        for module in (backup, datasets, storage, folder_sync):
            monkeypatch.setattr(module, 'settings', config)
            if module != backup:
                monkeypatch.setattr(module, 'SessionLocal', sessions)
        return sessions

    def export():
        path = Path(backup.build_backup({}))
        archives.append(path)
        return path

    try:
        switch('source')
        a, b = [datasets.import_paste(datasets.PasteImport(name=name, text=f'market\t{name}\nAU\t{n}'))
                for name, n in [('rev', 10), ('dau', 4)]]
        spec = datasets.DerivedMetric(name='metric', metric='ARPDAU', formula='[A] / [B]',
            a={'id': a['id'], 'field': 'rev', 'dimensions': ['market']},
            b={'id': b['id'], 'field': 'dau', 'dimensions': ['market']})
        item = datasets.derive_metric(spec)
        full = export()
        sessions = switch('dest')
        partial = tmp_path / 'partial.zip'
        with ZipFile(full) as src, ZipFile(partial, 'w') as dest:
            for name in src.namelist():
                if not name.endswith(a['snapshot_id'] + '.parquet'):
                    dest.writestr(name, src.read(name))
        with pytest.raises(HTTPException):
            backup.merge_backup(partial, replace_settings=False)
        with sessions() as session:
            assert not session.scalar(select(Dataset.id))
        backup.merge_backup(full, replace_settings=False)
        folder_sync.synchronize_folders()
        assert datasets.get_dataset(item['id'])['derived'] == item['derived']
        assert datasets.export_rows(item['id'])['rows'] == [['AU', 2.5]]
        spec.dataset_id, spec.version, spec.formula = item['id'], item['version'], '[A] + [B]'
        updated = datasets.derive_metric(spec)
        remote = export()
        switch('source')
        cloud_sync.merge_remote(remote, export(), base_db=None)
        assert datasets.get_dataset(item['id'])['derived'] == updated['derived']
        assert datasets.export_rows(item['id'])['rows'] == [['AU', 14]]
    finally:
        for engine in engines:
            engine.dispose()
        for path in archives:
            path.unlink(missing_ok=True)
