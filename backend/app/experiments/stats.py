"""Experiment statistics, pure Python (no numpy/scipy): every figure comes from per-variant sufficient statistics
n, Σy, Σy², Σx, Σx², Σxy computed by SQL.

- mean / proportion / retention: per-unit mean; ratio: Σy/Σx with the delta method (x = denominator per unit)
- CUPED (mean / proportion): pooled within-variant θ on the pre-exposure covariate x
- relative lift L = m_T/m_C − 1 with the delta-method variance; significance and colours use L
- fixed-horizon z test, or the always-valid normal-mixture sequential test (mSPRT)
- corrections: primary metrics × variants Holm (sequential: Bonferroni); secondary Benjamini-Hochberg (sequential:
  Bonferroni); guardrails one-sided non-inferiority without correction
- Bayesian view: normal posterior on L, chance to win and expected loss
"""
from functools import lru_cache
from math import exp, isfinite, lgamma, log, log1p, sqrt
from statistics import NormalDist

NORMAL = NormalDist()
MIN_UNITS = 30


def z_value(p: float) -> float:
    return NORMAL.inv_cdf(min(max(p, 1e-15), 1 - 1e-15))


def gamma_q(a: float, x: float) -> float:
    """Regularized upper incomplete gamma Q(a, x) (Numerical Recipes gser / gcf)."""
    if x <= 0:
        return 1.0
    prefix = -x + a * log(x) - lgamma(a)
    if x < a + 1:
        term = total = 1.0 / a
        ap = a
        for _ in range(10000):
            ap += 1
            term *= x / ap
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return max(0.0, 1.0 - total * exp(prefix))
    tiny = 1e-300
    b = x + 1 - a
    c, d = 1 / tiny, 1 / b
    h = d
    for i in range(1, 10000):
        an = -i * (i - a)
        b += 2
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1 / d
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-15:
            break
    return min(1.0, exp(prefix) * h)


def chi_square_p(statistic: float, df: int) -> float:
    return gamma_q(df / 2, statistic / 2) if df > 0 else 1.0


def independence(groups: dict) -> dict | None:
    """Pearson test on the two assignments among jointly exposed units."""
    rows = [counts for counts in groups.values() if sum(counts.values()) > 0]
    columns = {variant for counts in rows for variant, n in counts.items() if n > 0}
    if len(rows) < 2 or len(columns) < 2:
        return None
    totals = {variant: sum(counts.get(variant, 0) for counts in rows) for variant in columns}
    total = sum(totals.values())
    statistic, minimum = 0.0, total
    for counts in rows:
        size = sum(counts.values())
        for variant, n in totals.items():
            expected = size * n / total
            minimum = min(minimum, expected)
            statistic += (counts.get(variant, 0) - expected) ** 2 / expected
    df = (len(rows) - 1) * (len(columns) - 1)
    return {'statistic': statistic, 'df': df, 'total': total, 'p': chi_square_p(statistic, df), 'sparse': minimum < 5}


def srm_test(observed: dict, weights: dict) -> dict:
    total = sum(observed.get(key, 0) for key in weights)
    if total <= 0:
        return {'statistic': 0.0, 'p_value': 1.0, 'total': 0}
    statistic = sum((observed.get(key, 0) - total * weight) ** 2 / (total * weight) for key, weight in weights.items() if weight > 0)
    return {'statistic': statistic, 'p_value': chi_square_p(statistic, len(weights) - 1), 'total': total}


def moments(raw: dict) -> dict | None:
    n = float(raw.get('n') or 0)
    if n < 2:
        return None
    get = lambda key: float(raw.get(key) or 0)
    sy, syy, sx, sxx, sxy = get('sy'), get('syy'), get('sx'), get('sxx'), get('sxy')
    return {'n': n, 'mean_y': sy / n, 'mean_x': sx / n,
            'var_y': max(0.0, (syy - sy * sy / n) / (n - 1)), 'var_x': max(0.0, (sxx - sx * sx / n) / (n - 1)),
            'cov': (sxy - sy * sx / n) / (n - 1)}


def estimates(kind: str, cells: dict, cuped: bool) -> tuple[dict, dict]:
    """Per-variant (estimate, variance of the estimate); plus CUPED info."""
    if kind == 'quantile':
        # New snapshots store bootstrap variance. Legacy snapshots only have rank bounds.
        result = {}
        for key, cell in cells.items():
            n, low, high = float(cell.get('n') or 0), cell.get('lo'), cell.get('hi')
            if n < 2 or low is None or high is None:
                continue
            se = max(float(high) - float(low), 0.0) / (2 * 1.959963984540054)
            result[key] = {'n': n, 'estimate': float(cell.get('q') or 0), 'variance': cell.get('bootstrap_variance', se * se), 'lower': float(low), 'upper': float(high)}
        return result, {}
    m = {key: moments(value) for key, value in cells.items()}
    m = {key: value for key, value in m.items() if value}
    result, info = {}, {}
    if kind == 'ratio' and cuped and all('sa' in cells[key] and 'sb' in cells[key] for key in m):
        adjusted = ratio_cuped(cells, m)
        if adjusted:
            return adjusted
    if kind == 'ratio':
        for key, s in m.items():
            if s['mean_x'] == 0:
                continue
            ratio = s['mean_y'] / s['mean_x']
            variance = (s['var_y'] / s['mean_x'] ** 2 - 2 * s['mean_y'] * s['cov'] / s['mean_x'] ** 3 + s['mean_y'] ** 2 * s['var_x'] / s['mean_x'] ** 4) / s['n']
            result[key] = {'n': s['n'], 'estimate': ratio, 'variance': max(variance, 0.0), 'numerator': s['mean_y'], 'denominator': s['mean_x']}
        return result, info
    denominator = sum((s['n'] - 1) * s['var_x'] for s in m.values())
    if cuped and denominator > 0:
        theta = sum((s['n'] - 1) * s['cov'] for s in m.values()) / denominator
        pooled_x = sum(s['n'] * s['mean_x'] for s in m.values()) / sum(s['n'] for s in m.values())
        raw_variance = sum(s['var_y'] / s['n'] for s in m.values())
        adjusted = 0.0
        for key, s in m.items():
            variance = max(s['var_y'] - 2 * theta * s['cov'] + theta * theta * s['var_x'], 0.0) / s['n']
            adjusted += variance
            result[key] = {'n': s['n'], 'estimate': s['mean_y'] - theta * (s['mean_x'] - pooled_x), 'variance': variance,
                           'unadjusted': s['mean_y'], 'pre_mean': s['mean_x'], 'pre_variance': s['var_x'] / s['n']}
        info = {'theta': theta, 'variance_reduction': 1 - adjusted / raw_variance if raw_variance > 0 else 0.0}
        return result, info
    for key, s in m.items():
        result[key] = {'n': s['n'], 'estimate': s['mean_y'], 'variance': s['var_y'] / s['n']}
    return result, info


def ratio_cuped(cells: dict, m: dict) -> tuple[dict, dict] | None:
    """CUPED for a ratio metric R = ȳ / x̄ with the pre-exposure ratio R' = ā / b̄ as covariate: both are linearised
    (delta method), ψ = (y − R·x) / x̄ and φ = (a − R'·b) / b̄; θ pools Cov(ψ, φ) / Var(φ) over the variants and the
    estimate becomes R − θ·(R' − R'_pooled), with variance (Var ψ − 2θ·Cov + θ²·Var φ) / n."""
    parts, total_a, total_b = {}, 0.0, 0.0
    for key, s in m.items():
        raw, n = cells[key], s['n']
        get = lambda name: float(raw.get(name) or 0)
        cov = lambda sp, sq, spq: (get(spq) - get(sp) * get(sq) / n) / (n - 1)
        mean_a, mean_b = get('sa') / n, get('sb') / n
        if s['mean_x'] == 0 or mean_b == 0:
            return None
        r, r_pre = s['mean_y'] / s['mean_x'], mean_a / mean_b
        var_a, var_b, cov_ab = cov('sa', 'sa', 'saa'), cov('sb', 'sb', 'sbb'), cov('sa', 'sb', 'sab')
        cov_ya, cov_yb, cov_xa, cov_xb = cov('sy', 'sa', 'sya'), cov('sy', 'sb', 'syb'), cov('sx', 'sa', 'sxa'), cov('sx', 'sb', 'sxb')
        var_psi = (s['var_y'] - 2 * r * s['cov'] + r * r * s['var_x']) / s['mean_x'] ** 2
        var_phi = (var_a - 2 * r_pre * cov_ab + r_pre * r_pre * var_b) / mean_b ** 2
        cov_psi_phi = (cov_ya - r_pre * cov_yb - r * cov_xa + r * r_pre * cov_xb) / (s['mean_x'] * mean_b)
        parts[key] = {'n': n, 'r': r, 'r_pre': r_pre, 'var_psi': max(var_psi, 0.0), 'var_phi': max(var_phi, 0.0), 'cov': cov_psi_phi,
                      'numerator': s['mean_y'], 'denominator': s['mean_x']}
        total_a, total_b = total_a + get('sa'), total_b + get('sb')
    denominator = sum((p['n'] - 1) * p['var_phi'] for p in parts.values())
    if denominator <= 0 or total_b == 0:
        return None
    theta = sum((p['n'] - 1) * p['cov'] for p in parts.values()) / denominator
    pooled = total_a / total_b
    result, raw_variance, adjusted = {}, 0.0, 0.0
    for key, p in parts.items():
        variance = max(p['var_psi'] - 2 * theta * p['cov'] + theta * theta * p['var_phi'], 0.0) / p['n']
        raw_variance += p['var_psi'] / p['n']
        adjusted += variance
        result[key] = {'n': p['n'], 'estimate': p['r'] - theta * (p['r_pre'] - pooled), 'variance': variance, 'unadjusted': p['r'],
                       'numerator': p['numerator'], 'denominator': p['denominator'], 'pre_mean': p['r_pre'], 'pre_variance': p['var_phi'] / p['n']}
    return result, {'theta': theta, 'variance_reduction': 1 - adjusted / raw_variance if raw_variance > 0 else 0.0}


def sequential_half_width(variance: float, alpha: float, total_units: float, planned_units: float) -> float:
    """Always-valid CI half width of the normal-mixture SPRT, tuned to be tightest near planned_units."""
    if variance <= 0:
        return 0.0
    c = -2 * log(alpha)
    tau2 = total_units * variance * (c + log(c + 1)) / max(planned_units, 1.0)
    return sqrt(variance * (variance + tau2) / tau2 * (c + log((variance + tau2) / variance)))


def sequential_p(estimate: float, variance: float, total_units: float, planned_units: float, alpha: float) -> float:
    if variance <= 0:
        return 1.0
    c = -2 * log(alpha)
    tau2 = total_units * variance * (c + log(c + 1)) / max(planned_units, 1.0)
    log_lr = 0.5 * log(variance / (variance + tau2)) + tau2 * estimate * estimate / (2 * variance * (variance + tau2))
    return min(1.0, exp(-log_lr)) if log_lr < 700 else 0.0


def holm(p_values: list[float]) -> list[float]:
    order = sorted(range(len(p_values)), key=lambda index: p_values[index])
    adjusted, running = [0.0] * len(p_values), 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (len(p_values) - rank) * p_values[index]))
        adjusted[index] = running
    return adjusted


def benjamini_hochberg(p_values: list[float]) -> list[float]:
    m = len(p_values)
    order = sorted(range(m), key=lambda index: p_values[index], reverse=True)
    adjusted, running = [0.0] * m, 1.0
    for position, index in enumerate(order):
        rank = m - position
        running = min(running, p_values[index] * m / rank)
        adjusted[index] = min(1.0, running)
    return adjusted


def interval(estimate, variance, alpha, sequential, total, planned):
    if variance <= 0 or not isfinite(variance):
        return [estimate, estimate]
    half = sequential_half_width(variance, alpha, total, planned) if sequential else z_value(1 - alpha / 2) * sqrt(variance)
    return [estimate - half, estimate + half]


def student_two_sided(t: float, df: float) -> float:
    """Two-sided Student tail via the regularized incomplete beta continued fraction."""
    if not t:
        return 1.0
    ratio = t * t / df
    if not isfinite(ratio):
        return 0.0
    a, b = df / 2, 0.5
    complement = ratio < (b + 1) / (a + 1)
    x = (ratio if complement else 1) / (1 + ratio)
    if not x:
        return 1.0 if complement else 0.0
    if complement:
        a, b = b, a
    factor = exp(lgamma(a + b) - lgamma(a) - lgamma(b) + a * log(x) + b * log1p(-x)) / a
    c, d = 1.0, 1 / (1 - (a + b) * x / (a + 1))
    value = factor * d
    for m in range(1, 501):
        k = a + 2 * m
        for coefficient in (m * (b - m) * x / ((k - 1) * k),
                            -(a + m) * (a + b + m) * x / (k * (k + 1))):
            c = (1 + coefficient / c) or 1e-300
            d = 1 / ((1 + coefficient * d) or 1e-300)
            step = c * d
            value *= step
        if abs(step - 1) < 1e-13:
            return min(1.0, max(0.0, 1 - value if complement else value))
    raise ArithmeticError('Student tail did not converge')


@lru_cache(maxsize=512)
def student_critical(alpha: float, df: float) -> float:
    low, high = 0.0, 2 * z_value(1 - alpha / 2)
    while student_two_sided(high, df) > alpha:
        high *= 2
    for _ in range(36):
        middle = (low + high) / 2
        if student_two_sided(middle, df) > alpha:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def welch_difference(item, alpha):
    """Absolute mean contrast only. Decisions continue to use relative lift."""
    control, treatment = item['control'], item['treatment']
    variance = item['difference_variance']
    share = control['variance'] / variance
    df = 1 / (share ** 2 / (control['n'] - 1) + (1 - share) ** 2 / (treatment['n'] - 1))
    se, delta = sqrt(variance), item['difference']
    half = student_critical(alpha, df) * se
    item['welch_df'] = df
    item['welch_p'] = student_two_sided(delta / se, df)
    item['difference_ci'] = [delta - half, delta + half]


def compare(control: dict, treatment: dict) -> dict | None:
    mc, mt = control['estimate'], treatment['estimate']
    vc, vt = control['variance'], treatment['variance']
    if mc == 0 or control['n'] < MIN_UNITS or treatment['n'] < MIN_UNITS:
        return None
    lift = mt / mc - 1
    lift_variance = vt / mc ** 2 + mt ** 2 * vc / mc ** 4
    return {'lift': lift, 'lift_variance': lift_variance, 'difference': mt - mc, 'difference_variance': vt + vc,
            'total_units': control['n'] + treatment['n']}


def analyze(design: dict, metrics: dict, raw: dict, previous: dict | None = None, overrides: dict | None = None, *, absolute=True) -> dict:
    """design: experiment document; metrics: id -> {name, definition}; raw: stats JSON; previous: earlier analysis
    (sequential p-values only ever decrease); overrides: statistics settings to try without saving."""
    settings = {**design.get('stats', {}), **(overrides or {})}
    alpha = float(settings.get('alpha') or 0.05)
    sequential = settings.get('test', 'sequential') == 'sequential'
    planned = float(settings.get('planned_units') or 0)
    prior_sd = settings.get('bayes_prior_sd')
    variants = design.get('variants', [])
    control = next((item['key'] for item in variants if item.get('is_control')), variants[0]['key'] if variants else None)
    treatments = [item['key'] for item in variants if item['key'] != control]
    roles = design.get('metrics', {})
    previous_p = {(item['metric'], item['variant']): item.get('p_sequential') for item in (previous or {}).get('comparisons', []) if item.get('p_sequential') is not None}
    comparisons = []
    units = {key: float(value) for key, value in raw.get('units', {}).items()}
    total_units = sum(units.get(key, 0) for key in [control, *treatments])
    planned_units = planned or max(5000.0, 2 * total_units)
    for role in ('primary', 'secondary', 'guardrail'):
        for metric_id in roles.get(role, []):
            metric = metrics.get(metric_id)
            cells = raw.get('metrics', {}).get(metric_id)
            if not metric or cells is None:
                continue
            definition = metric['definition']
            kind = definition.get('type', 'mean')
            per_variant, cuped = estimates(kind, cells, bool(settings.get('cuped', True)) and kind in {'mean', 'proportion', 'ratio'} and bool(definition.get('cuped', {}).get('enabled')))
            for variant in treatments:
                item = {'metric': metric_id, 'role': role, 'variant': variant, 'type': kind, 'direction': definition.get('direction', 'increase'),
                        'control': per_variant.get(control), 'treatment': per_variant.get(variant), 'cuped': cuped or None, 'flags': [],
                        'margin': float(definition.get('guardrail_margin') or 0.01) if role == 'guardrail' else None}
                if kind == 'quantile' and 'bootstrap_difference_ci' in cells.get(variant, {}):
                    item['bootstrap_difference_ci'] = cells[variant]['bootstrap_difference_ci']
                result = compare(per_variant[control], per_variant[variant]) if control in per_variant and variant in per_variant else None
                if result is None:
                    if sequential and (metric_id, variant) in previous_p:
                        item['p_sequential'] = previous_p[metric_id, variant]
                    item['flags'].append('insufficient')
                    comparisons.append(item)
                    continue
                item.update(result)
                se = sqrt(result['lift_variance'])
                fixed_p = 2 * (1 - NORMAL.cdf(abs(result['lift']) / se)) if se > 0 else (0.0 if result['lift'] else 1.0)
                if sequential:
                    current = sequential_p(result['lift'], result['lift_variance'], result['total_units'], planned_units, alpha)
                    earlier = previous_p.get((metric_id, variant))
                    item['p_sequential'] = min(current, earlier) if earlier is not None else current
                    item['p_value'] = item['p_sequential']
                    if current > item['p_sequential']:
                        item['p_current'] = current
                else:
                    item['p_value'] = fixed_p
                if prior_sd is not None or settings.get('engine') == 'bayesian':
                    item['bayes'] = bayes(result['lift'], result['lift_variance'], prior_sd, item['direction'], alpha)
                comparisons.append(item)
    # Multiple-comparison families.
    families = {'primary': [item for item in comparisons if item['role'] == 'primary' and 'p_value' in item],
                'secondary': [item for item in comparisons if item['role'] == 'secondary' and 'p_value' in item]}
    for name, family in families.items():
        m = len(family)
        if not m:
            continue
        p = [item['p_value'] for item in family]
        if sequential:
            adjusted, levels = [min(1.0, value * m) for value in p], [alpha / m] * m
        elif name == 'primary':
            adjusted, levels = holm(p), [alpha / m] * m
        else:
            adjusted = benjamini_hochberg(p)
            selected = sum(value < alpha for value in adjusted)
            levels = [alpha * max(selected, 1) / m] * m
        for item, value, level in zip(family, adjusted, levels):
            item['p_adjusted'], item['alpha_used'] = value, level
    for item in comparisons:
        if 'lift' not in item:
            continue
        level = item.get('alpha_used', alpha)
        item['alpha_used'] = level
        item['ci'] = interval(item['lift'], item['lift_variance'], level, sequential, item['total_units'], planned_units)
        if absolute and not sequential and item['type'] == 'mean' and item['difference_variance'] > 0:
            welch_difference(item, level)
        elif absolute:
            item['difference_ci'] = interval(item['difference'], item['difference_variance'], level, sequential, item['total_units'], planned_units)
        if sequential:
            significant = item['ci'][0] > 0 or item['ci'][1] < 0
        else:
            significant = item.get('p_adjusted', item['p_value']) < alpha
        better = item['lift'] > 0 if item['direction'] == 'increase' else item['lift'] < 0
        item['significant'] = significant
        item['outcome'] = ('good' if better else 'bad') if significant else 'neutral'
        if item['role'] == 'guardrail':
            item['guardrail'] = guardrail(item, alpha, sequential, planned_units)
        if not sequential and planned and total_units < planned:
            item['flags'].append('underpowered')
    return {'control': control, 'treatments': treatments, 'comparisons': comparisons, 'units': units, 'total_units': total_units,
            'planned_units': planned or None, 'settings': {'alpha': alpha, 'test': 'sequential' if sequential else 'fixed',
            'engine': settings.get('engine', 'frequentist'), 'cuped': bool(settings.get('cuped', True)), 'bayes_prior_sd': prior_sd}}


def guardrail(item: dict, alpha: float, sequential: bool, planned_units: float) -> str:
    margin = float(item.get('margin') or 0.01)
    if sequential:
        low, high = interval(item['lift'], item['lift_variance'], alpha, True, item['total_units'], planned_units)
    else:
        half = z_value(1 - alpha) * sqrt(item['lift_variance'])
        low, high = item['lift'] - half, item['lift'] + half
    two_sided = item['ci']
    if item['direction'] == 'increase':
        if two_sided[1] < 0 and item['significant']:
            return 'fail'
        return 'pass' if low > -margin else 'inconclusive'
    if two_sided[0] > 0 and item['significant']:
        return 'fail'
    return 'pass' if high < margin else 'inconclusive'


def bayes(lift: float, variance: float, prior_sd, direction: str, alpha: float) -> dict:
    if variance <= 0:
        return {}
    precision = 1 / variance + (1 / float(prior_sd) ** 2 if prior_sd else 0.0)
    sd = sqrt(1 / precision)
    mean = (lift / variance) / precision
    ratio = mean / sd
    if direction == 'increase':
        chance = NORMAL.cdf(ratio)
        loss = sd * NORMAL.pdf(ratio) - mean * NORMAL.cdf(-ratio)
    else:
        chance = NORMAL.cdf(-ratio)
        loss = sd * NORMAL.pdf(ratio) + mean * NORMAL.cdf(ratio)
    z = z_value(1 - alpha / 2)
    return {'mean': mean, 'sd': sd, 'chance_to_win': chance, 'expected_loss': max(loss, 0.0), 'credible_interval': [mean - z * sd, mean + z * sd]}


SLICE_KEEP = ('metric', 'role', 'variant', 'type', 'direction', 'lift', 'lift_variance', 'ci', 'p_value', 'significant', 'outcome', 'flags')


def heterogeneity(items: list[dict]) -> dict | None:
    """Cochran's Q: do segment lifts differ by more than chance? Inverse-variance weights, df = segments − 1."""
    usable = [item for item in items if item.get('lift_variance') and item['lift_variance'] > 0]
    if len(usable) < 2:
        return None
    weights = [1 / item['lift_variance'] for item in usable]
    pooled = sum(w * item['lift'] for w, item in zip(weights, usable)) / sum(weights)
    q = sum(w * (item['lift'] - pooled) ** 2 for w, item in zip(weights, usable))
    df = len(usable) - 1
    i2 = max(0.0, (q - df) / q) if q > 0 else 0.0
    return {'q': q, 'df': df, 'p': chi_square_p(q, df), 'i2': i2, 'pooled': pooled}


def slices(design: dict, metrics: dict, raw_slices: dict | None, overrides: dict | None = None) -> dict:
    """Exploratory per-segment results: fixed-horizon intervals, BH-corrected across all comparisons of a dimension,
    plus a heterogeneity test per metric and variant. Never used for the recommendation."""
    out = {}
    for dimension, segments in (raw_slices or {}).items():
        base = {**design.get('stats', {}), **(overrides or {})}
        settings = {**base, 'test': 'fixed', 'planned_units': None, 'alpha': float(base.get('alpha') or 0.05)}
        rows = []
        for value, raw in segments.items():
            analysis = analyze({**design, 'stats': settings}, metrics, raw, absolute=False)
            rows.append({'value': value, 'units': analysis['units'], 'total_units': analysis['total_units'],
                         'comparisons': [{**{key: item[key] for key in SLICE_KEEP if key in item},
                                          'control_n': raw['metrics'][item['metric']].get(analysis['control'], {}).get('n', 0),
                                          'treatment_n': raw['metrics'][item['metric']].get(item['variant'], {}).get('n', 0),
                                          'control_value': (item.get('control') or {}).get('estimate'),
                                          'treatment_value': (item.get('treatment') or {}).get('estimate')}
                                         for item in analysis['comparisons']]})
        family = [item for row in rows for item in row['comparisons'] if 'p_value' in item]
        for item, adjusted in zip(family, benjamini_hochberg([i['p_value'] for i in family])):
            item['p_adjusted'] = adjusted
            item['significant'] = adjusted < settings['alpha']
            better = item['lift'] > 0 if item['direction'] == 'increase' else item['lift'] < 0
            item['outcome'] = ('good' if better else 'bad') if item['significant'] else 'neutral'
            item['ci'] = interval(item['lift'], item['lift_variance'], settings['alpha'], False, 0, 0)
        pairs = {}
        for row in rows:
            for item in row['comparisons']:
                if min(item['control_n'], item['treatment_n']) < 100:
                    item['flags'].append('small_segment')
                if row['value'] != '__other__' and 'lift' in item:
                    pairs.setdefault((item['metric'], item['variant']), []).append(item)
        rows.sort(key=lambda row: (row['value'] in {'__other__', '__null__'}, -row['total_units'], row['value']))
        tests = []
        for (metric_id, variant), items in sorted(pairs.items()):
            result = heterogeneity(items)
            if result:
                tests.append({'metric': metric_id, 'variant': variant, **result, 'heterogeneous': result['p'] < 0.01})
        for item in family:
            item.pop('lift_variance', None)
        out[dimension] = {'segments': rows, 'heterogeneity': tests, 'alpha': settings['alpha'], 'correction': 'bh'}
    return out


def summarize(analysis: dict, health: list[dict]) -> dict:
    """Deterministic recommendation; the interface words it from the reasons."""
    reasons = []
    if any(item['severity'] == 'critical' for item in health):
        return {'recommendation': 'investigate', 'reasons': ['health_critical']}
    primary = [item for item in analysis['comparisons'] if item['role'] == 'primary']
    guardrails = [item for item in analysis['comparisons'] if item['role'] == 'guardrail']
    if not primary or any('insufficient' in item['flags'] for item in primary):
        return {'recommendation': 'keep_running', 'reasons': ['insufficient_data']}
    if analysis.get('is_aa'):
        if any(item.get('significant') for item in primary):
            return {'recommendation': 'investigate', 'reasons': ['aa_difference']}
        return {'recommendation': 'no_effect', 'reasons': ['aa_calibration']}
    if any('underpowered' in item['flags'] for item in primary):
        return {'recommendation': 'keep_running', 'reasons': ['underpowered']}
    if any(item.get('guardrail') == 'fail' for item in guardrails):
        reasons.append('guardrail_failed')
    if any(item.get('outcome') == 'bad' for item in primary):
        reasons.append('primary_worse')
    if reasons:
        return {'recommendation': 'no_ship', 'reasons': reasons}
    winners = [item for item in primary if item.get('outcome') == 'good']
    if winners and any(item.get('guardrail') != 'pass' for item in guardrails):
        return {'recommendation': 'keep_running', 'reasons': ['guardrail_pending']}
    if winners:
        best = max(winners, key=lambda item: item['lift'] if item['direction'] == 'increase' else -item['lift'])
        return {'recommendation': 'ship', 'variant': best['variant'], 'reasons': ['primary_better', *(['guardrails_pass'] if guardrails else [])]}
    if analysis['settings']['test'] == 'fixed':
        return {'recommendation': 'no_effect', 'reasons': ['no_significant_difference']}
    return {'recommendation': 'keep_running', 'reasons': ['not_yet_significant']}
