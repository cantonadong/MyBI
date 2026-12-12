"""Exercise ZIP import and cloud merge against two disposable metadata databases."""
from dataclasses import replace
from pathlib import Path
from zipfile import ZipFile

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.api import backup, cloud_sync
from app.db import Base
from app.experiments.models import Experiment, ExperimentEntity, ExperimentPermission, ExperimentResult, ExperimentSource, MetricDefinition


def test_experiment_restore_and_local_channels(tmp_path, monkeypatch):
    monkeypatch.setattr(backup, 'PROJECT_ROOT', tmp_path)
    def machine(name):
        root = tmp_path / name
        root.mkdir()
        config = replace(backup.settings, database_url='sqlite:///' + (root / 'meta.db').as_posix(),
                         dataset_root=root / 'datasets', report_root=root / 'reports', snapshot_root=root / 'snapshots')
        engine = create_engine(config.database_url)
        Base.metadata.create_all(engine)
        return config, engine

    origin, source = machine('source')
    target, dest = machine('dest')
    archives = []
    def export(config):
        monkeypatch.setattr(backup, 'settings', config)
        path = Path(backup.build_backup({}))
        archives.append(path)
        return path

    try:
        notify = {'webhook': 'https://example.invalid/source-secret', 'email': True, 'events': ['health']}
        with Session(source) as session, session.begin():
            session.add_all([
                ExperimentEntity(id='player', name='Player'),
                ExperimentSource(id='events', name='Events', kind='fact', dataset_id='dataset', mapping={'entity': 'player'}),
                MetricDefinition(id='metric', name='Count', definition={'fact_source_id': 'events'}),
                Experiment(id='experiment', key='checkout', name='Checkout', document={'notify': notify}, latest_result_id='first'),
                ExperimentResult(id='first', experiment_id='experiment', inputs={'design': {'notify': notify}}, analysis={'total_units': 200}),
                ExperimentPermission(id='experiment', role_ids=['analysts']),
            ])
        initial = export(origin)
        with ZipFile(initial) as archive:
            assert b'source-secret' not in archive.read('database/mybi.db')
        monkeypatch.setattr(backup, 'settings', target)
        assert backup.merge_backup(initial, replace_settings=False)['counts']['experiment_results'] == 1
        assert backup.merge_backup(initial, replace_settings=False)['counts']['experiment_results'] == 0
        with Session(dest) as session, session.begin():
            assert session.get(ExperimentEntity, 'player').name == 'Player'
            assert session.get(ExperimentSource, 'events').mapping['entity'] == 'player'
            assert session.get(MetricDefinition, 'metric').definition['fact_source_id'] == 'events'
            assert session.get(ExperimentPermission, 'experiment').role_ids == ['analysts']
            item = session.get(Experiment, 'experiment')
            assert not item.document['notify']['webhook'] and not item.document['notify']['email']
            item.document = {'notify': {**notify, 'webhook': 'https://example.invalid/local-secret'}}
            session.add(ExperimentResult(id='local', experiment_id='experiment'))
        with Session(source) as session, session.begin():
            item = session.get(Experiment, 'experiment')
            item.version += 1
            item.latest_result_id = 'second'
            session.add(ExperimentResult(id='second', experiment_id='experiment', analysis={'total_units': 400}))
        remote, local = export(origin), export(target)
        cloud_sync.merge_remote(remote, local, base_db=None)
        with Session(dest) as session:
            item = session.get(Experiment, 'experiment')
            assert item.document['notify']['webhook'].endswith('/local-secret') and item.document['notify']['email']
            assert set(session.scalars(select(ExperimentResult.id))) == {'first', 'second', 'local'}
            assert session.get(ExperimentResult, item.latest_result_id).analysis['total_units'] == 400
        # Both machines run the same design. A later upload may have an older result.
        from datetime import datetime
        for engine, key, day in [(source, 'older', 1), (dest, 'newer', 2)]:
            with Session(engine) as session, session.begin():
                session.get(Experiment, 'experiment').latest_result_id = key
                session.add(ExperimentResult(id=key, experiment_id='experiment', created_at=datetime(2026, 12, day)))
        remote, local = export(origin), export(target)
        cloud_sync.merge_remote(remote, local, base_db=None)
        with Session(dest) as session:
            assert session.get(Experiment, 'experiment').latest_result_id == 'newer'
            assert session.get(ExperimentResult, 'older') is not None
    finally:
        source.dispose()
        dest.dispose()
        for path in archives:
            path.unlink(missing_ok=True)
