from __future__ import annotations

import csv
import math
import re
from datetime import date, datetime
from dataclasses import dataclass
from io import StringIO


@dataclass(frozen=True)
class Field:
    name: str
    type: str


@dataclass(frozen=True)
class TabularPreview:
    headers: list[str]
    rows: list[list[object]]
    fields: list[Field]
    raw_rows: list[list[object]] | None = None


def default_dimension(preview: TabularPreview) -> TabularPreview:
    if preview.fields and all(field.type in {'number', 'integer'} for field in preview.fields):
        fields = [Field(preview.fields[0].name, 'string'), *preview.fields[1:]]
        originals = preview.raw_rows or preview.rows
        rows = [[None if row[0] is None else str(originals[index][0]), *row[1:]] for index, row in enumerate(preview.rows)]
        return TabularPreview(preview.headers, rows, fields, preview.raw_rows)
    return preview


def _value(raw: str) -> object:
    if raw == "":
        return ""
    if raw.strip().upper() in {'\\N', '[NULL]', 'NULL'}:
        return None
    if raw.strip().endswith('%') and '%' not in raw.strip()[:-1]:
        number = _value(raw.strip()[:-1])
        return number / 100 if type(number) in (int, float) else raw
    if len(raw) >= 10 and raw[4:5] == '-' and raw[7:8] == '-':
        try:
            return datetime.fromisoformat(raw).date() if len(raw) > 10 else date.fromisoformat(raw)
        except ValueError:
            pass
    if len(raw) > 1 and raw[0] == '0' and raw[1].isdigit():
        return raw
    token = raw.replace(',', '') if re.fullmatch(r'[+-]?[1-9][0-9]{0,2}(?:,[0-9]{3})+(?:\.[0-9]+)?', raw.strip()) else raw
    try:
        integer = int(token)
        return integer if abs(integer) <= 9007199254740991 else raw
    except ValueError:
        try:
            number = float(token)
            return number if math.isfinite(number) else raw
        except ValueError:
            return raw


def text_field(name: str) -> bool:
    if 'bucket' in name.lower():
        return True
    name = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', name)
    # Whole words only: "day" / "offset" / "rank" are labels (day 1, offset 7, rank 3), while "days" or "today" are not matched.
    return bool(re.search(r'(?:^|[^a-z])(?:version|ver|offset|day|rank)(?:$|[^a-z])|版本', name, re.IGNORECASE))


def infer_type(value: object, raw: object = None, name: str = '') -> str:
    # Real dates stay dates even in a column called "day".
    if text_field(name) and not isinstance(value, date):
        return 'string'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(raw, str) and any(marker in raw.lower() for marker in ['.', 'e', '%']):
            return 'number'
        return 'integer' if isinstance(value, int) or value.is_integer() else 'number'
    return 'date' if isinstance(value, date) else 'string'


def infer_fields(headers: list[str], rows: list[list[object]], raw_rows: list[list[object]]) -> list[Field]:
    # Each column's type comes from all its values, skipping NULL / empty cells, so a NULL in the first row does not turn a measure into text.
    fields = []
    for index, header in enumerate(headers):
        kinds = {infer_type(row[index], raw[index], header) for row, raw in zip(rows, raw_rows) if row[index] is not None and row[index] != ''}
        if len(kinds) == 1:
            kind = kinds.pop()
        elif kinds:
            kind = 'number' if kinds <= {'integer', 'number'} else 'string'
        else:
            # A column with no values follows the layout: dimensions come first, so after the first measure it is a measure too.
            kind = 'number' if not text_field(header) and any(field.type in {'integer', 'number'} for field in fields) else 'string'
        fields.append(Field(header, kind))
    return fields


def infer_formats(preview: TabularPreview) -> dict:
    formats = {}
    for index, field in enumerate(preview.fields):
        numeric = field.type in {'number', 'integer'}
        sample = preview.raw_rows or preview.rows
        raw = sample[0][index] if sample else None
        percent = numeric and ((isinstance(raw, str) and raw.strip().endswith('%')) or bool(re.search(r'(?:^|[^a-z0-9])(?:retention|share|pct|percent(?:age)?|ratio|rario|rate)(?:$|[^a-z0-9])', field.name, re.IGNORECASE)))
        decimal = numeric and (field.type != 'integer' or percent or 'per' in field.name.lower())
        decimals = 1 if decimal else 0
        formats[field.name] = {'kind': ('decimal' if decimal else 'integer') if numeric else 'text', 'format': 'percent' if percent else 'number', 'decimals': decimals}
        if field.type == 'date':
            formats[field.name]['dateFormat'] = 'MMM d'
    return formats


def parse_delimited(text: str, delimiter: str | None = None, has_header: bool = True) -> TabularPreview:
    if not text.strip():
        raise ValueError("Input is empty")
    header = text.partition("\n")[0]
    delimiter = delimiter or ("\t" if "\t" in header or ',' not in header else ",")
    if len(delimiter) != 1 or delimiter in {'\r', '\n'}:
        raise ValueError('Delimiter must be one non-newline character')
    records = list(csv.reader(StringIO(text), delimiter=delimiter))
    headers = [header.strip() for header in records[0]] if has_header else [f'列 {i + 1}' for i in range(len(records[0]))]
    if any(not header for header in headers) or len(set(headers)) != len(headers):
        raise ValueError("Column names must be non-empty and unique")
    records = records[1:] if has_header else records
    rows = [[_value(value) for value in record] for record in records]
    if not rows:
        raise ValueError('No data rows')
    if any(len(row) != len(headers) for row in rows):
        raise ValueError('Row column count does not match header')
    fields = infer_fields(headers, rows, records)
    for index, field in enumerate(fields):
        if field.type == 'string':
            for row_index, row in enumerate(rows):
                if row[index] is not None:
                    row[index] = records[row_index][index]
    return default_dimension(TabularPreview(headers, rows, fields, records))
