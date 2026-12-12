"""One SQL generator for the three engines: PostgreSQL / Redshift (pushed down through the shared query core) and
DuckDB (local dataset snapshots). Queries return only per-variant sufficient statistics, never unit rows.

No bind parameters: user SQL is embedded as a subquery and may contain '%'. Literals are therefore validated and
escaped here (no NUL or backslash; quotes doubled) and identifiers come only from the dataset's field list.
"""
from dataclasses import dataclass, field
from datetime import datetime
from math import exp, factorial

from fastapi import HTTPException
from ..expressions import compile_expression

SLICE_SEGMENTS = 20
SEGMENT_NULL = '__null__'
SEGMENT_OTHER = '__other__'
SEGMENT_NONE = '__none__'


def event_quantile(definition):
    return definition.get('type') == 'quantile' and (definition.get('quantile') or {}).get('level') == 'event'


def poisson_weight():
    """Inverse Poisson(1) CDF on a deterministic, uniformly distributed hex digest."""
    cumulative = 0.0
    clauses = []
    for k in range(17):
        cumulative += exp(-1) / factorial(k)
        threshold = int(cumulative * 2**48)
        if threshold >= 2**48:
            break
        clauses.append(f"WHEN draw_hash < '{threshold:012x}' THEN {k}")
    return 'CASE WHEN trial = 0 THEN 1 ' + ' '.join(clauses) + f' ELSE {len(clauses)} END'

@dataclass
class Relation:
    sql: str                       # table, (subquery) or read_parquet('path')
    columns: dict[str, str]        # dataset field name -> column name in the relation


@dataclass
class Dialect:
    name: str                      # postgres | redshift | duckdb

    def ordered_values(self, value, order):
        if self.name == 'redshift':
            return f"LISTAGG({value}, ',') WITHIN GROUP (ORDER BY {order})"
        return f"string_agg({value}, ',' ORDER BY {order})"

    @property
    def float_type(self):
        return 'DOUBLE' if self.name == 'duckdb' else 'DOUBLE PRECISION'

    def num(self, expr):
        return f'TRY_CAST({expr} AS DOUBLE)' if self.name == 'duckdb' else f'CAST({expr} AS DOUBLE PRECISION)'

    def text(self, expr):
        return f'CAST({expr} AS VARCHAR(2048))'

    def ts(self, expr):
        if self.name == 'duckdb':
            plain = f'trim(CAST({expr} AS VARCHAR))'
            return (f"COALESCE(TRY_CAST({expr} AS TIMESTAMP), TRY_CAST(regexp_replace({plain}, '^(\\d{{4}})[-/.](\\d{{1,2}})[-/.](\\d{{1,2}}).*$', '\\1-\\2-\\3') AS TIMESTAMP))")
        return f'CAST({expr} AS TIMESTAMP)'

    def add_hours(self, expr, hours: int):
        hours = int(hours)
        if hours == 0:
            return expr
        if self.name == 'redshift':
            return f'DATEADD(hour, {hours}, {expr})'
        return f"({expr} {'+' if hours > 0 else '-'} INTERVAL '{abs(hours)} hours')"

    def percentile(self, expr, q: float):
        q = float(q)
        return f'quantile_cont({expr}, {q!r})' if self.name == 'duckdb' else f'PERCENTILE_CONT({q!r}) WITHIN GROUP (ORDER BY {expr})'


def literal(value) -> str:
    if value is None:
        return 'NULL'
    text = str(value)
    if '\x00' in text or '\\' in text:
        raise HTTPException(422, '筛选值和实验 key 不能包含反斜杠或空字符')
    return "'" + text.replace("'", "''") + "'"


def path_literal(path: str) -> str:
    """DuckDB file path (local engine only): backslashes are literal there, quotes are doubled."""
    if '\x00' in path:
        raise HTTPException(422, '无效的数据文件路径')
    return "'" + path.replace("'", "''") + "'"


def timestamp(value: datetime) -> str:
    return f"TIMESTAMP '{value.strftime('%Y-%m-%d %H:%M:%S')}'"


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class Build:
    dialect: Dialect
    relations: dict[str, Relation]          # source id -> relation
    sources: dict[str, dict]                # source id -> ExperimentSource payload (mapping)
    key: str
    variants: list[str]
    start: datetime
    end: datetime                           # analysis cut-off
    multiple_exposure: str = 'exclude'
    metrics: list[tuple[str, dict]] = field(default_factory=list)   # (metric id, definition)
    slice_field: str | None = None          # assignment-source dimension: results grouped by (variant, segment)
    other: "Build | None" = None          # another experiment key: results grouped by (variant, variant there)
    quantile: dict | None = None            # Single quantile, with optional sparse warehouse ranks
    sample: int = 0                         # unit-level rows (troubleshooting): unit id, variant, exposure time, values
    audience: list[dict] = field(default_factory=list)
    planned_end: datetime | None = None
    baseline_arm: str | None = None         # pool all keys for pre-launch power planning
    aa_salts: int = 0                       # simulated A/A: control units re-split into halves a / b under each salt

    @property
    def segmented(self) -> bool:
        return bool(self.slice_field or self.other)

    def column(self, source_id: str, alias: str, field_name: str) -> str:
        relation = self.relations[source_id]
        if field_name not in relation.columns:
            raise HTTPException(422, f'数据来源缺少字段：{field_name}')
        return f'{alias}.{quote(relation.columns[field_name])}'

    def exposure_prefix(self, extra_columns: str = '', namespace: str = '') -> list[str]:
        d, assignment = self.dialect, self.sources['assignment']
        mapping, source_id = assignment['mapping'], assignment['id']
        unit = d.text(self.column(source_id, 'a', mapping['unit']))
        variant = d.text(self.column(source_id, 'a', mapping['variant']))
        key = d.text(self.column(source_id, 'a', mapping['experiment_key']))
        ts = d.ts(self.column(source_id, 'a', mapping['timestamp']))
        seg = f', {d.text(self.column(source_id, "a", self.slice_field))} AS seg' if self.slice_field else ''
        eligible = f", CASE WHEN {self.condition(source_id, self.audience, 'a')} THEN 1 ELSE 0 END AS eligible" if self.audience else ''
        scope = f'{key} = {literal(self.key)}'
        if self.baseline_arm is not None:
            variant, scope = literal(self.baseline_arm), f'{key} IS NOT NULL AND {variant} IS NOT NULL'
        ctes = [f"{namespace}keyed AS (SELECT {unit} AS unit_id, {variant} AS variant, {ts} AS ts{seg}{eligible}{extra_columns} FROM {self.relations[source_id].sql} a WHERE {scope})"]
        valid = f'ts >= {timestamp(self.start)} AND ts < {timestamp(self.end)} AND unit_id IS NOT NULL AND variant IS NOT NULL'
        if not self.audience and not self.slice_field:
            return ctes + [f'{namespace}exposures AS (SELECT * FROM {namespace}keyed WHERE {valid})']
        # Apply eligibility after selecting the first valid exposure. Later assignments still count towards contamination.
        order = 'ts, variant' + (', eligible' if self.audience else '') + (', CASE WHEN seg IS NULL THEN 0 ELSE 1 END, seg' if self.slice_field else '')
        window = f'PARTITION BY unit_id ORDER BY {order} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW'
        first = [f'FIRST_VALUE({column}) OVER ({window}) AS first_{column}' for column, enabled in
                 [('eligible', self.audience), ('seg', self.slice_field)] if enabled]
        ctes.append(f'{namespace}initial AS (SELECT *, {", ".join(first)} FROM {namespace}keyed WHERE {valid})')
        where = ' WHERE first_eligible = 1' if self.audience else ''
        return ctes + [f'{namespace}exposures AS (SELECT * FROM {namespace}initial{where})']

    def unit_ctes(self, namespace: str = '') -> list[str]:
        variants = ', '.join(literal(value) for value in self.variants)
        seg_min = ', MIN(first_seg) AS seg' if self.slice_field else ''
        seg_u = ', u.seg' if self.slice_field else ''
        ctes = self.exposure_prefix(namespace=namespace)
        ctes.append(f'{namespace}units_all AS (SELECT unit_id, MIN(ts) AS exposed_at, MIN(variant) AS v_min, MAX(variant) AS v_max{seg_min} FROM {namespace}exposures GROUP BY unit_id)')
        if self.multiple_exposure == 'first':
            ctes.append(f'{namespace}first_variant AS (SELECT e.unit_id, MIN(e.variant) AS variant FROM {namespace}exposures e JOIN {namespace}units_all u ON e.unit_id = u.unit_id AND e.ts = u.exposed_at GROUP BY e.unit_id)')
            ctes.append(f'{namespace}units AS (SELECT u.unit_id, f.variant, u.exposed_at{seg_u} FROM {namespace}units_all u JOIN {namespace}first_variant f ON f.unit_id = u.unit_id WHERE f.variant IN ({variants}))')
        else:
            ctes.append(f'{namespace}units AS (SELECT unit_id, v_min AS variant, exposed_at{", seg" if self.slice_field else ""} FROM {namespace}units_all WHERE v_min = v_max AND v_min IN ({variants}))')
        return ctes

    def prefix(self) -> list[str]:
        ctes = self.unit_ctes()
        if self.other:
            # Both audiences and both multiple-exposure rules apply independently.
            ctes[-1] = ctes[-1].replace('units AS (', 'units_base AS (', 1)
            ctes.extend(self.other.unit_ctes('other_'))
            ctes.append(f"units AS (SELECT b.unit_id, b.variant, b.exposed_at, COALESCE(o.variant, {literal(SEGMENT_NONE)}) AS seg FROM units_base b LEFT JOIN other_units o ON o.unit_id = b.unit_id)")
        if self.aa_salts:
            ctes[-1] = ctes[-1].replace('units AS (', 'units_base AS (', 1)
            control = self.variants[0]
            ctes.append(f'units AS (SELECT * FROM units_base WHERE variant = {literal(control)})')
            ctes.append('salts AS (' + ' UNION ALL '.join(f'SELECT {number} AS salt' for number in range(1, self.aa_salts + 1)) + ')')
        if self.segmented:
            # Only the most common segments are reported separately; the rest are summed as "other" (statistics are additive).
            ctes.append(f'top_seg AS (SELECT seg FROM units WHERE seg IS NOT NULL GROUP BY seg ORDER BY COUNT(*) DESC, seg LIMIT {SLICE_SEGMENTS})')
        return ctes

    def health_sql(self) -> str:
        f, variants = self.dialect.float_type, ', '.join(literal(value) for value in self.variants)
        selects = [
            f"SELECT CAST('units' AS VARCHAR(32)) AS kind, variant AS label, CAST(NULL AS VARCHAR(32)) AS day, CAST(COUNT(*) AS {f}) AS value FROM units GROUP BY variant",
            f"SELECT CAST('unknown' AS VARCHAR(32)), v_min, CAST(NULL AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM units_all WHERE v_min = v_max AND v_min NOT IN ({variants}) GROUP BY v_min",
            f"SELECT CAST('multi' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(NULL AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM units_all WHERE v_min <> v_max",
            f"SELECT CAST('all' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(NULL AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM units_all",
            f"SELECT CAST('daily' AS VARCHAR(32)), variant, CAST(CAST(exposed_at AS DATE) AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM units GROUP BY variant, CAST(exposed_at AS DATE)",
            f"SELECT CAST('before_start' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(NULL AS VARCHAR(32)), CAST(COUNT(DISTINCT unit_id) AS {f}) FROM keyed WHERE ts < {timestamp(self.start)}",
            f"SELECT CAST('max_ts' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(MAX(ts) AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM keyed",
            f"SELECT CAST('null_rows' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(NULL AS VARCHAR(32)), CAST(COUNT(*) AS {f}) FROM keyed WHERE unit_id IS NULL OR variant IS NULL OR ts IS NULL",
        ]
        if self.planned_end and self.end >= self.planned_end:
            selects.append(f"SELECT CAST('after_end' AS VARCHAR(32)), CAST(NULL AS VARCHAR(2048)), CAST(NULL AS VARCHAR(32)), CAST(COUNT(DISTINCT unit_id) AS {f}) FROM keyed WHERE ts >= {timestamp(self.planned_end)}")
        return 'WITH ' + ',\n'.join(self.prefix()) + '\n' + '\nUNION ALL\n'.join(selects)

    def condition(self, source_id: str, filters: list[dict], alias="f") -> str:
        d, parts = self.dialect, []
        for item in filters or []:
            column = d.text(self.column(source_id, alias, item['column']))
            values = [value for value in item.get('values', []) if value is not None]
            has_null = any(value is None for value in item.get('values', []))
            listed = f"{column} IN ({', '.join(literal(value) for value in values)})" if values else 'FALSE'
            if item.get('op') == 'not_in':
                parts.append(f'(({column} IS NULL OR NOT {listed}))' if not has_null else f'({column} IS NOT NULL AND NOT {listed})')
            else:
                parts.append(f'({listed} OR {column} IS NULL)' if has_null else listed)
        return ' AND '.join(parts) or 'TRUE'

    def aggregate(self, source_id: str, part: dict, window: str, filters: list[dict]) -> str:
        d = self.dialect
        condition = f'{window} AND {self.condition(source_id, filters)}'
        method, column = part.get('aggregation', 'sum'), part.get('column')
        if part.get('expression') and method in {'sum', 'min', 'max'}:
            value = compile_expression(part['expression'], set(self.relations[source_id].columns),
                                       resolve=lambda name: d.num(self.column(source_id, 'f', name)))
            return f'{method.upper()}(CASE WHEN {condition} THEN {value} END)'
        if method == 'count' or not column:
            present = f' AND {self.column(source_id, "f", column)} IS NOT NULL' if column else ''
            return f'COUNT(CASE WHEN {condition}{present} THEN 1 END)'
        if method == 'count_distinct':
            return f'COUNT(DISTINCT CASE WHEN {condition} THEN {d.text(self.column(source_id, "f", column))} END)'
        value = d.num(self.column(source_id, 'f', column))
        return f'{method.upper()}(CASE WHEN {condition} THEN {value} END)'

    def event_quantile_sql(self, definition):
        """Sample clusters, not individual events. Only quantiles and coverage leave the engine."""
        d = self.dialect
        source = definition['fact_source_id']
        mapping = self.sources[source]['mapping']
        unit = d.text(self.column(source, 'f', mapping['unit']))
        ts = d.ts(self.column(source, 'f', mapping['timestamp']))
        part = definition['value']
        if part.get('expression'):
            value = compile_expression(part['expression'], set(self.relations[source].columns),
                                       resolve=lambda name: d.num(self.column(source, 'f', name)))
        else:
            value = d.num(self.column(source, 'f', part['column']))
        window = definition.get('window') or {}
        delay, length = int(window.get('delay_hours') or 0), window.get('length_hours')
        condition = f'{ts} >= {d.add_hours("u.exposed_at", delay)} AND {ts} < {timestamp(self.end)}'
        if length:
            condition += f' AND {ts} < {d.add_hours("u.exposed_at", delay + int(length))}'
        ctes = self.prefix()
        variant, seg, join = 'u.variant', "CAST('all' AS VARCHAR(8))", ''
        if self.segmented:
            join = 'LEFT JOIN top_seg t ON t.seg = u.seg'
            seg = f"CASE WHEN u.seg IS NULL THEN {literal(SEGMENT_NULL)} WHEN t.seg IS NULL THEN {literal(SEGMENT_OTHER)} ELSE u.seg END"
        if self.aa_salts:
            join = 'CROSS JOIN salts s'
            seg = 'CAST(s.salt AS VARCHAR(8))'
            variant = "CASE WHEN substr(md5(CAST(u.unit_id AS VARCHAR(2048)) || '#' || CAST(s.salt AS VARCHAR(8))), 1, 1) IN ('0','1','2','3','4','5','6','7') THEN 'a' ELSE 'b' END"
        ctes.append(f"""event_arms AS (
SELECT u.unit_id, u.exposed_at, {seg} AS seg, {variant} AS variant FROM units u {join})""")
        ctes.append(f"""event_values AS (
SELECT u.seg, u.variant, u.unit_id, CASE WHEN {ts} IS NOT NULL THEN {value} END AS y, {ts} AS event_ts
FROM event_arms u LEFT JOIN {self.relations[source].sql} f
ON {unit} = u.unit_id AND {condition} AND {self.condition(source, definition.get('filters'))})""")
        return self.bootstrap_sql(ctes, definition['quantile']['q'])

    def bootstrap_sql(self, ctes, q, unit_level=False):
        d = self.dialect
        covered = 'event_ts' if unit_level else 'y'
        ctes.append(f"""coverage AS (
SELECT seg, variant, COUNT(DISTINCT unit_id) AS units,
       COUNT(DISTINCT CASE WHEN {covered} IS NOT NULL THEN unit_id END) AS matched,
       COUNT(y) AS events, MAX(event_ts) AS latest FROM event_values GROUP BY seg, variant)""")
        ctes.append("digits AS (" + " UNION ALL ".join(f"SELECT {i} AS digit" for i in range(10)) + ")")
        ctes.append("""trials AS (SELECT 0 AS trial UNION ALL SELECT 1 + a.digit + 10*b.digit + 100*c.digit
FROM digits a CROSS JOIN digits b CROSS JOIN digits c)""")
        ctes.append("""frequencies AS (SELECT seg, variant, unit_id, y, COUNT(*) AS freq
FROM event_values WHERE y IS NOT NULL GROUP BY seg, variant, unit_id, y)""")
        ctes.append("""draws AS (SELECT seg, variant, y, freq, trial,
substr(md5(unit_id || ':bootstrap:' || CAST(trial AS VARCHAR(8))), 1, 12) AS draw_hash
FROM frequencies CROSS JOIN trials)""")
        ctes.append(f"""weights AS (SELECT seg, variant, trial, y, SUM(freq * ({poisson_weight()})) AS w
FROM draws GROUP BY seg, variant, trial, y)""")
        q = float(q)
        ctes.append(f"""ranked_events AS (SELECT seg, variant, trial, y, w,
SUM(w) OVER (PARTITION BY seg, variant, trial ORDER BY y ROWS UNBOUNDED PRECEDING) AS upper_rank,
(SUM(w) OVER (PARTITION BY seg, variant, trial) - 1) * CAST({q!r} AS {d.float_type}) AS pos
FROM weights WHERE w > 0)""")
        ctes.append("""estimates AS (SELECT seg, variant, trial,
MAX(CASE WHEN upper_rank - w <= FLOOR(pos) AND upper_rank > FLOOR(pos) THEN y END) * (1 - MAX(pos - FLOOR(pos))) +
MAX(CASE WHEN upper_rank - w <= CEIL(pos) AND upper_rank > CEIL(pos) THEN y END) * MAX(pos - FLOOR(pos)) AS estimate
FROM ranked_events GROUP BY seg, variant, trial)""")
        if d.name != 'duckdb':
            trials = d.ordered_values("CAST(e.trial AS VARCHAR(4)) || ':' || CAST(e.estimate AS VARCHAR(32))", 'e.trial')
            return 'WITH ' + ',\n'.join(ctes) + f"""
SELECT c.seg, c.variant, c.units, c.matched, c.events, c.latest, {trials} AS draws_packed
FROM coverage c LEFT JOIN estimates e ON c.seg = e.seg AND c.variant = e.variant
GROUP BY c.seg, c.variant, c.units, c.matched, c.events, c.latest
ORDER BY c.seg, c.variant"""
        return 'WITH ' + ',\n'.join(ctes) + """
SELECT c.seg, c.variant, c.units, c.matched, c.events, c.latest, e.trial, e.estimate
FROM coverage c LEFT JOIN estimates e ON c.seg = e.seg AND c.variant = e.variant
ORDER BY c.seg, c.variant, e.trial"""

    def metrics_sql(self) -> tuple[str, dict]:
        """Returns the SQL and, per metric, the output column names."""
        d, f = self.dialect, self.dialect.float_type
        facts: dict[str, list[tuple[str, str]]] = {}      # fact source id -> [(component alias, aggregate)]
        lowest: dict[str, int] = {}
        per_metric = []
        def add(source_id, alias, aggregate, offset):
            facts.setdefault(source_id, []).append((alias, aggregate))
            lowest[source_id] = min(lowest.get(source_id, offset), offset)
        def fts(source_id):
            return d.ts(self.column(source_id, 'f', self.sources[source_id]['mapping']['timestamp']))
        for index, (metric_id, definition) in enumerate(self.metrics):
            kind = definition.get('type', 'mean')
            source_id = definition['fact_source_id']
            window_spec = definition.get('window') or {}
            delay = int(window_spec.get('delay_hours') or 0)
            length = window_spec.get('length_hours')
            ts = fts(source_id)
            if kind == 'retention':
                retention = definition.get('retention') or {}
                day_from, day_to = int(retention.get('day_from', 1)), int(retention.get('day_to', retention.get('day_from', 1)))
                window = f'{ts} >= {d.add_hours("u.exposed_at", 24 * day_from)} AND {ts} < {d.add_hours("u.exposed_at", 24 * (day_to + 1))}'
                add(source_id, f'c{index}_y', f'MAX(CASE WHEN {window} AND {self.condition(source_id, definition.get("filters"))} THEN 1 ELSE 0 END)', 24 * day_from)
                y = f'CASE WHEN {d.add_hours("u.exposed_at", 24 * (day_to + 1))} <= {timestamp(self.end)} THEN COALESCE(s{source_id_index(facts, source_id)}.c{index}_y, 0) END'
                per_metric.append({'id': metric_id, 'index': index, 'y': y, 'x': None, 'cap': None, 'pre': None})
                continue
            window = f'{ts} >= {d.add_hours("u.exposed_at", delay)}' + (f' AND {ts} < {d.add_hours("u.exposed_at", delay + int(length))}' if length else '')
            value = definition.get('value') or {}
            part = value if kind != 'proportion' or value.get('aggregation') == 'count_distinct' else {'aggregation': 'count', 'column': value.get('column')}
            add(source_id, f'c{index}_y', self.aggregate(source_id, part, window, definition.get('filters')), delay)
            y_source = f's{source_id_index(facts, source_id)}.c{index}_y'
            x = None
            pre_pair = None
            if kind == 'ratio':
                denominator = definition.get('denominator') or {}
                denominator_source = denominator.get('fact_source_id') or source_id
                denominator_window = f'{fts(denominator_source)} >= {d.add_hours("u.exposed_at", delay)}' + (f' AND {fts(denominator_source)} < {d.add_hours("u.exposed_at", delay + int(length))}' if length else '')
                add(denominator_source, f'c{index}_x', self.aggregate(denominator_source, denominator, denominator_window, denominator.get('filters')), delay)
                x = f'COALESCE(s{source_id_index(facts, denominator_source)}.c{index}_x, 0)'
                if (definition.get('cuped') or {}).get('enabled'):
                    # Ratio CUPED: the pre-exposure numerator and denominator of the same unit (linearised in stats.py).
                    pre = int((definition.get('cuped') or {}).get('pre_days') or 14)
                    add(source_id, f'c{index}_pa', self.aggregate(source_id, part, f'{ts} >= {d.add_hours("u.exposed_at", -24 * pre)} AND {ts} < u.exposed_at', definition.get('filters')), -24 * pre)
                    denominator_ts = fts(denominator_source)
                    add(denominator_source, f'c{index}_pb', self.aggregate(denominator_source, denominator, f'{denominator_ts} >= {d.add_hours("u.exposed_at", -24 * pre)} AND {denominator_ts} < u.exposed_at', denominator.get('filters')), -24 * pre)
                    pre_pair = (f'COALESCE(s{source_id_index(facts, source_id)}.c{index}_pa, 0)', f'COALESCE(s{source_id_index(facts, denominator_source)}.c{index}_pb, 0)')
            elif (definition.get('cuped') or {}).get('enabled'):
                pre = int((definition.get('cuped') or {}).get('pre_days') or 14)
                covariate = definition.get('covariate')
                pre_source = covariate['fact_source_id'] if covariate else source_id
                pre_ts = fts(pre_source)
                pre_window = f'{pre_ts} >= {d.add_hours("u.exposed_at", -24 * pre)} AND {pre_ts} < u.exposed_at'
                pre_part = covariate['value'] if covariate else part
                add(pre_source, f'c{index}_x', self.aggregate(pre_source, pre_part, pre_window, (covariate or definition).get('filters')), -24 * pre)
                pre_value = f's{source_id_index(facts, pre_source)}.c{index}_x'
                x = f'CASE WHEN COALESCE({pre_value}, 0) >= {int((definition.get("proportion") or {}).get("min_count") or 1)} THEN 1 ELSE 0 END' if kind == 'proportion' and not covariate else f'COALESCE({pre_value}, 0)'
            if kind == 'proportion':
                y = f'CASE WHEN COALESCE({y_source}, 0) >= {int((definition.get("proportion") or {}).get("min_count") or 1)} THEN 1 ELSE 0 END'
            else:
                y = f'COALESCE({y_source}, 0)'
            winsorize = definition.get('winsorize') or {}
            cap = None
            if kind in {'mean', 'ratio'} and winsorize.get('mode') in {'fixed', 'percentile'} and winsorize.get('upper') is not None:
                cap = {'mode': winsorize['mode'], 'upper': float(winsorize['upper']), 'ignore_zeros': winsorize.get('ignore_zeros', True)}
            per_metric.append({'id': metric_id, 'index': index, 'y': y, 'x': x, 'cap': cap, 'pre': pre_pair})
        ctes = self.prefix()
        source_order = list(facts)
        for position, source_id in enumerate(source_order):
            mapping = self.sources[source_id]['mapping']
            unit = d.text(self.column(source_id, 'f', mapping['unit']))
            ts = fts(source_id)
            aggregates = ', '.join(f'{aggregate} AS {alias}' for alias, aggregate in facts[source_id])
            ctes.append(f's{position} AS (SELECT u.unit_id, {aggregates}, MAX({ts}) AS max_ts FROM units u JOIN {self.relations[source_id].sql} f '
                        f'ON {unit} = u.unit_id AND {ts} >= {d.add_hours("u.exposed_at", lowest[source_id])} AND {ts} < {timestamp(self.end)} GROUP BY u.unit_id)')
        joins = ' '.join(f'LEFT JOIN s{position} ON s{position}.unit_id = u.unit_id' for position in range(len(source_order)))
        columns = []
        if self.aa_salts or self.sample or self.quantile and self.quantile.get('cluster'):
            columns.append('u.unit_id')
        if self.sample:
            columns.append('u.exposed_at')
        if self.segmented:
            joins += ' LEFT JOIN top_seg t ON t.seg = u.seg'
            columns.append(f"CASE WHEN u.seg IS NULL THEN {literal(SEGMENT_NULL)} WHEN t.seg IS NULL THEN {literal(SEGMENT_OTHER)} ELSE u.seg END AS seg")
        for item in per_metric:
            columns.append(f'CAST({item["y"]} AS {f}) AS y{item["index"]}')
            if item['x']:
                columns.append(f'CAST({item["x"]} AS {f}) AS x{item["index"]}')
            if item['pre']:
                columns += [f'CAST({item["pre"][0]} AS {f}) AS a{item["index"]}', f'CAST({item["pre"][1]} AS {f}) AS b{item["index"]}']
        columns += [f's{position}.max_ts AS fmax{position}' for position in range(len(source_order))]
        ctes.append(f'unit_values AS (SELECT u.variant, {", ".join(columns)} FROM units u {joins})')
        caps = []
        for item in per_metric:
            cap = item['cap']
            if cap and cap['mode'] == 'percentile':
                i = item['index']
                where = f' WHERE y{i} <> 0' if cap['ignore_zeros'] else ''
                ctes.append(f'cap{i} AS (SELECT {d.percentile("y" + str(i), cap["upper"])} AS value FROM unit_values{where})')
                caps.append(i)
        final_columns = ['v.variant'] + (['v.seg'] if self.segmented else [])
        if self.aa_salts:
            half = "substr(md5(CAST(v.unit_id AS VARCHAR(2048)) || '#' || CAST(s.salt AS VARCHAR(8))), 1, 1) IN ('0', '1', '2', '3', '4', '5', '6', '7')"
            final_columns = [f"CASE WHEN {half} THEN 'a' ELSE 'b' END AS variant", 'CAST(s.salt AS VARCHAR(8)) AS seg']
        for item in per_metric:
            y = f'v.y{item["index"]}'
            cap = item['cap']
            if cap and cap['mode'] == 'percentile':
                limit = f'cap{item["index"]}.value'
                final_columns.append(f'CASE WHEN {limit} IS NOT NULL AND {y} > {limit} THEN {limit} ELSE {y} END AS y{item["index"]}')
                final_columns.append(f'{limit} AS cap{item["index"]}')
            elif cap:
                final_columns.append(f'CASE WHEN {y} > {cap["upper"]!r} THEN {cap["upper"]!r} ELSE {y} END AS y{item["index"]}')
                final_columns.append(f'CAST({cap["upper"]!r} AS {f}) AS cap{item["index"]}')
            else:
                final_columns.append(f'{y} AS y{item["index"]}')
            if item['x']:
                final_columns.append(f'v.x{item["index"]} AS x{item["index"]}')
            if item['pre']:
                final_columns += [f'v.a{item["index"]} AS a{item["index"]}', f'v.b{item["index"]} AS b{item["index"]}']
        final_columns += [f'v.fmax{position} AS fmax{position}' for position in range(len(source_order))]
        cluster = self.quantile and self.quantile.get('cluster')
        if cluster:
            final_columns.append('v.unit_id')
        if self.sample:
            final_columns += ['v.unit_id', 'v.exposed_at']
        cross = ''.join(f' CROSS JOIN cap{index}' for index in caps) + (' CROSS JOIN salts s' if self.aa_salts else '')
        ctes.append(f'final AS (SELECT {", ".join(final_columns)} FROM unit_values v{cross})')
        if self.sample:
            columns_out = ['unit_id', 'variant', 'CAST(exposed_at AS VARCHAR(32)) AS exposed_at'] + [f'y{item["index"]} AS m{item["index"]}' for item in per_metric]
            sql = 'WITH ' + ',\n'.join(ctes) + f'\nSELECT {", ".join(columns_out)} FROM final ORDER BY unit_id LIMIT {int(self.sample)}'
            return sql, {'metrics': [{'id': item['id'], 'columns': {'value': f'm{item["index"]}'}} for item in per_metric], 'fact_sources': source_order}
        if self.quantile:
            if cluster:
                seg = 'seg' if self.segmented else "CAST('all' AS VARCHAR(8))"
                ctes.append(f'event_values AS (SELECT {seg} AS seg, variant, unit_id, y0 AS y, fmax0 AS event_ts FROM final)')
                return self.bootstrap_sql(ctes, self.quantile['q'], True), {}
            group = 'seg, variant' if self.segmented or self.aa_salts else 'variant'
            layout = {'fact_sources': source_order}
            prefix = 'WITH ' + ',\n'.join(ctes)
            if d.name == 'duckdb':
                return prefix + f"""
SELECT {group}, y0, COUNT(*) AS freq,
       CAST(SUM(COUNT(y0)) OVER (PARTITION BY {group}) AS BIGINT) AS n,
       COUNT(fmax0) AS matched, MAX(fmax0) AS latest
FROM final GROUP BY {group}, y0 ORDER BY {group}, y0""", layout
            if 'positions' not in self.quantile:
                return prefix + f' SELECT {group}, COUNT(*) AS n FROM final GROUP BY {group} ORDER BY {group}', layout
            # Select only requested order statistics. Keep rank 1 to detect groups
            # appearing or changing size between planning and retrieval.
            filters = ['rn = 1']
            for index, requested in enumerate(self.quantile['positions'], 1):
                indexes = ','.join(str(int(rank) + 1) for rank in sorted(requested))
                filters.append(f'(arm_id = {index} AND rn IN ({indexes}))')
            return prefix + f""", ranked_quantiles AS (
SELECT {group}, y0, DENSE_RANK() OVER (ORDER BY {group}) AS arm_id,
       ROW_NUMBER() OVER (PARTITION BY {group} ORDER BY y0) AS rn,
       COUNT(*) OVER (PARTITION BY {group}) AS n,
       COUNT(fmax0) OVER (PARTITION BY {group}) AS matched,
       MAX(fmax0) OVER (PARTITION BY {group}) AS latest FROM final)
SELECT {group}, {self.dialect.ordered_values('CAST(y0 AS VARCHAR(32))', 'rn')}, MAX(n), MAX(matched), MAX(latest)
FROM ranked_quantiles WHERE {" OR ".join(filters)} GROUP BY {group} ORDER BY {group}""", layout
        outputs = ['variant', f'CAST(COUNT(*) AS {f}) AS units'] + (['seg'] if self.segmented or self.aa_salts else [])
        layout = []
        for item in per_metric:
            i = item['index']
            names = {'n': f'm{i}_n', 'sy': f'm{i}_sy', 'syy': f'm{i}_syy'}
            outputs += [f'CAST(COUNT(y{i}) AS {f}) AS m{i}_n', f'SUM(y{i}) AS m{i}_sy', f'SUM(y{i} * y{i}) AS m{i}_syy']
            if item['x']:
                outputs += [f'SUM(CASE WHEN y{i} IS NOT NULL THEN x{i} END) AS m{i}_sx', f'SUM(CASE WHEN y{i} IS NOT NULL THEN x{i} * x{i} END) AS m{i}_sxx', f'SUM(x{i} * y{i}) AS m{i}_sxy']
                names.update({'sx': f'm{i}_sx', 'sxx': f'm{i}_sxx', 'sxy': f'm{i}_sxy'})
            if item['pre']:
                # Ratio CUPED moments: Σ of a, b and of every product among y, x, a, b not already above.
                for name, expression in (('sa', f'a{i}'), ('sb', f'b{i}'), ('saa', f'a{i} * a{i}'), ('sbb', f'b{i} * b{i}'), ('sab', f'a{i} * b{i}'),
                                         ('sya', f'y{i} * a{i}'), ('syb', f'y{i} * b{i}'), ('sxa', f'x{i} * a{i}'), ('sxb', f'x{i} * b{i}')):
                    outputs.append(f'SUM({expression}) AS m{i}_{name}')
                    names[name] = f'm{i}_{name}'
            if item['cap']:
                outputs.append(f'MAX(cap{i}) AS m{i}_cap')
                names['cap'] = f'm{i}_cap'
            layout.append({'id': item['id'], 'columns': names})
        if not self.segmented and not self.aa_salts:
            outputs += [f'CAST(COUNT(fmax{position}) AS {f}) AS matched{position}' for position in range(len(source_order))]
        outputs += [f'CAST(MAX(fmax{position}) AS VARCHAR(32)) AS fmax{position}' for position in range(len(source_order))]
        sql = 'WITH ' + ',\n'.join(ctes) + f'\nSELECT {", ".join(outputs)} FROM final GROUP BY variant{", seg" if self.segmented or self.aa_salts else ""}'
        return sql, {'metrics': layout, 'fact_sources': source_order}

    def exposure_days_sql(self, days: int) -> tuple[str, dict]:
        """Lift by day since exposure (novelty / learning effects): for day k the metric counts only the events in
        [exposure + k days, exposure + k + 1 days), over the units whose day k has fully elapsed. Mean and proportion
        metrics; fixed caps apply, percentile caps do not (they would need a percentile per day)."""
        d, f = self.dialect, self.dialect.float_type
        facts: dict[str, list[tuple[str, str]]] = {}
        items = []
        for index, (metric_id, definition) in enumerate(self.metrics):
            kind = definition.get('type', 'mean')
            if kind not in {'mean', 'proportion'}:
                continue
            source_id = definition['fact_source_id']
            ts = d.ts(self.column(source_id, 'f', self.sources[source_id]['mapping']['timestamp']))
            value = definition.get('value') or {}
            part = value if kind != 'proportion' or value.get('aggregation') == 'count_distinct' else {'aggregation': 'count', 'column': value.get('column')}
            for day in range(days):
                window = f'{ts} >= {d.add_hours("u.exposed_at", 24 * day)} AND {ts} < {d.add_hours("u.exposed_at", 24 * day + 24)}'
                facts.setdefault(source_id, []).append((f'c{index}_d{day}', self.aggregate(source_id, part, window, definition.get('filters'))))
            winsorize = definition.get('winsorize') or {}
            cap = float(winsorize['upper']) if kind == 'mean' and winsorize.get('mode') == 'fixed' and winsorize.get('upper') is not None else None
            items.append({'id': metric_id, 'index': index, 'kind': kind, 'source': source_id, 'cap': cap,
                          'min_count': int((definition.get('proportion') or {}).get('min_count') or 1)})
        if not items:
            raise HTTPException(422, '按曝光后天数只支持均值和比例指标')
        ctes = self.prefix()
        order = list(facts)
        for position, source_id in enumerate(order):
            mapping = self.sources[source_id]['mapping']
            unit = d.text(self.column(source_id, 'f', mapping['unit']))
            ts = d.ts(self.column(source_id, 'f', mapping['timestamp']))
            aggregates = ', '.join(f'{aggregate} AS {alias}' for alias, aggregate in facts[source_id])
            ctes.append(f's{position} AS (SELECT u.unit_id, {aggregates} FROM units u JOIN {self.relations[source_id].sql} f '
                        f'ON {unit} = u.unit_id AND {ts} >= u.exposed_at AND {ts} < {d.add_hours("u.exposed_at", 24 * days)} AND {ts} < {timestamp(self.end)} GROUP BY u.unit_id)')
        joins = ' '.join(f'LEFT JOIN s{position} ON s{position}.unit_id = u.unit_id' for position in range(len(order)))
        columns, outputs, layout = [], ['variant'], []
        for item in items:
            i, source = item['index'], f's{order.index(item["source"])}'
            entry = {'id': item['id'], 'days': []}
            for day in range(days):
                raw = f'COALESCE({source}.c{i}_d{day}, 0)'
                y = f'CASE WHEN {raw} >= {item["min_count"]} THEN 1 ELSE 0 END' if item['kind'] == 'proportion' else (
                    f'CASE WHEN {raw} > {item["cap"]!r} THEN {item["cap"]!r} ELSE {raw} END' if item['cap'] is not None else raw)
                columns.append(f'CAST(CASE WHEN {d.add_hours("u.exposed_at", 24 * day + 24)} <= {timestamp(self.end)} THEN {y} END AS {f}) AS y{i}_{day}')
                outputs += [f'CAST(COUNT(y{i}_{day}) AS {f}) AS m{i}_{day}_n', f'SUM(y{i}_{day}) AS m{i}_{day}_sy', f'SUM(y{i}_{day} * y{i}_{day}) AS m{i}_{day}_syy']
                entry['days'].append({'n': f'm{i}_{day}_n', 'sy': f'm{i}_{day}_sy', 'syy': f'm{i}_{day}_syy'})
            layout.append(entry)
        ctes.append(f'unit_values AS (SELECT u.variant, {", ".join(columns)} FROM units u {joins})')
        return 'WITH ' + ',\n'.join(ctes) + f'\nSELECT {", ".join(outputs)} FROM unit_values GROUP BY variant', {'metrics': layout}


def source_id_index(facts: dict, source_id: str) -> int:
    """Position of a fact source's CTE (s0, s1 …), in first-use order."""
    return list(facts).index(source_id)
