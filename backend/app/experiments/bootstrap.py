"""Poisson bootstrap of continuous quantiles from sorted value frequencies."""
from itertools import groupby
from random import Random
from statistics import variance


def poisson_total(rng, rate):
    # Split the Poisson process at its kth arrival until the residual interval is small.
    count = 0
    while rate > 30:
        k = int(rate * 0.875)
        arrival = rng.gammavariate(k, 1)
        if arrival > rate:
            return count + sum(rng.random() < rate / arrival for _ in range(k - 1))
        count += k
        rate -= arrival
    while rate > 0:
        rate -= rng.expovariate(1)
        count += int(rate > 0)
    return count


def ranks(n, q, rng):
    # Independent Poisson(1) weights conditioned on their sum are multinomial.
    # Sample only the two adjacent uniform order statistics needed by quantile_cont.
    total = poisson_total(rng, n)
    while not total:
        total = poisson_total(rng, n)
    position = (total - 1) * q
    k = int(position) + 1
    left = rng.betavariate(k, total + 1 - k)
    right = left + (1 - left) * rng.betavariate(1, total - k) if k < total else left
    return min(int(left * n), n - 1), min(int(right * n), n - 1), position % 1


def bounds(values):
    ordered = sorted(values)
    def at(p):
        index = (len(ordered) - 1) * p
        i = int(index)
        return ordered[i] + (ordered[i + 1] - ordered[i]) * (index - i)
    return [at(0.025), at(0.975)]


def sample_ranks(n, q, metric, variant):
    rng = Random(f'{metric}:{variant}')
    position = (n - 1) * q
    samples = [(int(position), min(int(position) + 1, n - 1), position % 1)]
    if n > 1:
        samples.extend(ranks(n, q, rng) for _ in range(1000))
    return samples


def positions(samples):
    return {i for a, b, _ in samples for i in (a, b)}


def event_summary(rows, control):
    """Pair trial IDs explicitly, since a Poisson draw can omit every cluster in a small arm."""
    cells, draws = {}, {}
    matched, latest = 0, ''
    for variant, group in groupby(rows, key=lambda row: row[1]):
        sample = {}
        for _, _, units, count, events, timestamp, trial, estimate in group:
            if trial is not None and estimate is not None:
                sample[int(trial)] = float(estimate)
        matched += int(count)
        latest = max(latest, str(timestamp or ''))
        cell = cells[variant] = {'n': int(count), 'units': int(units), 'events': int(events), 'q': sample.pop(0, None)}
        if int(count) and cell['q'] is None:
            raise ValueError('Missing event quantile')
        if int(count) > 1 and len(sample) > 1:
            draws[variant] = sample
            cell['lo'], cell['hi'] = bounds(sample.values())
            cell['bootstrap_variance'] = variance(sample.values())
    if control in draws:
        baseline = draws[control]
        for variant, sample in draws.items():
            common = sample.keys() & baseline.keys()
            if variant != control and len(common) > 1:
                cells[variant]['bootstrap_difference_ci'] = bounds(sample[i] - baseline[i] for i in common)
    return cells, matched, latest


def summarize(rows, q, metric, control, plans=None):
    """Local rows have frequencies. Sparse warehouse rows have a one-based rank instead."""
    cells, draws = {}, {}
    matched, latest = 0, ''
    for variant, group in groupby(rows, key=lambda row: row[0]):
        offset, wanted, values = 0, [], {}
        samples = None
        for _, value, freq, n, matches, timestamp in group:
            matched += int(matches)
            latest = max(latest, str(timestamp or ''))
            if value is None:
                continue
            n = int(n)
            if plans is not None:
                samples = plans[variant]
                values[int(freq) - 1] = float(value)
                offset = n
                continue
            if not offset:
                samples = sample_ranks(n, q, metric, variant)
                wanted = sorted(positions(samples), reverse=True)
            offset += int(freq)
            while wanted and wanted[-1] < offset:
                values[wanted.pop()] = float(value)
        if not offset:
            continue
        if wanted or samples is None or not positions(samples).issubset(values):
            raise ValueError('Incomplete quantile rank result')
        point, *replicates = [values[a] + (values[b] - values[a]) * w for a, b, w in samples]
        cell = cells[variant] = {'n': offset, 'q': point}
        if replicates:
            draws[variant] = replicates
            cell['lo'], cell['hi'] = bounds(replicates)
            cell['bootstrap_variance'] = variance(replicates)
    if control in draws:
        for variant, sample in draws.items():
            if variant != control:
                cells[variant]['bootstrap_difference_ci'] = bounds(t - c for t, c in zip(sample, draws[control]))
    return cells, matched, latest
