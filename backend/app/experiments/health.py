"""Trustworthiness checks run with every result. Severity: info / warn / critical; any critical blocks the
recommendation (the interface shows the result as not trustworthy)."""
from datetime import datetime, timedelta

from .stats import NORMAL, srm_test

SRM_P = 0.001


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace('T', ' ')[:19])
    except ValueError:
        return None


def daily_ratios(rows, expected):
    total = sum(expected.values())
    if not total:
        return []
    weights = {key: n / total for key, n in expected.items()}
    days = {}
    for row in rows:
        days.setdefault(row['day'], {})[row['variant']] = row['n']
    return [{'day': day, 'observed': observed, **srm_test(observed, weights)}
            for day, observed in sorted(days.items())]


def checks(design: dict, raw_health: dict, analysis: dict, raw_stats: dict, as_of: datetime, running: bool) -> list[dict]:
    result = []
    weights = {item['key']: float(item.get('weight') or 0) for item in design.get('variants', [])}
    total_weight = sum(weights.values()) or 1
    weights = {key: value / total_weight for key, value in weights.items()}
    units = raw_health.get('units', {})
    total = sum(units.get(key, 0) for key in weights)
    srm = srm_test(units, weights)
    if total == 0:
        result.append({'code': 'no_units', 'severity': 'critical', 'value': 0})
    else:
        result.append({'code': 'srm', 'severity': 'critical' if srm['p_value'] < SRM_P else 'ok', 'value': srm['p_value'], 'threshold': SRM_P,
                       'detail': {'observed': {key: units.get(key, 0) for key in weights}, 'expected': {key: total * weight for key, weight in weights.items()}}})
        # First day whose own split is off (where the imbalance started).
        for daily in daily_ratios(raw_health.get('daily', []), weights):
            if daily['total'] >= 100 and daily['p_value'] < SRM_P:
                result.append({'code': 'daily_srm', 'severity': 'info', 'value': daily['p_value'], 'detail': {'day': daily['day']}})
                break
    all_units = raw_health.get('all', 0) or 0
    multi = raw_health.get('multi', 0) or 0
    if all_units:
        rate = multi / all_units
        policy = design.get('stats', {}).get('multiple_exposure', 'exclude')
        result.append({'code': 'multiple_exposure', 'severity': 'critical' if rate > 0.05 else 'warn' if rate > 0.01 else 'ok', 'value': rate,
                       'threshold': 0.01, 'detail': {'units': multi, 'policy': policy}})
    audit = raw_health.get('assignment')
    if audit and audit['count']:
        rate = audit['errors'] / audit['count']
        result.append({'code': 'assignment_mismatch', 'severity': 'critical' if rate > 0.001 else 'ok',
                       'value': rate, 'threshold': 0.001, 'detail': audit})
    unknown = raw_health.get('unknown', {})
    if unknown:
        result.append({'code': 'unknown_variants', 'severity': 'warn', 'value': sum(unknown.values()), 'detail': {'variants': unknown}})
    before = raw_health.get('before_start', 0) or 0
    if before:
        result.append({'code': 'before_start', 'severity': 'warn' if all_units and before / all_units > 0.01 else 'info', 'value': before})
    if raw_health.get('after_end'):
        result.append({'code': 'after_end', 'severity': 'warn', 'value': raw_health['after_end']})
    for source, matched in (raw_stats.get('matched') or {}).items():
        if total and matched < total * 0.1:
            result.append({'code': 'unmatched', 'severity': 'warn', 'value': 1 - matched / total,
                           'threshold': 0.9, 'detail': {'source': source}})
    # Exposure rows of this key whose unit, variant or time is empty or unreadable (e.g. a timestamp format the engine
    # cannot parse): they never reach the analysis.
    keyed, empty = raw_health.get('keyed', 0) or 0, raw_health.get('null_rows', 0) or 0
    if keyed and empty:
        rate = empty / keyed
        result.append({'code': 'null_rows', 'severity': 'critical' if rate > 0.2 else 'warn' if rate > 0.01 else 'info', 'value': rate, 'threshold': 0.01, 'detail': {'rows': empty}})
    stale_before = as_of - timedelta(days=1)
    latest = parse_time(raw_health.get('max_ts'))
    if running and latest and latest < stale_before:
        result.append({'code': 'stale_assignment', 'severity': 'warn', 'value': raw_health.get('max_ts')})
    for source, value in (raw_stats.get('fact_max_ts') or {}).items():
        moment = parse_time(value)
        if running and moment and moment < stale_before:
            result.append({'code': 'stale_facts', 'severity': 'warn', 'value': value, 'detail': {'source': source}})
    # CUPED covariate differs between variants before exposure: randomisation or exposure logging may be broken.
    for item in analysis.get('comparisons', []):
        control, treatment = item.get('control') or {}, item.get('treatment') or {}
        if 'pre_mean' in control and 'pre_mean' in treatment and control.get('pre_variance', 0) + treatment.get('pre_variance', 0) > 0:
            z = (treatment['pre_mean'] - control['pre_mean']) / (control['pre_variance'] + treatment['pre_variance']) ** 0.5
            p = 2 * (1 - NORMAL.cdf(abs(z)))
            if p < SRM_P:
                result.append({'code': 'pre_period_bias', 'severity': 'warn', 'value': p, 'detail': {'metric': item['metric'], 'variant': item['variant']}})
    planned = analysis.get('planned_units')
    if analysis.get('settings', {}).get('test') == 'fixed' and planned and total < planned:
        result.append({'code': 'underpowered', 'severity': 'info', 'value': total, 'threshold': planned})
    return result
