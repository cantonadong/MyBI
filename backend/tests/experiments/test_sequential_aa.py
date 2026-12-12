"""Simulated A/A with daily peeking: the always-valid (mSPRT) p-value keeps the false-positive rate near α, while
re-testing a fixed-horizon p-value every day inflates it — the reason the default test is sequential."""
import random

from app.experiments import stats

SIMULATIONS, PEEKS, PER_PEEK, ALPHA = 1000, 30, 200, 0.05


def cell(values):
    return {'n': len(values), 'sy': sum(values), 'syy': sum(value * value for value in values)}


def merge(total, values):
    added = cell(values)
    return {key: total.get(key, 0) + added[key] for key in added}


def test_sequential_controls_peeking_and_fixed_does_not():
    rng = random.Random(20261212)
    planned = 2 * PER_PEEK * PEEKS
    sequential_hits = fixed_hits = 0
    design = {'variants': [{'key': 'a', 'is_control': True}, {'key': 'b'}], 'metrics': {'primary': ['m']},
              'stats': {'test': 'sequential', 'planned_units': planned, 'alpha': ALPHA, 'cuped': False}}
    metrics = {'m': {'definition': {'type': 'mean'}}}
    for _ in range(SIMULATIONS):
        cells = {'a': {}, 'b': {}}
        previous, sequential_flag, fixed_flag = None, False, False
        for _ in range(PEEKS):
            for variant in cells:
                cells[variant] = merge(cells[variant], [rng.gauss(10, 4) for _ in range(PER_PEEK)])
            raw = {'metrics': {'m': cells}, 'units': {key: cell['n'] for key, cell in cells.items()}}
            current = stats.analyze(design, metrics, raw, previous)
            result = current['comparisons'][0]
            if previous:
                assert result['p_value'] <= previous['comparisons'][0]['p_value']
            sequential_flag |= result['significant']
            assert sequential_flag == (result['p_value'] < ALPHA)
            previous = current
            z = abs(result['lift']) / result['lift_variance'] ** 0.5
            fixed_flag |= 2 * (1 - stats.NORMAL.cdf(z)) < ALPHA
        sequential_hits += sequential_flag
        fixed_hits += fixed_flag
    assert sequential_hits / SIMULATIONS <= ALPHA
    assert fixed_hits / SIMULATIONS >= 0.12
