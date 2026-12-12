import { useEffect, useState } from 'react';
import { ChartConfig } from './charts/registry';
import { api, Dataset, json } from './dashboard';
import { formatField } from './fieldDisplay';
import { t } from './i18n';
import { Icon } from './Icon';
import { Pagination } from './Pagination';
import { PropertyDrill } from './PropertyDrill';

type Value = string | number | boolean | null;
type Field = { name: string; type: string; display_name?: string };
export type ValueFilter = NonNullable<ChartConfig['valueFilters']>[number];

const NO_DATA_TYPES = ['title', 'experiment', 'filter'];
const isDimension = (schema: Field[], name: string) => schema.some(field => field.name === name && ['string', 'date'].includes(field.type));
const same = (a: Value, b: Value) => JSON.stringify(a) === JSON.stringify(b);

// Legacy `excludedValues` only applied to dimensions the chart groups by; they read as exclude conditions until the chart is edited.
function legacyFields(c: ChartConfig): string[] {
  if (['table', 'kpi', 'gauge', 'histogram'].includes(c.type)) return [];
  const axis = ['bar', 'line', 'area', 'mixed'].includes(c.type) ? c.dimensions || [c.dimension] : [c.dimension];
  const legend = ['bar', 'line', 'area', 'mixed', 'scatter'].includes(c.type) ? [c.legendField] : [];
  const second = ['tree', 'treemap', 'sunburst', 'sankey', 'heatmap'].includes(c.type) ? [c.secondDimension] : [];
  return [...new Set([...axis, ...legend, ...second].filter((name): name is string => !!name))];
}

// The chart's dimension value conditions: any text/date field of its dataset, each excluding or keeping only the checked values.
export function chartValueFilters(c: ChartConfig, schema: Field[]): ValueFilter[] {
  if (NO_DATA_TYPES.includes(c.type)) return [];
  const list = c.valueFilters ?? legacyFields(c).filter(field => c.excludedValues?.[field]?.length).map(field => ({ field, mode: 'exclude' as const, values: c.excludedValues![field] }));
  return list.filter(item => isDimension(schema, item.field));
}

// Request filters for the chart's value conditions; a "keep only" condition with nothing checked is incomplete and not applied.
export function valueFilterRequests(c: ChartConfig, schema: Field[]) {
  return chartValueFilters(c, schema).filter(item => item.values.length).map(item => ({ field: item.field, op: item.mode === 'include' ? 'in' : 'not_in', value: item.values }));
}

const valueOptions = new Map<string, Value[]>();

function ValueChecklist({ dataset, item, onChange }: { dataset: Dataset; item: ValueFilter; onChange: (values: Value[]) => void }) {
  const { field, values: checked } = item;
  const [options, setOptions] = useState<Value[]>([]), [loading, setLoading] = useState(false), [error, setError] = useState('');
  const [requestedPage, setPage] = useState(0), [search, setSearch] = useState('');
  const cacheKey = [dataset.id, dataset.snapshot_id || '', dataset.version || '', field].join('|');
  useEffect(() => {
    setPage(0); setSearch('');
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
  const label = (value: Value) => value === null ? t('（空）') : formatField(value, dataset.field_formats?.[field]);
  const all = [...new Map([...options, ...checked].map(value => [JSON.stringify(value), value])).values()];
  const query = search.trim().toLowerCase();
  const choices = query ? all.filter(value => label(value).toLowerCase().includes(query)) : all;
  const page = Math.min(requestedPage, Math.max(0, Math.ceil(choices.length / 10) - 1));
  const isChecked = (value: Value) => checked.some(item => same(item, value));
  return <>
    {all.length > 10 && <input type="search" className="value-filter-search" aria-label={t('搜索')} placeholder={t('搜索')} value={search} onChange={event => { setSearch(event.target.value); setPage(0); }} />}
    {loading && <p>{t('加载中…')}</p>}{error && <p role="alert" className="source-error">{error}</p>}
    <div className="excluded-values-list">{choices.slice(page * 10, (page + 1) * 10).map(value => <label key={JSON.stringify(value)}><input type="checkbox" checked={isChecked(value)} onChange={event => onChange(event.target.checked ? [...checked, value] : checked.filter(entry => !same(entry, value)))} /><span title={label(value)}>{label(value)}</span></label>)}</div>
    {choices.length > 10 && <Pagination page={page} total={choices.length} onChange={setPage} disabled={loading} />}
    {options.length >= 10000 && <small>{t('最多显示 10000 个不同值')}</small>}
    <div className="excluded-values-footer"><span>{t(item.mode === 'include' ? '已保留 {0} 个' : '已排除 {0} 个', checked.length)}</span><button disabled={!checked.length} onClick={() => onChange([])}>{t('清除勾选')}</button></div>
  </>;
}

export function ValueFiltersEditor({ config: c, dataset, onChange }: { config: ChartConfig; dataset?: Dataset; onChange: (next: Partial<ChartConfig>) => void }) {
  if (!dataset || NO_DATA_TYPES.includes(c.type)) return null;
  const dimensions = dataset.schema.filter(field => ['string', 'date'].includes(field.type));
  if (!dimensions.length) return null;
  const list = chartValueFilters(c, dataset.schema);
  const save = (next: ValueFilter[]) => onChange({ valueFilters: next.length ? next : undefined, excludedValues: undefined });
  const patch = (index: number, change: Partial<ValueFilter>) => save(list.map((item, i) => i === index ? { ...item, ...change } : item));
  const free = dimensions.filter(field => !list.some(item => item.field === field.name));
  const fieldName = (name: string) => dimensions.find(field => field.name === name)?.display_name || name;
  const active = list.filter(item => item.values.length).length;
  return <PropertyDrill label={t('维值过滤')} value={active ? t('{0} 个条件', active) : t('无')}>
    <p className="source-hint">{t('按维度勾选维值，只影响当前图表，不影响其他图表。多个维度条件同时生效。')}</p>
    {list.map((item, index) => <fieldset key={item.field} className="axis-settings excluded-values value-filter">
      <legend>{t('条件 {0}', index + 1)}</legend>
      <label>{t('维度字段')}<select aria-label={t('维值过滤的维度字段')} value={item.field} onChange={event => patch(index, { field: event.target.value, values: [] })}>{[dimensions.find(field => field.name === item.field)!, ...free].map(field => <option key={field.name} value={field.name}>{field.display_name || field.name}</option>)}</select></label>
      <label>{t('过滤方式')}<select value={item.mode} onChange={event => patch(index, { mode: event.target.value as ValueFilter['mode'] })}><option value="exclude">{t('排除勾选的维值')}</option><option value="include">{t('只保留勾选的维值')}</option></select></label>
      <ValueChecklist dataset={dataset} item={item} onChange={values => patch(index, { values })} />
      <div className="value-filter-actions"><button type="button" title={t('移除条件')} aria-label={t('移除条件：{0}', fieldName(item.field))} onClick={() => save(list.filter((_, i) => i !== index))}><Icon name="delete" size={14} />{t('移除条件')}</button></div>
    </fieldset>)}
    <div className="value-filter-actions"><button type="button" disabled={!free.length} onClick={() => save([...list, { field: free[0].name, mode: 'exclude', values: [] }])}><Icon name="add" size={14} />{t('添加维度')}</button></div>
  </PropertyDrill>;
}
