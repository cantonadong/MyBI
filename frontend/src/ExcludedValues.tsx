import { useEffect, useState } from 'react';
import { ChartConfig } from './charts/registry';
import { api, Dataset, json } from './dashboard';
import { formatField } from './fieldDisplay';
import { t } from './i18n';
import { Pagination } from './Pagination';

type Value = string | number | boolean | null;
type Field = { name: string; type: string; display_name?: string };

// Text/date dimension fields the chart currently groups by. Only these can carry excluded values,
// so exclusions on a field the chart no longer uses stop applying instead of acting as hidden filters.
export function exclusionFields(c: ChartConfig, schema: Field[]): string[] {
  if (['table', 'kpi', 'gauge', 'histogram', 'filter', 'title'].includes(c.type)) return [];
  const axis = ['bar', 'line', 'area', 'mixed'].includes(c.type) ? c.dimensions || [c.dimension] : [c.dimension];
  const legend = ['bar', 'line', 'area', 'mixed', 'scatter'].includes(c.type) ? [c.legendField] : [];
  const second = ['tree', 'treemap', 'sunburst', 'sankey', 'heatmap'].includes(c.type) ? [c.secondDimension] : [];
  const names = [...new Set([...axis, ...legend, ...second].filter((name): name is string => !!name))];
  return names.filter(name => schema.some(field => field.name === name && ['string', 'date'].includes(field.type)));
}

// Request filters for the chart's excluded dimension values.
export function exclusionFilters(c: ChartConfig, schema: Field[]) {
  return exclusionFields(c, schema).filter(field => c.excludedValues?.[field]?.length).map(field => ({ field, op: 'not_in', value: c.excludedValues![field] }));
}

const valueOptions = new Map<string, Value[]>();

export function ExcludedValuesEditor({ config: c, dataset, onChange }: { config: ChartConfig; dataset?: Dataset; onChange: (next: Partial<ChartConfig>) => void }) {
  const fields = dataset ? exclusionFields(c, dataset.schema) : [];
  const [chosen, setChosen] = useState('');
  const field = fields.includes(chosen) ? chosen : fields[0] || '';
  const [options, setOptions] = useState<Value[]>([]), [loading, setLoading] = useState(false), [error, setError] = useState('');
  const [requestedPage, setPage] = useState(0);
  const excluded = (field && c.excludedValues?.[field]) || [];
  const cacheKey = dataset && field ? [dataset.id, dataset.snapshot_id || '', dataset.version || '', field].join('|') : '';
  useEffect(() => {
    setPage(0);
    if (!dataset || !field) { setOptions([]); return; }
    const cached = valueOptions.get(cacheKey);
    if (cached) { setOptions(cached); setError(''); setLoading(false); return; }
    let active = true;
    setLoading(true); setError('');
    api(`/datasets/${dataset.id}/view-query`, json({ snapshot_id: dataset.snapshot_id, fields: [field], distinct: true, chart_type: 'filter', limit: 10000 }))
      .then(result => { const values = result.rows.map((row: Record<string, Value>) => row[field]); valueOptions.set(cacheKey, values); if (valueOptions.size > 100) valueOptions.delete(valueOptions.keys().next().value!); if (active) setOptions(values); })
      .catch(e => { if (active) setError(e.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [cacheKey]);
  if (!dataset || !fields.length) return null;
  const choices = [...new Map([...options, ...excluded].map(value => [JSON.stringify(value), value])).values()];
  const page = Math.min(requestedPage, Math.max(0, Math.ceil(choices.length / 10) - 1));
  const isExcluded = (value: Value) => excluded.some(item => JSON.stringify(item) === JSON.stringify(value));
  const update = (values: Value[]) => {
    const next = { ...c.excludedValues };
    if (values.length) next[field] = values; else delete next[field];
    onChange({ excludedValues: Object.keys(next).length ? next : undefined });
  };
  const label = (value: Value) => value === null ? t('（空）') : formatField(value, dataset.field_formats?.[field]);
  const fieldName = (name: string) => dataset.schema.find(item => item.name === name)?.display_name || name;
  return <fieldset className="axis-settings excluded-values"><legend>{t('排除维值')}</legend>
    {fields.length > 1 && <label>{t('维度字段')}<select aria-label={t('排除维值的维度字段')} value={field} onChange={event => setChosen(event.target.value)}>{fields.map(name => <option key={name} value={name}>{fieldName(name)}{c.excludedValues?.[name]?.length ? ` (${c.excludedValues[name].length})` : ''}</option>)}</select></label>}
    <p className="source-hint">{t('勾选的维值及其数据只从当前图表中去掉，不影响其他图表。')}</p>
    {loading && <p>{t('加载中…')}</p>}{error && <p role="alert" className="source-error">{error}</p>}
    <div className="excluded-values-list">{choices.slice(page * 10, (page + 1) * 10).map(value => <label key={JSON.stringify(value)}><input type="checkbox" checked={isExcluded(value)} onChange={event => update(event.target.checked ? [...excluded, value] : excluded.filter(item => JSON.stringify(item) !== JSON.stringify(value)))} /><span title={label(value)}>{label(value)}</span></label>)}</div>
    {choices.length > 10 && <Pagination page={page} total={choices.length} onChange={setPage} disabled={loading} />}
    {options.length >= 10000 && <small>{t('最多显示 10000 个不同值')}</small>}
    <div className="excluded-values-footer"><span>{t('已排除 {0} 个', excluded.length)}</span><button disabled={!excluded.length} onClick={() => update([])}>{t('清除排除')}</button></div>
  </fieldset>;
}
