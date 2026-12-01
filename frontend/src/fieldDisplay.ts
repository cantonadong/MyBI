import { getChartLocale, getLocale } from './i18n';
export type FieldFormat = { kind: 'integer' | 'decimal' | 'text'; format: 'number' | 'percent'; decimals: number; rounding?: 'halfExpand' | 'trunc'; dateFormat?: string; valueLabels?: Record<string, string> };
export type FieldFormats = Record<string, FieldFormat>;
export const dateFormats = ['yyyy-MM-dd', 'MMM d', 'MMM d, yyyy', 'yyMMdd', 'yyyyMMdd', 'dd/MM/yyyy', 'MM/dd/yyyy', 'yyyy/MM/dd', 'yyyy-MM', 'mmm yy'];
const numberFormats = new Map<string, Intl.NumberFormat>();

// Currency codes and common metric abbreviations are written in capitals (usd_revenue → USD Revenue).
const UPPERCASE_WORDS = new Set(['usd', 'eur', 'gbp', 'cny', 'rmb', 'jpy', 'krw', 'hkd', 'twd', 'sgd', 'cad', 'aud', 'nzd', 'inr', 'brl', 'rub', 'id', 'dau', 'wau', 'mau', 'arpu', 'arppu', 'arpdau', 'ltv', 'roi', 'roas', 'cpi', 'cpm', 'cpc', 'ctr', 'cvr', 'ecpm', 'gmv', 'kpi', 'iap', 'iaa', 'ua', 'url', 'api']);

export function titleCase(text: string): string {
  return text.split(/([_\s]+)/).map((word, index) => UPPERCASE_WORDS.has(word.toLowerCase()) ? word.toUpperCase() : index &&['a', 'an', 'the', 'and', 'or', 'but', 'by', 'for', 'per', 'of', 'to', 'in', 'on', 'at', 'as', 'with', 'from', 'via', 'vs'].includes(word.toLowerCase()) ? word.toLowerCase() : word.charAt(0).toUpperCase() + word.slice(1)).join('');
}

export function parseCategoryOrder(text: string): Map<string, number> {
  const entries = text.match(/"(?:[^"]|"")*"|[^\r\n\t,，;；、]+/g) || [];
  const names = [...new Set(entries.map(value => value.trim().replace(/^"(.*)"$/s, '$1').replace(/""/g, '"').trim()).filter(Boolean))];
  return new Map(names.map((name, index) => [name, index]));
}

export function metricFormat(config: { type?: string; aggregation?: string; metricAggregations?: Record<string, string>; fieldFormats?: FieldFormats }, field: string): FieldFormat | undefined {
  if (['count', 'count_distinct'].includes(config.metricAggregations?.[field] || config.aggregation || '') && !['table', 'scatter', 'boxplot', 'histogram', 'candlestick'].includes(config.type || '')) return { kind: 'integer', format: 'number', decimals: 0 };
  return config.fieldFormats?.[field];
}

export function formatChartField(value: unknown, format?: FieldFormat, locale = getChartLocale()): string {
  return formatField(value, format, locale);
}

export function formatBaseline({ label, value, format }: { label: string; value: number; format?: FieldFormat }, locale = getChartLocale()): string {
  return label + ': ' + formatChartField(value, format, locale);
}

export function formatField(value: unknown, format?: FieldFormat, locale = getLocale()): string {
  // Labels are keyed by the JSON value; a field whose type changed between number and text ("1" vs 1) still matches.
  const labels = format?.valueLabels;
  const label = labels?.[JSON.stringify(value)] ?? (labels && (typeof value === 'number' ? labels[JSON.stringify(String(value))] : typeof value === 'string' && /^\s*[+-]?\d+(\.\d+)?\s*$/.test(value) ? labels[String(Number(value))] : undefined));
  if (label?.trim()) return label.trim();
  if (value === null || value === undefined) return 'NULL';
  if (format?.dateFormat && typeof value === 'string' && /^\d{4}-\d{2}-\d{2}/.test(value)) {
    const date = new Date(value.slice(0, 10) + 'T00:00:00Z');
    if (!Number.isNaN(date.getTime())) {
      const parts: Record<string, string> = { yyyy: value.slice(0, 4), yy: value.slice(2, 4), MM: value.slice(5, 7), dd: value.slice(8, 10), d: String(date.getUTCDate()), MMM: new Intl.DateTimeFormat(locale, { month: 'short', timeZone: 'UTC' }).format(date), MMMM: new Intl.DateTimeFormat(locale, { month: 'long', timeZone: 'UTC' }).format(date), M: String(date.getUTCMonth() + 1), ddd: new Intl.DateTimeFormat(locale, { weekday: 'short', timeZone: 'UTC' }).format(date), dddd: new Intl.DateTimeFormat(locale, { weekday: 'long', timeZone: 'UTC' }).format(date) };
      return format.dateFormat.replace(/'[^']*'|"[^"]*"|yyyy|MMMM|mmmm|MMM|mmm|yy|MM|mm|dddd|ddd|dd|d|M|m/g, token => token.startsWith("'") || token.startsWith('"') ? token.slice(1, -1) : parts[/^m+$/.test(token) ? token.toUpperCase() : token]);
    }
  }
  if (typeof value !== 'number' || format?.kind === 'text') return String(value);
  if (!Number.isFinite(value)) return '—';
  const decimals = format?.kind === 'integer' ? 0 : format ? Math.max(1, Math.min(8, format.decimals)) : Number.isInteger(value) ? 0 : 1;
  const style = format?.format === 'percent' ? 'percent' : 'decimal', roundingMode = format?.rounding || 'halfExpand', key = locale + style + decimals + roundingMode;
  const options: Intl.NumberFormatOptions & { roundingMode: string } = { style, minimumFractionDigits: decimals, maximumFractionDigits: decimals, roundingMode };
  if (!numberFormats.has(key)) numberFormats.set(key, new Intl.NumberFormat(locale, options));
  return numberFormats.get(key)!.format(value);
}
