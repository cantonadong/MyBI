import { Fragment, ReactNode, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, Dataset, Filter, Tile } from './dashboard';
import { ChartConfig } from './charts/registry';
import { Icon } from './Icon';
import { formatChartField as formatField, parseCategoryOrder, titleCase } from './fieldDisplay';
import { t, translate, useChartLanguage } from './i18n';

type Value = string | number | boolean | null;
// Yesterday as YYYY-MM-DD in the viewer's local timezone.
function yesterday() {
  const date = new Date();
  date.setDate(date.getDate() - 1);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}
const filterOptions = new Map<string, unknown[]>();
// Open filter lists (multi-select and cascade) close when a press or the focus lands outside them.
for (const type of ['pointerdown', 'focusin'] as const) document.addEventListener(type, event => document.querySelectorAll<HTMLDetailsElement>('details.filter-multiselect[open]').forEach(details => { if (!details.contains(event.target as Node)) details.open = false; }), true);

// Sort order of one level's values under the filter's sort setting; null keeps the data order.
function choiceOrder(label: (value: Value) => string, sort: ChartConfig['filterSort'], orderText: string, locale: string) {
  if (!sort || sort === 'none') return null;
  const ranks = parseCategoryOrder(orderText);
  const rank = (value: Value) => ranks.get(String(value ?? 'NULL').trim()) ?? ranks.get(label(value).trim()) ?? ranks.size;
  const collator = new Intl.Collator(locale, { numeric: true, sensitivity: 'base' });
  return (a: Value, b: Value) => {
    if (sort === 'custom') return rank(a) - rank(b);
    if (a === null || b === null) return a === null ? b === null ? 0 : 1 : -1;
    const difference = collator.compare(label(a), label(b));
    return sort === 'desc' ? -difference : difference;
  };
}

function FilterChoices({ dataset, field, filters, values, tiled, multiple, required, disabled, sort, orderText, onChange, displayLocale }: { displayLocale?: 'en' | 'zh-CN'; dataset: Dataset; field: string; filters: Filter[]; values: Value[]; tiled: boolean; multiple: boolean; required: boolean; disabled: boolean; sort: ChartConfig['filterSort']; orderText: string; onChange: (values: Value[], automatic?: boolean) => void }) {
  const [options, setOptions] = useState<Value[]>([]), [error, setError] = useState(''), [loading, setLoading] = useState(false);
  const { locale: defaultLocale } = useChartLanguage();
  const locale = displayLocale || defaultLocale;
  const t = (text: string, ...values: unknown[]) => translate(locale, text, values);
  const loadedQuery = useRef('');
  const query = JSON.stringify({ snapshot_id: dataset.snapshot_id, fields: [field], filters, distinct: true, chart_type: 'filter', limit: 10000 });
  const cacheKey = [dataset.id, dataset.version || '', query].join('|');
  useEffect(() => {
    if (disabled || !field) { setOptions([]); return; }
    // Reuse option lists when a report tab is shown again (the canvas remounts on tab switch).
    const cached = filterOptions.get(cacheKey);
    if (cached) { loadedQuery.current = query; setOptions(cached as Value[]); setError(''); setLoading(false); return; }
    let active = true;
    setLoading(true); setError('');
    api(`/datasets/${dataset.id}/view-query`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: query })
      .then(result => { const values = result.rows.map((row: Record<string, Value>) => row[field]); filterOptions.set(cacheKey, values); if (filterOptions.size > 200) filterOptions.delete(filterOptions.keys().next().value!); if (active) { loadedQuery.current = query; setOptions(values); } })
      .catch(error => { if (active) setError(error.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [dataset.id, dataset.version, field, query, disabled]);
  const label = (value: Value) => value === null ? t('（空）') : titleCase(formatField(value, dataset.field_formats?.[field], locale));
  const choices = [...new Map([...options, ...values].map(value => [JSON.stringify(value), value])).values()];
  const order = choiceOrder(label, sort, orderText, locale);
  if (order) choices.sort(order);
  const update = useRef(onChange); update.current = onChange;
  useEffect(() => {
    if (required && !disabled && !loading && loadedQuery.current === query && !values.length && options.length) update.current([choices[0]], true);
  }, [required, disabled, loading, query, JSON.stringify(values), JSON.stringify(choices)]);
  const choose = (next: Value[]) => { if (!required || next.length) onChange(next); };
  return <div className="filter-choices">
    {error && <p role="alert">{error}</p>}
    {tiled ? <div className="filter-tiles">{choices.map(value => <button key={JSON.stringify(value)} aria-pressed={values.includes(value)} disabled={disabled} onClick={() => choose(values.includes(value) ? values.filter(item => item !== value) : multiple ? [...values, value] : [value])}>{label(value)}</button>)}</div> : multiple ?
      <details className="filter-multiselect" onToggle={event => { if (disabled || loading) event.currentTarget.open = false; }}>
        <summary aria-disabled={disabled || loading} onClick={event => { if (disabled || loading) event.preventDefault(); }}>{loading ? t('加载中…') : values.length ? values.map(label).join(', ') : t('请选择')}</summary>
        <div className="filter-multiselect-options">{choices.map(value => <label key={JSON.stringify(value)}><input type="checkbox" disabled={disabled || loading} checked={values.includes(value)} onChange={() => choose(values.includes(value) ? values.filter(item => item !== value) : [...values, value])} /><span>{label(value)}</span></label>)}</div>
      </details> :
      <select aria-label={titleCase(dataset.schema.find(item => item.name === field)?.display_name || field)} disabled={disabled || loading} value={values.length ? JSON.stringify(values[0]) : ''} required={required} onChange={event => choose(event.target.value === '' ? [] : [JSON.parse(event.target.value)])}>
        <option value="" disabled={required}>{loading ? t('加载中…') : ''}</option>{choices.map(value => <option key={JSON.stringify(value)} value={JSON.stringify(value)}>{label(value)}</option>)}
      </select>}
    {options.length >= 10000 && <small>{t('最多显示 10000 个不同值')}</small>}
  </div>;
}

type CascadeNode = { key: string; path: Value[]; children: CascadeNode[] };

// Cascade filter: one drop-down whose list is the value tree of its fields (indented checkboxes, a parent toggles all
// of its leaves); the closed control shows the selected leaf values. Each field keeps its own value list, as before.
// shortcut: the selection is stored per field, so leaves picked under different parents also match their cross
// combinations (A>x + B>y also matches A>y); store whole paths if a leaf value repeats under several parents.
function CascadeChoices({ dataset, fields, filters, selected, multiple, required, sort, orderText, locale, onChange }: { dataset: Dataset; fields: string[]; filters: Filter[]; selected: Record<string, Value[]>; multiple: boolean; required: boolean; sort: ChartConfig['filterSort']; orderText: string; locale: 'en' | 'zh-CN'; onChange: (values: Record<string, Value[]>, automatic?: boolean) => void }) {
  const t = (text: string, ...values: unknown[]) => translate(locale, text, values);
  const [rows, setRows] = useState<Value[][]>([]), [error, setError] = useState(''), [loading, setLoading] = useState(false);
  const [search, setSearch] = useState(''), [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const loadedQuery = useRef('');
  const query = JSON.stringify({ snapshot_id: dataset.snapshot_id, fields, filters, distinct: true, chart_type: 'filter', limit: 10000 });
  const cacheKey = [dataset.id, dataset.version || '', query].join('|');
  useEffect(() => {
    const cached = filterOptions.get(cacheKey);
    if (cached) { loadedQuery.current = query; setRows(cached as Value[][]); setError(''); setLoading(false); return; }
    let active = true;
    setLoading(true); setError('');
    api(`/datasets/${dataset.id}/view-query`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: query })
      .then(result => { const values = result.rows.map((row: Record<string, Value>) => fields.map(field => row[field])); filterOptions.set(cacheKey, values); if (filterOptions.size > 200) filterOptions.delete(filterOptions.keys().next().value!); if (active) { loadedQuery.current = query; setRows(values); } })
      .catch(error => { if (active) setError(error.message); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [dataset.id, dataset.version, cacheKey]);
  const label = (depth: number, value: Value) => value === null ? t('（空）') : titleCase(formatField(value, dataset.field_formats?.[fields[depth]], locale));
  const roots: CascadeNode[] = [], nodes = new Map<string, CascadeNode>();
  for (const row of rows) {
    let siblings = roots;
    row.forEach((_, depth) => {
      const path = row.slice(0, depth + 1), key = JSON.stringify(path);
      let node = nodes.get(key);
      if (!node) { node = { key, path, children: [] }; nodes.set(key, node); siblings.push(node); }
      siblings = node.children;
    });
  }
  const arrange = (list: CascadeNode[], depth: number) => {
    const order = choiceOrder(value => label(depth, value), sort, orderText, locale);
    if (order) list.sort((a, b) => order(a.path[depth], b.path[depth]));
    list.forEach(node => arrange(node.children, depth + 1));
  };
  arrange(roots, 0);
  const leavesOf = (node: CascadeNode): Value[][] => node.children.length ? node.children.flatMap(leavesOf) : [node.path];
  const leaves = roots.flatMap(leavesOf);
  // A leaf is selected when it matches every field that has a selection (none selected: nothing is).
  const constrained = fields.some(field => selected[field]?.length);
  const isSelected = (path: Value[]) => constrained && fields.every((field, depth) => !selected[field]?.length || selected[field].includes(path[depth]));
  const chosen = leaves.filter(isSelected);
  const choose = (paths: Value[][], automatic?: boolean) => {
    if (required && !paths.length) return;
    onChange(Object.fromEntries(fields.map((field, depth) => [field, [...new Map(paths.map(path => [JSON.stringify(path[depth]), path[depth]])).values()]])), automatic);
  };
  const toggle = (node: CascadeNode) => {
    const mine = leavesOf(node), on = mine.every(isSelected), keys = new Set(mine.map(path => JSON.stringify(path)));
    if (!multiple) choose(on ? [] : [mine[0]]);
    else choose(on ? chosen.filter(path => !keys.has(JSON.stringify(path))) : [...chosen, ...mine.filter(path => !isSelected(path))]);
  };
  const update = useRef(choose); update.current = choose;
  useEffect(() => {
    if (required && !loading && loadedQuery.current === query && !chosen.length && leaves.length) update.current([leaves[0]], true);
  }, [required, loading, query, chosen.length, leaves.length]);
  const summary = [...new Set(chosen.map(path => label(fields.length - 1, path[fields.length - 1])))].join(', ');
  // Search: a row shows when it, an ancestor or a descendant matches; parents of a match open by themselves.
  const term = search.trim().toLocaleLowerCase(locale);
  const hits = new Map<string, boolean>();
  const hit = (node: CascadeNode): boolean => {
    let found = hits.get(node.key);
    if (found === undefined) { found = node.children.map(hit).some(Boolean) || label(node.path.length - 1, node.path[node.path.length - 1]).toLocaleLowerCase(locale).includes(term); hits.set(node.key, found); }
    return found;
  };
  // Collapsed rows stay rendered (hidden) so the measured width does not change as groups open and close.
  const render = (list: CascadeNode[], depth: number, hidden: boolean, matched: boolean): ReactNode => list.map(node => {
    const mine = leavesOf(node), count = mine.filter(isSelected).length, leaf = !node.children.length;
    const own = !term || matched || hit(node), inner = !!term && node.children.some(hit);
    const open = inner || (expanded[node.key] ?? count > 0);
    const flip = () => setExpanded(state => ({ ...state, [node.key]: !open }));
    return <Fragment key={node.key}>
      <label hidden={hidden || !own} style={{ paddingLeft: 5 + depth * 18 }}>
        {fields.length > 1 && (leaf ? <span className="filter-tree-toggle" aria-hidden="true" /> : <span className="filter-tree-toggle" role="button" tabIndex={0} aria-expanded={open} aria-label={t(open ? '收起' : '展开')}
          onClick={event => { event.preventDefault(); flip(); }} onKeyDown={event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); flip(); } }}><Icon name="chevron-right" size={14} /></span>)}
        {(multiple || leaf) && <input type="checkbox" disabled={loading} checked={count === mine.length} ref={input => { if (input) input.indeterminate = count > 0 && count < mine.length; }} onChange={() => toggle(node)} />}<span>{label(depth, node.path[depth])}</span></label>
      {render(node.children, depth + 1, hidden || !own || !open, matched || (!!term && label(depth, node.path[depth]).toLocaleLowerCase(locale).includes(term)))}
    </Fragment>;
  });
  return <div className="filter-choices">
    {error && <p role="alert">{error}</p>}
    <details className="filter-multiselect" onToggle={event => { if (loading) event.currentTarget.open = false; if (!event.currentTarget.open) setSearch(''); }}>
      <summary aria-disabled={loading} onClick={event => { if (loading) event.preventDefault(); }}>{loading ? t('加载中…') : summary || t('请选择')}</summary>
      <div className="filter-multiselect-options filter-cascade-options">
        {nodes.size > 10 && <input type="search" className="filter-cascade-search" aria-label={t('搜索')} placeholder={t('搜索')} value={search} onChange={event => setSearch(event.target.value)} />}
        {render(roots, 0, false, false)}
      </div>
    </details>
    {rows.length >= 10000 && <small>{t('最多显示 10000 个不同值')}</small>}
  </div>;
}

export function FilterControl({ tile, dataset, global, onChange, onContentSize, displayLocale }: { displayLocale?: 'en' | 'zh-CN'; tile: Tile; dataset?: Dataset; global: Filter[]; onChange: (config: Partial<ChartConfig>, automatic?: boolean) => void; onContentSize?: (width: number, height: number) => void }) {
  const { locale: defaultLocale } = useChartLanguage();
  const locale = displayLocale || defaultLocale;
  const t = (text: string, ...values: unknown[]) => translate(locale, text, values);
  const c = tile.config;
  const style = ['date-range', 'date-last'].includes(c.filterStyle || '') && dataset?.schema.find(field => field.name === c.dimension)?.type !== 'date' ? 'dropdown' : c.filterStyle;
  const content = useRef<HTMLDivElement>(null);
  const update = useRef(onChange); update.current = onChange;
  const autoRange = c.filterRangeAuto ?? !c.filterRange?.some(Boolean);
  const [rangeError, setRangeError] = useState('');
  // Date ranges: the end defaults to yesterday (local date) and moves forward by itself until the user picks an end;
  // the start defaults to the dataset's first date until the user picks a start. Clearing restores both defaults.
  // "最近 X" keeps ending at the dataset's latest date.
  const latestRange = useRef({ range: c.filterRange, auto: autoRange, endFixed: !!c.filterEndFixed }); latestRange.current = { range: c.filterRange, auto: autoRange, endFixed: !!c.filterEndFixed };
  useEffect(() => {
    if ((style !== 'date-last' && style !== 'date-range') || !dataset || !c.dimension) return;
    let active = true;
    setRangeError('');
    api(`/datasets/${dataset.id}/view-query`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ snapshot_id: dataset.snapshot_id, fields: [c.dimension], chart_type: 'date-range', limit: 1 }) })
      .then(result => {
        if (!active) return;
        const first = result.rows[0]?.__start || '', latest = result.rows[0]?.__end || '';
        if (style === 'date-last') { if (!autoRange) return; update.current({ filterRange: [first, latest], filterRangeAuto: true }, true); return; }
        const { range, auto, endFixed } = latestRange.current;
        const last = endFixed && range?.[1] ? range[1] : yesterday();
        const start = !auto && range?.[0] ? range[0] : first;
        const next: [string, string] = [start && start > last ? last : start, last];
        if (next[0] !== range?.[0] || next[1] !== range?.[1]) update.current({ filterRange: next, filterRangeAuto: auto || !range?.[0] }, true);
      })
      .catch(error => { if (active) setRangeError(error.message); });
    return () => { active = false; };
  }, [autoRange, c.filterEndFixed, style, c.dimension, dataset?.id, dataset?.snapshot_id, dataset?.version]);
  const sizeCallback = useRef(onContentSize);
  sizeCallback.current = onContentSize;
  const reported = useRef<[number, number] | null>(null);
  useLayoutEffect(() => {
    const element = content.current;
    if (!element || !onContentSize) return;
    reported.current = null;
    const context = document.createElement('canvas').getContext('2d');
    if (!context) return;
    const computedStyle = getComputedStyle(element);
    const measure = () => {
      context.font = '12px ' + computedStyle.fontFamily;
      const text = (value: string | null | undefined) => context.measureText(value || '').width;
      const own = getComputedStyle(element);
      // Narrowest width of one level: its field name, or its control sized to the longest value plus the control's own
      // text inset (select: 8px each side + border + arrow; multi-select list rows: checkbox, gap, row and list insets
      // and a scrollbar; tile buttons: 9px each side + border, 5px apart).
      // The field name sits to the left of the control (8px apart), so it adds to the width.
      const levelWidth = (level: Element) => {
        const name = level.querySelector(':scope>span');
        return (name ? Math.ceil(text(name.textContent)) + 8 : 0) + controlWidth(level);
      };
      const controlWidth = (level: Element) => {
        let width = 0;
        const select = level.querySelector('select');
        if (select) width = Math.max(width, 40 + Math.max(0, ...Array.from(select.options).map(option => text(option.text))));
        const multi = level.querySelector('.filter-multiselect');
        // Cascade rows are indented by their depth (inline left padding beyond the 5px row inset).
        if (multi) width = Math.max(width, 40 + text(multi.querySelector('summary')?.textContent), 60 + Math.max(0, ...Array.from(multi.querySelectorAll<HTMLElement>('.filter-multiselect-options>label')).map(row => text(row.querySelector('span:last-child')?.textContent) + (parseFloat(row.style.paddingLeft) || 5) - 5 + (row.querySelector('.filter-tree-toggle') ? 21 : 0))));
        const tiles = level.querySelector('.filter-tiles');
        if (tiles) width = Math.max(width, Array.from(tiles.children).reduce((sum, button, index) => sum + text(button.textContent) + 20 + (index ? 5 : 0), 0));
        const inline = level.querySelector('.filter-date-range,.filter-relative-controls');
        if (inline) width = Math.max(width, inline.scrollWidth);
        return width;
      };
      const widths = Array.from(element.querySelectorAll('.filter-level')).map(levelWidth);
      const inner = Math.max(0, ...widths);
      const width = inner + parseFloat(own.paddingLeft) + parseFloat(own.paddingRight) + parseFloat(own.borderLeftWidth) + parseFloat(own.borderRightWidth);
      // Shortest height: the controls plus the box's own inset and border on every side. The editor header floats over
      // the card and open multi-select lists float over the canvas, so neither counts.
      // Measured from the children's own extent, so centring them in a taller card does not feed back into the size.
      const boxes = Array.from(element.children).map(node => node.getBoundingClientRect()).filter(box => box.height > 0);
      const extent = boxes.length ? Math.max(...boxes.map(box => box.bottom)) - Math.min(...boxes.map(box => box.top)) : 0;
      const height = extent + parseFloat(own.paddingTop) + parseFloat(own.paddingBottom) + parseFloat(own.borderTopWidth) + parseFloat(own.borderBottomWidth);
      // Whole pixels, reported only on change: sub-pixel rounding of a card sized to this height must not feed back
      // into an endless measure / re-render loop.
      const size: [number, number] = [Math.ceil(width), Math.ceil(height)];
      if (reported.current && reported.current[0] === size[0] && reported.current[1] === size[1]) return;
      reported.current = size;
      sizeCallback.current?.(size[0], size[1]);
    };
    const resize = new ResizeObserver(measure), mutation = new MutationObserver(measure);
    resize.observe(element); mutation.observe(element, { childList: true, subtree: true, characterData: true }); measure();
    return () => { resize.disconnect(); mutation.disconnect(); };
  }, [c, dataset, Boolean(onContentSize), locale]);
  if (!dataset) return null;
  const fields = (style === 'cascade' ? c.filterFields || [] : [c.dimension || '']).filter(field => dataset.schema.some(item => item.name === field && ['string', 'date'].includes(item.type)));
  if (!fields.length) return <p className="filter-hint">{t('请在属性栏选择筛选字段')}</p>;
  const active = global.filter(filter => filter.sourceId !== tile.id && (!filter.datasetId || filter.datasetId === dataset.id) && dataset.schema.some(field => field.name === filter.field) && !(filter.op === 'in' && Array.isArray(filter.value) && !filter.value.length));
  const selected = c.filterValues || {};
  // Every filter style follows the same rules: an optional field name above each control, then the control itself.
  const fieldName = (field: string) => c.filterShowFieldName ? <span>{titleCase(dataset.schema.find(item => item.name === field)?.display_name || field)}</span> : null;
  return <div ref={content} className="filter-control" lang={locale}>
    {rangeError && <p role="alert">{rangeError}</p>}
    {style === 'date-range' ? <div className="filter-level">{fieldName(fields[0])}<div className="filter-date-range">
      <input type="date" required={c.filterRequired} aria-label={t('开始日期')} title={t('开始日期')} max={c.filterRange?.[1] || undefined} value={c.filterRange?.[0] || ''} onChange={event => { if (!c.filterRequired || event.target.value) onChange({ filterRange: [event.target.value, c.filterRange?.[1] || ''], filterRangeAuto: false }); }} />
      <span aria-hidden="true">–</span>
      <input type="date" required={c.filterRequired} aria-label={t('结束日期')} title={t('默认为昨天')} min={c.filterRange?.[0] || undefined} value={c.filterRange?.[1] || ''} onChange={event => { if (!c.filterRequired || event.target.value) onChange({ filterRange: [c.filterRange?.[0] || '', event.target.value], filterEndFixed: !!event.target.value }); }} />
    </div>{c.filterRange?.every(Boolean) && c.filterRange[0] > c.filterRange[1] && <p role="alert">{t('开始日期不能晚于结束日期')}</p>}</div>
    : style === 'date-last' ? <div className="filter-level">{fieldName(fields[0])}<div className="filter-relative-controls"><span>{t('最近')}</span><input type="number" min={1} max={10000} step={1} aria-label={t('最近数量')} value={c.filterLastCount || 1} onChange={event => { const value = event.target.valueAsNumber; if (Number.isInteger(value) && value >= 1 && value <= 10000) onChange({ filterLastCount: value }); }} /><select aria-label={t('日期单位')} value={c.filterLastUnit || 'day'} onChange={event => onChange({ filterLastUnit: event.target.value as ChartConfig['filterLastUnit'] })}>{(['day', 'week', 'month', 'quarter', 'year'] as const).map(unit => <option key={unit} value={unit}>{t({ day: '天', week: '周', month: '月', quarter: '季度', year: '年' }[unit])}</option>)}</select></div></div>
    : style === 'cascade' ? <div className="filter-level">{c.filterShowFieldName && <span>{fields.map(field => titleCase(dataset.schema.find(item => item.name === field)?.display_name || field)).join(' / ')}</span>}
      <CascadeChoices dataset={dataset} fields={fields} filters={active} selected={selected} locale={locale} required={!!c.filterRequired} multiple={(c.filterSelection || 'single') === 'multiple'} sort={c.filterSort} orderText={c.filterOrderText || ''} onChange={(values, automatic) => onChange({ filterValues: values }, automatic)} /></div>
    : <div className={style === 'tiles' ? 'filter-levels-stack' : 'filter-levels'}>{fields.map((field, index) => <div className="filter-level" key={field}>{fieldName(field)}
      <FilterChoices displayLocale={locale} dataset={dataset} field={field} tiled={style === 'tiles'} required={!!c.filterRequired} multiple={(c.filterSelection || (style === 'tiles' ? 'multiple' : 'single')) === 'multiple'} disabled={!!c.filterRequired && fields.slice(0, index).some(parent => !selected[parent]?.length)} values={selected[field] || []} sort={c.filterSort} orderText={c.filterOrderText || ''}
        filters={[...active, ...fields.slice(0, index).flatMap(parent => selected[parent]?.length ? [{ field: parent, op: 'in', value: selected[parent] }] : [])]}
        onChange={(values, automatic) => onChange({ filterValues: { ...Object.fromEntries(fields.slice(0, index).map(parent => [parent, selected[parent] || []])), [field]: values } }, automatic)} />
    </div>)}</div>}
  </div>;
}

export function FilterProperties({ config: c, dataset, onChange }: { config: ChartConfig; dataset?: Dataset; onChange: (config: Partial<ChartConfig>) => void }) {
  const schema = (dataset?.schema || []).filter(field => ['string', 'date'].includes(field.type));
  const fields = (c.filterFields || []).filter(name => schema.some(field => field.name === name));
  const dateFields = schema.filter(field => field.type === 'date');
  const isDate = dateFields.some(field => field.name === c.dimension);
  const style = !isDate && ['date-range', 'date-last'].includes(c.filterStyle || '') ? 'dropdown' : c.filterStyle;
  const candidates = schema;
  const options = candidates.map(field => <option key={field.name} value={field.name}>{titleCase(field.display_name || field.name)}</option>);
  return <>
    <label>{t('筛选器标题')}<input value={c.title || ''} onChange={event => onChange({ title: event.target.value })} /></label>
    <label><input type="checkbox" checked={!!c.filterRequired} onChange={event => onChange({ filterRequired: event.target.checked })} />{t('必选')}</label>
    <label><input type="checkbox" checked={!!c.filterInTitle} onChange={event => onChange({ filterInTitle: event.target.checked })} />{t('应用到图表标题')}</label>
    {<label><input type="checkbox" checked={!!c.filterShowFieldName} onChange={event => onChange({ filterShowFieldName: event.target.checked })} />{t('显示维度名称')}</label>}
    {!schema.length && <p className="filter-hint">{t('数据集没有文本或日期维度')}</p>}
    <label>{t('筛选器样式')}<select value={style || 'dropdown'} onChange={event => { const style = event.target.value as ChartConfig['filterStyle']; const first = (style === 'date-range' || style === 'date-last' ? dateFields.find(field => field.name === c.dimension) || dateFields[0] : schema.find(field => field.name === c.dimension) || schema[0])?.name || ''; onChange({ filterStyle: style, dimension: first, filterFields: schema.slice(0, 2).map(field => field.name), filterValues: {}, filterRange: ['', ''], filterRangeAuto: true }); }}>
      {isDate && <><option value="date-range">{t('日期范围')}</option><option value="date-last" disabled={!dateFields.length}>{t('最近 X')}</option></>}<option value="dropdown">{t('下拉')}</option><option value="tiles">{t('平铺')}</option><option value="cascade">{t('级联下拉')}</option>
    </select></label>
    {!['date-range', 'date-last'].includes(style || '') && <label>{t('选择模式')}<select value={c.filterSelection || (style === 'tiles' ? 'multiple' : 'single')} onChange={event => {
      const mode = event.target.value as ChartConfig['filterSelection'];
      const current = c.filterValues || {};
      const keep = mode === 'single' && style === 'cascade' ? fields.slice(0, 1) : Object.keys(current);
      onChange({ filterSelection: mode, filterValues: Object.fromEntries(keep.map(field => [field, mode === 'single' ? (current[field] || []).slice(0, 1) : current[field] || []])) });
    }}><option value="single">{t('单选')}</option><option value="multiple">{t('多选')}</option></select></label>}
    {!['date-range', 'date-last'].includes(style || '') && <>
      <label>{t('筛选项排序')}<select value={c.filterSort || 'none'} onChange={event => onChange({ filterSort: event.target.value as ChartConfig['filterSort'] })}>
        <option value="none">{t('默认（数据顺序）')}</option><option value="asc">{t('升序')}</option><option value="desc">{t('降序')}</option><option value="custom">{t('自定义')}</option>
      </select></label>
      {c.filterSort === 'custom' && <label>{t('自定义筛选项顺序')}<textarea rows={5} value={c.filterOrderText || ''} placeholder={t('粘贴类别名称，每行一个，或用逗号、Tab 分隔')} onChange={event => onChange({ filterOrderText: event.target.value })} /><small>{t('按文本顺序排列，未列出的类别保留原顺序放在末尾。')}</small></label>}
    </>}
    {style === 'cascade' ? <>{fields.map((field, index) => <div className="metric-binding-row" key={index}><label>{t('级联字段 {0}', index + 1)}<select value={field} onChange={event => onChange({ filterFields: fields.map((name, i) => i === index ? event.target.value : name), filterValues: {} })}>{schema.map(item => <option key={item.name} value={item.name} disabled={item.name !== field && fields.includes(item.name)}>{titleCase(item.display_name || item.name)}</option>)}</select></label><button className="binding-button metric-remove" aria-label={t('移除字段')} onClick={() => onChange({ filterFields: fields.filter((_, i) => i !== index), filterValues: {} })}>×</button></div>)}
      <button disabled={fields.length >= schema.length} onClick={() => { const next = schema.find(field => !fields.includes(field.name)); if (next) onChange({ filterFields: [...fields, next.name], filterValues: {} }); }}>{t('添加级联字段')}</button>
    </> : <label>{t('筛选字段')}<select value={schema.some(field => field.name === c.dimension) ? c.dimension : ''} onChange={event => onChange({ dimension: event.target.value, filterStyle: dateFields.some(field => field.name === event.target.value) ? style === 'date-last' ? 'date-last' : 'date-range' : ['date-range', 'date-last'].includes(style || '') ? 'dropdown' : style, filterValues: {}, filterRange: ['', ''], filterRangeAuto: true })}><option value="">{t('请选择')}</option>{options}</select></label>}
    <p className="filter-hint">{t('筛选包含相同字段的图表；级联字段按从上到下的顺序联动。')}</p>
  </>;
}
