"""Fixed statistical vectors for the experiment engine (values computed offline; no scipy at runtime)."""
from math import isclose

import pytest

from app.experiments import power, stats


def test_cross_assignment_independence():
    balanced = stats.independence({'red': {'a': 20, 'b': 40}, 'green': {'a': 10, 'b': 20}})
    assert balanced == {'statistic': 0, 'p': 1, 'df': 1, 'total': 90, 'sparse': False}
    correlated = stats.independence({'red': {'a': 10}, 'green': {'b': 10}})
    assert correlated['statistic'] == 20 and correlated['p'] < 0.001
    assert stats.independence({'red': {'a': 10, 'b': 10}}) is None


def test_fixed_design_defers_early_negative_recommendation():
    analysis = {'comparisons': [{'role': 'primary', 'outcome': 'bad', 'flags': ['underpowered']}],
                'settings': {'test': 'fixed'}}
    assert stats.summarize(analysis, [])['reasons'] == ['underpowered']
    assert stats.summarize(analysis, [{'severity': 'critical'}])['recommendation'] == 'investigate'


@pytest.mark.parametrize('statistic, df, expected', [
    (3.841458820694124, 1, 0.05),
    (6.634896601021214, 1, 0.01),
    (5.991464547107979, 2, 0.05),
    (7.814727903251178, 3, 0.05),
    (9.487729036781154, 4, 0.05),
    (11.070497693516351, 5, 0.05),
])
def test_chi_square_p_matches_tables(statistic, df, expected):
    assert isclose(stats.chi_square_p(statistic, df), expected, rel_tol=1e-6)


def test_srm_detects_imbalance():
    balanced = stats.srm_test({'a': 50_100, 'b': 49_900}, {'a': 0.5, 'b': 0.5})
    skewed = stats.srm_test({'a': 101_000, 'b': 99_000}, {'a': 0.5, 'b': 0.5})
    assert balanced['p_value'] > 0.5
    assert isclose(skewed['statistic'], 20.0, rel_tol=1e-9)
    assert skewed['p_value'] < 0.002


def test_holm_and_bh_adjustments():
    p = [0.01, 0.04, 0.03]
    assert [round(value, 6) for value in stats.holm(p)] == [0.03, 0.06, 0.06]
    assert [round(value, 6) for value in stats.benjamini_hochberg(p)] == [0.03, 0.04, 0.04]


def test_z_value():
    assert isclose(stats.z_value(0.975), 1.959963984540054, rel_tol=1e-7)


def test_power_respects_control_position():
    plan = power.PowerRequest(kind='proportion', mean=0.1, mde=0.05, weights=[0.5, 0.1, 0.4])
    reordered = plan.model_copy(update={'weights': [0.1, 0.5, 0.4], 'control_index': 1})
    assert power.calculate(plan)['total_units'] == power.calculate(reordered)['total_units']


@pytest.mark.parametrize('sequential', [True, False])
def test_power_counts_all_primary_comparisons(sequential):
    plan = power.PowerRequest(kind='proportion', mean=0.1, mde=0.05, weights=[1, 1, 1], sequential=sequential)
    single = power.calculate(plan)
    multiple = power.calculate(plan.model_copy(update={'primary_count': 3}))
    assert multiple['alpha_per_comparison'] == pytest.approx(0.05 / 6)
    assert multiple['total_units'] > single['total_units']
    assert multiple['total_units'] == sum(multiple['per_variant'])


def test_power_proportion_matches_closed_form():
    fixed = power.calculate(power.PowerRequest(kind='proportion', mean=0.05, mde=0.05, daily_units=10_000, sequential=False))
    # 2 · (z₀.₉₇₅ + z₀.₈)² · 2p(1−p) / (p·mde)²  with p = 0.05
    assert abs(fixed['total_units'] - 238_606) <= 2
    sequential = power.calculate(power.PowerRequest(kind='proportion', mean=0.05, mde=0.05, daily_units=10_000, sequential=True))
    assert 1.8 < sequential['inflation'] < 2.0


def cells(n, mean, sd):
    return {'n': n, 'sy': n * mean, 'syy': (n - 1) * sd * sd + n * mean * mean}


def test_fixed_scorecard_reference_at_one_standard_error():
    # With a constant control, SE(difference) = 1 and SE(lift) = 0.1.
    design = {'variants': [{'key': 'a', 'is_control': True}, {'key': 'b'}],
              'metrics': {'primary': ['m']}, 'stats': {'test': 'fixed'}}
    raw = {'metrics': {'m': {'a': cells(100, 10, 0), 'b': cells(100, 11, 10)}}, 'units': {'a': 100, 'b': 100}}
    row = stats.analyze(design, {'m': {'definition': {'type': 'mean'}}}, raw)['comparisons'][0]
    assert row['difference'] == pytest.approx(1, abs=1e-6)
    assert row['welch_df'] == pytest.approx(99)
    assert row['difference_ci'] == pytest.approx([-0.984216952, 2.984216952], abs=1e-6)
    assert row['welch_p'] > row['p_value']
    sequential = stats.analyze(design, {'m': {'definition': {'type': 'mean'}}}, raw, overrides={'test': 'sequential'})
    assert 'welch_p' not in sequential['comparisons'][0]
    assert row['ci'] == pytest.approx([-0.0959963985, 0.2959963985], abs=1e-6)
    assert row['p_value'] == pytest.approx(0.3173105079, abs=1e-6)


def test_student_tails_and_unequal_variance():
    # Analytic two-sided tails for df=1 and df=2, and the standard 30 df critical point.
    assert stats.student_two_sided(1, 1) == pytest.approx(0.5, abs=1e-10)
    assert stats.student_two_sided(-1, 2) == pytest.approx(1 - 1 / 3 ** .5, abs=1e-10)
    assert stats.student_two_sided(2.042272456, 30) == pytest.approx(.05, abs=1e-8)
    assert stats.student_critical(.05, 30) == pytest.approx(2.042272456, abs=1e-8)
    item = {'difference': 0, 'difference_variance': 5, 'control': {'variance': 1, 'n': 31},
            'treatment': {'variance': 4, 'n': 61}}
    stats.welch_difference(item, .05)
    assert item['welch_df'] == pytest.approx(25 / (1 / 30 + 16 / 60))
    assert item['welch_p'] == 1


def test_mean_lift_and_interval():
    design = {'variants': [{'key': 'a', 'weight': 0.5, 'is_control': True}, {'key': 'b', 'weight': 0.5}],
              'metrics': {'primary': ['m'], 'secondary': [], 'guardrail': []}, 'stats': {'test': 'fixed', 'alpha': 0.05, 'cuped': False}}
    metrics = {'m': {'name': 'm', 'definition': {'type': 'mean', 'direction': 'increase'}}}
    raw = {'metrics': {'m': {'a': cells(10_000, 10.0, 5.0), 'b': cells(10_000, 10.5, 5.0)}}, 'units': {'a': 10_000, 'b': 10_000}}
    item = stats.analyze(design, metrics, raw)['comparisons'][0]
    assert isclose(item['lift'], 0.05, rel_tol=1e-3)
    assert item['ci'][0] > 0 and item['p_value'] < 1e-8
    assert item['outcome'] == 'good'


def test_heterogeneity_flags_different_segments():
    same = stats.heterogeneity([{'lift': 0.05, 'lift_variance': 0.0001}, {'lift': 0.051, 'lift_variance': 0.0001}, {'lift': 0.049, 'lift_variance': 0.0001}])
    different = stats.heterogeneity([{'lift': 0.0, 'lift_variance': 0.0001}, {'lift': 0.2, 'lift_variance': 0.0001}])
    assert same['p'] > 0.5
    assert different['p'] < 1e-6


def test_slice_bh_and_small_arm_boundary():
    design = {'variants': [{'key': 'a', 'is_control': True}, {'key': 'b'}], 'metrics': {'primary': ['m']}}
    metrics = {'m': {'definition': {'type': 'quantile'}}}
    raw = {}
    for n, value in [(99, 10.3), (100, 10)]:
        raw[str(n)] = {'units': {'a': 100, 'b': n}, 'metrics': {'m': {
            'a': {'n': 100, 'q': 10, 'lo': 9.8, 'hi': 10.2},
            'b': {'n': n, 'q': value, 'lo': value - 0.2, 'hi': value + 0.2}}}}
    rows = stats.slices(design, metrics, {'country': raw})['country']['segments']
    large, small = [row['comparisons'][0] for row in rows]
    assert 'small_segment' not in large['flags'] and 'small_segment' in small['flags']
    assert small['p_value'] < 0.05 < small['p_adjusted'] and not small['significant']
    assert isclose(small['p_adjusted'], 2 * small['p_value'])


def test_quantile_estimate_uses_order_statistic_interval():
    per_variant, _ = stats.estimates('quantile', {'a': {'n': 1000, 'q': 10.0, 'lo': 9.0, 'hi': 11.0}}, False)
    assert per_variant['a']['estimate'] == 10.0
    assert isclose(per_variant['a']['variance'], (2.0 / (2 * 1.95996)) ** 2, rel_tol=1e-4)
