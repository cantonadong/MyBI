"""Health checks: SRM, multiple exposure, empty exposure rows and the decision guard."""
from datetime import datetime, timezone

from app.experiments import health, stats

DESIGN = {'variants': [{'key': 'a', 'weight': 50, 'is_control': True}, {'key': 'b', 'weight': 50}], 'stats': {'multiple_exposure': 'exclude'}}
NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)


def run(raw_health):
    return {check['code']: check for check in health.checks(DESIGN, raw_health, {'comparisons': []}, {}, NOW, True)}


def test_late_exposure_and_low_match_rate():
    checks = health.checks(DESIGN, {'units': {'a': 50, 'b': 50}, 'after_end': 1}, {'comparisons': []},
                           {'matched': {'events': 9, 'boundary': 10}}, NOW, False)
    assert [check['code'] for check in checks if check['severity'] == 'warn'] == ['after_end', 'unmatched']


def test_balanced_split_passes_srm():
    checks = run({'units': {'a': 10_020, 'b': 9_980}, 'all': 20_000, 'multi': 0})
    assert checks['srm']['severity'] == 'ok'


def test_imbalanced_split_is_critical():
    checks = run({'units': {'a': 10_600, 'b': 9_400}, 'all': 20_000, 'multi': 0})
    assert checks['srm']['severity'] == 'critical'
    assert checks['srm']['value'] < 0.001


def test_multiple_exposure_thresholds():
    assert run({'units': {'a': 500, 'b': 500}, 'all': 1000, 'multi': 5})['multiple_exposure']['severity'] == 'ok'
    assert run({'units': {'a': 500, 'b': 500}, 'all': 1000, 'multi': 30})['multiple_exposure']['severity'] == 'warn'
    assert run({'units': {'a': 500, 'b': 500}, 'all': 1000, 'multi': 80})['multiple_exposure']['severity'] == 'critical'


def test_null_rows_thresholds():
    base = {'units': {'a': 500, 'b': 500}, 'all': 1000, 'multi': 0, 'keyed': 1000}
    assert run({**base, 'null_rows': 5})['null_rows']['severity'] == 'info'
    assert run({**base, 'null_rows': 50})['null_rows']['severity'] == 'warn'
    assert run({**base, 'null_rows': 300})['null_rows']['severity'] == 'critical'
    assert 'null_rows' not in run({**base, 'null_rows': 0})


def test_no_units_is_critical():
    assert run({'units': {}, 'all': 0, 'multi': 0})['no_units']['severity'] == 'critical'


def test_critical_health_blocks_recommendation():
    critical = [{'code': 'srm', 'severity': 'critical', 'value': 1e-9}]
    summary = stats.summarize({'comparisons': [], 'settings': {}}, critical)
    assert summary['recommendation'] != 'ship'


def test_aa_and_inconclusive_guardrail_do_not_ship():
    winner = dict(role='primary', variant='B', lift=.2, outcome='good', direction='increase', significant=True, flags=[])
    assert stats.summarize({'is_aa':True, 'comparisons':[winner]}, [])['recommendation']=='investigate'
    for status in ('inconclusive', None):
        result = stats.summarize({'comparisons':[winner,dict(role='guardrail',guardrail=status)]}, [])
        assert result['reasons']==['guardrail_pending']
