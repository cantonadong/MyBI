"""Closed-form power references, no external statistical packages."""
from app.experiments.power import PowerRequest, calculate


def test_fixed_mean_reference_and_cuped_days():
    # z(.975) + z(.8) = 2.801585218, equal groups, common SD 10, absolute effect 2.
    plan = PowerRequest(kind='mean', mean=20, sd=10, mde=.1, sequential=False, daily_units=100)
    plain = calculate(plan)
    assert plain['per_variant'] == [393, 393]
    assert plain['total_units'] == 786 and plain['days'] == 8
    adjusted = calculate(plan.model_copy(update={'correlation': .6}))
    assert adjusted['per_variant'] == [252, 252]
    assert adjusted['days'] == 6 and adjusted['days_without_cuped'] == 8


def test_minimum_arm_size_and_total_agree():
    result = calculate(PowerRequest(mean=10, sd=.01, mde=.1, weights=[1, 3, 6], daily_units=10, sequential=False))
    assert result['per_variant'] == [30, 90, 180]
    assert result['total_units'] == sum(result['per_variant']) == 300
    assert [point['days'] for point in result['mde_curve']] == [42, 56]
