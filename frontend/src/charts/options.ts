import { getChartLocale, translate } from '../i18n';
import type { ChartConfig } from './registry';
import { baselineAxisCharts, formatValue as valueString, chartLegend } from './registry';
import { formatChartField as fieldValue, formatBaseline, metricFormat, parseCategoryOrder, type FieldFormat } from '../fieldDisplay';
import { chartColors } from './palettes';
export type Row = Record<string, unknown>;
const categoryName = (value: unknown) => value == null ? 'NULL' : String(value);
const fieldLabel = (config: ChartConfig, name: string) => config.fieldLabels?.[name] || name;
const minimumOf = (values: number[]) => values.reduce((low, value) => Math.min(low, value), Infinity);
const maximumOf = (values: number[]) => values.reduce((high, value) => Math.max(high, value), -Infinity);
function groupRows<K>(rows: Row[], key: (row: Row, index: number) => K) {
  const groups = new Map<K, Row[]>();
  rows.forEach((row, index) => {
    const value = key(row, index);
    const group = groups.get(value);
    if (group) group.push(row);
    else groups.set(value, [row]);
  });
  return groups;
}
function buildOption(c: ChartConfig, rows: Row[], mapName: string, locale: 'en' | 'zh-CN', heatmapY?: string[]): any {
  const formatField = (value: unknown, format?: FieldFormat) => fieldValue(value, format, locale);
  const formatValue = (value: number, format: ChartConfig['format']) => valueString(value, format, locale);
  const t = (text: string) => translate(locale, text);
  const d = c.dimension || '', m = c.measure || '', d2 = c.secondDimension || '', m2 = c.secondMeasure || '';
  const names = rows.map(r => categoryName(r[d])), values = rows.map(r => Number(r[m] ?? 0));
  const groupName = (group: unknown) => formatField(group, c.fieldFormats?.[c.legendField || '']);
  const colors = chartColors(c);
  // Legend value → theme colour by its place in legendDomain: the first value gets the first theme colour, and a value
  // keeps one colour in every chart of the canvas.
  const domainRanks = c.legendDomain?.length ? new Map(c.legendDomain.map((value, index) => [JSON.stringify(value), index])) : undefined;
  const fixedColor = (value: unknown, offset = 0, width = 1) => { const rank = domainRanks?.get(JSON.stringify(value)); return rank === undefined ? undefined : colors[(rank * width + offset) % colors.length]; };
  const slices = () => rows.map((row, i) => { const color = fixedColor(row[d]); return { name: names[i], value: values[i], ...(color ? { itemStyle: { color } } : {}) }; });
  const base: any = { animation: false, color: colors, tooltip: { renderMode: 'richText', valueFormatter: (value: number) => formatValue(Number(value), c.format) }, legend: { bottom: 0 } };
  const cart: any = { grid: { left: 65, right: 30, top: 25, bottom: 55 }, xAxis: { type: 'category', data: names }, yAxis: { type: 'value', axisLabel: { formatter: (value: number) => formatValue(value, c.format) } } };
  const label = { show: c.labels };
  if (c.type === 'candlestick') return { ...base, ...cart, yAxis: { ...cart.yAxis, scale: true }, series: [{ type: 'candlestick', name: c.title, data: rows.map(row => (c.measures || []).map(field => row[field] == null ? null : Number(row[field]))), itemStyle: { color: colors[0], color0: colors[1], borderColor: colors[0], borderColor0: colors[1] } }] };
  if (c.type === 'pie') return { ...base, series: [{ type: 'pie', radius: c.donut ? ['40%', '70%'] : '70%', data: slices(), label }] };
  if (c.type === 'gauge') return { ...base, series: [{ type: 'gauge', max: Math.max(100, maximumOf(values)), data: [{ value: values[0] || 0, name: fieldLabel(c, m) }] }] };
  if (c.type === 'funnel') return { ...base, series: [{ type: 'funnel', sort: 'none', data: slices(), label }] };
  if (c.type === 'radar') {
    const max = Math.max(1, maximumOf(values)) * 1.2;
    return { ...base, radar: { indicator: names.map(name => ({ name, max })) }, series: [{ type: 'radar', label, data: [{ name: fieldLabel(c, m), value: values }] }] };
  }
  if (c.type === 'scatter') {
    const groups = c.legendField ? groupRows(rows, row => row[c.legendField!]) : new Map([[undefined, rows]]);
    return { ...base, xAxis: { type: 'value', name: fieldLabel(c, d) }, yAxis: { type: 'value', name: fieldLabel(c, m) }, series: [...groups].map(([group, points]) => ({ name: c.legendField ? JSON.stringify(group) : m, _displayName: c.legendField ? groupName(group) : fieldLabel(c, m), ...(c.legendField && fixedColor(group) ? { itemStyle: { color: fixedColor(group) } } : {}), type: 'scatter', label, data: points.map(r => [Number(r[d]), Number(r[m]), Number(r[m2] || 10)]), symbolSize: (v: number[]) => m2 ? Math.max(5, Math.min(60, Math.sqrt(Math.abs(v[2])))) : 12 })) }; }
  if (c.type === 'heatmap') {
    const xs = [...new Set(names)], ys = heatmapY!;
    const x = new Map(xs.map((name, i) => [name, i])), y = new Map(ys.map((name, i) => [name, i]));
    const data = rows.map((row, i) => [x.get(names[i]), y.get(categoryName(row[d2])), Number(row[m])]);
    return { ...base, grid: cart.grid, xAxis: { type: 'category', data: xs }, yAxis: { type: 'category', data: ys },
      visualMap: { min: minimumOf(values), max: maximumOf(values), bottom: 0 }, series: [{ type: 'heatmap', data, label }] };
  }
  if (c.type === 'sankey') {
    if (!d2) throw new Error(t("桑基图需要第二维度作为目标节点"));
    const nodes = [...new Set(rows.flatMap(r => [categoryName(r[d]), String(r[d2])]))];
    const links = rows.map(r => ({ source: categoryName(r[d]), target: String(r[d2]), value: Number(r[m]) }));
    const adjacent = new Map<string, string[]>(); links.forEach(link => adjacent.set(link.source, [...(adjacent.get(link.source) || []), link.target]));
    const visited = new Set<string>(), active = new Set<string>();
    const visit = (node: string): boolean => { if (active.has(node)) return true; if (visited.has(node)) return false; active.add(node); if ((adjacent.get(node) || []).some(visit)) return true; active.delete(node); visited.add(node); return false; };
    if (nodes.some(visit)) throw new Error(t("桑基图不支持循环连接"));
    return { ...base, series: [{ type: 'sankey', data: nodes.map(name => ({ name })), links, label }] };
  }
  if (['tree', 'treemap', 'sunburst'].includes(c.type)) { const children = [...groupRows(rows, (_, i) => names[i])].map(([name, matching]) => { return { name, value: matching.reduce((sum, row) => sum + Number(row[m]), 0), children: d2 ? matching.map(r => ({ name: String(r[d2]), value: Number(r[m]) })) : undefined }; }); return { ...base, series: [{ type: c.type, data: c.type === 'tree' ? [{ name: c.title || t("数据"), children }] : children, label: { show: c.labels ?? true } }] }; }
  if (c.type === 'map') { if (!c.mapGeoJSON) throw new Error(t("请上传地图 GeoJSON 并绑定区域名称")); return { ...base, visualMap: { min: minimumOf(values), max: maximumOf(values) }, series: [{ type: 'map', map: mapName, roam: true, data: names.map((name, i) => ({ name, value: values[i] })), label }] }; }
  if (c.type === 'histogram') { if (rows[0]?.__bin !== undefined) return { ...base, ...cart, xAxis: { type: 'category', data: rows.map(r => Number(r.__bin)) }, series: [{ type: 'bar', barCategoryGap: 0, data: rows.map(r => r.__count), label }] }; const count = Math.max(1, Math.ceil(Math.sqrt(values.length))), min = minimumOf(values), width = (maximumOf(values) - min) / count || 1; const bins = Array<number>(count).fill(0); values.forEach(v => bins[Math.min(count - 1, Math.floor((v - min) / width))]++); return { ...base, ...cart, xAxis: { type: 'category', data: bins.map((_, i) => `${min + i * width}–${min + (i + 1) * width}`) }, series: [{ type: 'bar', barCategoryGap: 0, data: bins, label }] }; }
  if (c.type === 'boxplot') { const groups = [...new Set(names)]; const data = rows[0]?.__box ? rows.map(r => r.__box) : [...groupRows(rows, (_, i) => names[i]).values()].map(group => { const v = group.map(r => Number(r[m])).sort((a, b) => a - b); const q = (p: number) => { const i = (v.length - 1) * p, lo = Math.floor(i); return v[lo] + (v[Math.ceil(i)] - v[lo]) * (i - lo); }; return [v[0], q(.25), q(.5), q(.75), v[v.length - 1]]; }); return { ...base, ...cart, xAxis: { type: 'category', data: groups }, series: [{ type: 'boxplot', data, label }] }; }
  if (c.type === 'waterfall') {
    let total = 0;
    const spans = values.map((value, index) => { const before = total; total += value; return [index, before, total]; });
    return { ...base, ...cart, series: [{ type: 'custom', data: spans, encode: { x: 0, y: [1, 2] }, renderItem: (_: unknown, api: any) => { const start = api.coord([api.value(0), api.value(1)]), end = api.coord([api.value(0), api.value(2)]), width = api.size([1, 0])[0] * .6; return { type: 'rect', shape: { x: start[0] - width / 2, y: Math.min(start[1], end[1]), width, height: Math.max(1, Math.abs(end[1] - start[1])) }, style: { fill: colors[0] } }; } }] };
  }
  const metrics = c.measures || [m, m2].filter(Boolean);
  const series: any[] = metrics.map((metric, index) => {
    const type = c.type === 'mixed' ? (c.metricSeries?.[index] || c.mixedSeries?.[metric])?.type || (index ? 'line' : 'bar') : ['line', 'area'].includes(c.type) ? 'line' : 'bar';
    const axisIndex = ['mixed', 'line'].includes(c.type) && (c.metricSeries?.[index] || c.mixedSeries?.[metric])?.axis === 'right' ? 1 : 0;
    return { name: metrics.indexOf(metric) !== metrics.lastIndexOf(metric) ? JSON.stringify([index, metric]) : metric, _displayName: fieldLabel(c, metric), _field: metric, type, ...(['mixed', 'line'].includes(c.type) ? { [c.horizontal ? 'xAxisIndex' : 'yAxisIndex']: axisIndex } : {}), data: c.legendField ? [] : rows.map(row => row[metric] == null ? null : Number(row[metric])), smooth: c.smooth, areaStyle: c.type === 'area' ? {} : undefined, stack: c.stacked ? c.type === 'mixed' ? type === 'bar' ? `bar-${axisIndex}` : undefined : c.type === 'line' ? `line-${axisIndex}` : 'total' : undefined, label };
  });
  if (['bar', 'line', 'area'].includes(c.type)) cart.yAxis = { ...cart.yAxis, min: c.axisSettings?.left?.min, max: c.axisSettings?.left?.max };
  if (c.type === 'mixed' || (c.type === 'line' && metrics.some((metric, index) => (c.metricSeries?.[index] || c.mixedSeries?.[metric])?.axis === 'right'))) {
    cart.yAxis = (['left', 'right'] as const).map((axis, index) => ({ type: 'value', min: c.axisSettings?.[axis]?.min, max: c.axisSettings?.[axis]?.max, position: c.horizontal ? index ? 'top' : 'bottom' : axis, show: series.some(item => item[c.horizontal ? 'xAxisIndex' : 'yAxisIndex'] === index), splitLine: { show: index === 0 } }));
    if (c.horizontal) cart.grid.top = 55;
    else cart.grid.right = 65;
  }
  let shadeLegend: { groups: string[]; metrics: string[]; combos: { name: string; group: string; metric: string }[] } | undefined;
  if (c.legendField) {
    const field = c.legendField;
    const categories = [...new Map(rows.map(row => [JSON.stringify(row[d]), row[d]])).values()];
    const groups = [...new Map(rows.map(row => [JSON.stringify(row[field]), row[field]])).values()];
    if (c.legendOrder) {
      const ranks = new Map(c.legendOrder.map((value, index) => [JSON.stringify(value), index]));
      groups.sort((a, b) => (ranks.get(JSON.stringify(a)) ?? ranks.size) - (ranks.get(JSON.stringify(b)) ?? ranks.size));
    } else if (domainRanks) groups.sort((a, b) => (domainRanks.get(JSON.stringify(a)) ?? domainRanks.size) - (domainRanks.get(JSON.stringify(b)) ?? domainRanks.size));
    const indexed = new Map<unknown, Map<unknown, Row>>();
    let pairs = 0;
    for (const row of rows) {
      let byCategory = indexed.get(row[field]);
      if (!byCategory) indexed.set(row[field], byCategory = new Map());
      if (!byCategory.has(row[d])) pairs++;
      byCategory.set(row[d], row);
    }
    const exclusiveGroups = pairs === categories.length;
    const templates = [...series];
    series.splice(0, series.length);
    // Several stacked metrics split by a legend field: each legend value gets its own stack (one bar per group made of
    // the metrics) instead of piling every group onto one bar. A single metric still stacks the groups together.
    const stackPerGroup = metrics.length > 1 && !exclusiveGroups;
    groups.forEach(group => templates.forEach((template, index) => series.push({ ...template, name: JSON.stringify([group, template.name]), ...(exclusiveGroups && template.type === 'bar' && !template.stack ? { stack: JSON.stringify(['legend', template.name]) } : stackPerGroup && template.stack ? { stack: JSON.stringify([template.stack, group]), name: template.name, _legendName: template._displayName, _keepColor: true, itemStyle: { ...template.itemStyle, color: colors[index % colors.length] } } : {}), _displayName: groupName(group) + (metrics.length > 1 ? ' · ' + template._displayName : ''), _group: group, _metricIndex: index, data: categories.map(category => indexed.get(group)?.get(category)?.[template._field] ?? null) })));
    // One colour per legend value (× metric) on the canvas, taken from the theme palette in legendDomain order.
    if (domainRanks) series.forEach(item => {
      if (item._keepColor) return;
      const color = fixedColor(item._group, item._metricIndex, templates.length);
      if (!color) return;
      item.itemStyle = { ...item.itemStyle, color };
      if (item.type === 'line') item.lineStyle = { ...item.lineStyle, color };
      item._keepColor = true;
    });
    cart.xAxis = { ...cart.xAxis, data: categories.map(value => String(value ?? 'NULL')) };
    // Two legends: legend values set the colour (first legend), metrics the shade (second legend, in metric order).
    // The real series stay out of both legends; empty helper series carry the legend entries, and ChartView hides
    // a real series when its legend value or its metric is switched off.
    if (c.legendShade && templates.length > 1) {
      const lighten = (color: string, amount: number) => {
        const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(color)?.[1];
        if (!hex || !amount) return color;
        const full = hex.length === 3 ? hex.replace(/./g, digit => digit + digit) : hex;
        return '#' + [0, 2, 4].map(at => Math.round(parseInt(full.slice(at, at + 2), 16) * (1 - amount) + 255 * amount).toString(16).padStart(2, '0')).join('');
      };
      const amount = (index: number) => index / (templates.length - 1) * .55;
      const groupColor = (group: unknown) => fixedColor(group) ?? colors[groups.findIndex(item => JSON.stringify(item) === JSON.stringify(group)) % colors.length];
      const groupKey = (group: unknown) => JSON.stringify(['legend-group', group]);
      const metricKey = (index: number) => JSON.stringify(['legend-metric', index]);
      const combos: { name: string; group: string; metric: string }[] = [];
      series.forEach(item => {
        const color = lighten(groupColor(item._group), amount(item._metricIndex));
        item.name = JSON.stringify([item._group, templates[item._metricIndex].name]);
        delete item._legendName;
        item.itemStyle = { ...item.itemStyle, color };
        if (item.type === 'line') item.lineStyle = { ...item.lineStyle, color };
        item._keepColor = true;
        combos.push({ name: item.name, group: groupKey(item._group), metric: metricKey(item._metricIndex) });
      });
      const helper = (name: string, label: string, color: string) => ({ type: 'line', name, _displayName: label, _keepColor: true, data: [], silent: true, itemStyle: { color }, lineStyle: { color } });
      const groupHelpers = groups.map(group => helper(groupKey(group), groupName(group), groupColor(group)));
      const metricHelpers = templates.map((template, index) => helper(metricKey(index), template._displayName, lighten('#4b5563', amount(index))));
      series.push(...groupHelpers, ...metricHelpers);
      shadeLegend = { groups: groupHelpers.map(item => item.name), metrics: metricHelpers.map(item => item.name), combos };
    }
  }
  if (c.type === 'mixed') {
    series.sort((a, b) => Number(a.type === 'line') - Number(b.type === 'line'));
    series.forEach((item, index) => {
      if (item._keepColor) return;
      const color = colors[index % colors.length];
      item.itemStyle = { ...item.itemStyle, color };
      if (item.type === 'line') item.lineStyle = { ...item.lineStyle, color };
    });
  }
  return { ...base, ...cart, ...(c.horizontal ? { xAxis: cart.yAxis, yAxis: { ...cart.xAxis, inverse: true } } : {}), series, ...(shadeLegend ? { _shadeLegend: shadeLegend } : {}) };
}

export function optionFor(c: ChartConfig, rows: Row[], mapName = 'dashboard-map', size: { width: number; height: number; measureText?: (text: string) => number; legendReset?: boolean } ={ width: 600, height: 300 }): any {
  const showLabels = c.labels ?? true;
  const locale = c.locale || getChartLocale();
  const formatField = (value: unknown, format?: FieldFormat) => fieldValue(value, format, locale);
  const formatValue = (value: number, format: ChartConfig['format']) => valueString(value, format, locale);
  const categoryLabels = new Map<string, string>();
  // Two axis dimensions on a vertical chart: a grouped axis (inner values under the bars, the outer value in bold below
  // each group, groups separated by an empty gap category) instead of "outer / inner" labels.
  let axisGroups: { inner: Map<string, string>; outer: Map<string, string>; gaps: Set<string> } | undefined;
  if (['bar', 'line', 'area', 'mixed'].includes(c.type) && (c.dimensions?.length || 0) > 1) {
    const dimensions = c.dimensions!;
    let key = '__dw_category';
    while (rows.some(row => key in row) || dimensions.includes(key) || key in (c.fieldFormats || {})) key += '_';
    if (dimensions.length === 2 && !c.horizontal) axisGroups = { inner: new Map(), outer: new Map(), gaps: new Set() };
    rows = rows.map(row => {
      const category = JSON.stringify(dimensions.map(field => row[field] ?? null));
      categoryLabels.set(category, dimensions.map(field => formatField(row[field], c.fieldFormats?.[field])).join(' / '));
      axisGroups?.outer.set(category, formatField(row[dimensions[0]], c.fieldFormats?.[dimensions[0]]));
      axisGroups?.inner.set(category, formatField(row[dimensions[1]], c.fieldFormats?.[dimensions[1]]));
      return { ...row, [key]: category };
    });
    c = { ...c, dimension: key };
  }
  const categoryText = (value: unknown) => categoryLabels.get(String(value)) ?? categoryName(value);
  const originalHeatmapY = c.type === 'heatmap' ? [...new Set(rows.map(row => categoryName(row[c.secondDimension || ''])))] : undefined;
  if (c.xAxisSort && c.xAxisSort !== 'none' && c.dimension && ['bar', 'line', 'area', 'mixed', 'waterfall', 'boxplot', 'heatmap', 'candlestick'].includes(c.type)) {
    const originalOrder = new Map([...new Set(rows.map(row => row[c.dimension!]))].map((value, index) => [value, index]));
    const ranks = parseCategoryOrder(c.xAxisOrderText || '');
    const dimension = c.dimension;
    const rank = (value: unknown) => ranks.get(categoryText(value).trim()) ?? ranks.get(formatField(value, c.fieldFormats?.[dimension]).trim()) ?? ranks.size;
    const collator = new Intl.Collator(locale, { numeric: true, sensitivity: 'base' });
    rows = [...rows].sort((a, b) => {
      if (c.xAxisSort === 'reverse') return originalOrder.get(b[dimension])! - originalOrder.get(a[dimension])!;
      if (c.xAxisSort === 'custom') return rank(a[dimension]) - rank(b[dimension]);
      if (a[dimension] == null || b[dimension] == null) return a[dimension] == null ? b[dimension] == null ? 0 : 1 : -1;
      const difference = typeof a[dimension] === 'number' && typeof b[dimension] === 'number' ? Number(a[dimension]) - Number(b[dimension]) : collator.compare(categoryText(a[dimension]), categoryText(b[dimension]));
      return c.xAxisSort === 'desc' ? -difference : difference;
    });
  }
  if (c.labelLimit && c.dimension && ['bar', 'line', 'area', 'mixed', 'candlestick', 'waterfall', 'boxplot', 'heatmap'].includes(c.type)) {
    const dimension = c.dimension;
    const categories = new Set([...new Set(rows.map(row => categoryName(row[dimension])))].slice(0, c.labelLimit));
    rows = rows.filter(row => categories.has(categoryName(row[dimension])));
  }
  // Grouped axis: runs of consecutive categories with the same outer value form a group; an empty gap row (no values)
  // goes between groups. groupSpans holds each group's first / last category index for the bold outer label.
  const groupSpans: { label: string; from: number; to: number }[] = [];
  if (axisGroups && rows.length) {
    const key = c.dimension!, legend = c.legendField;
    const spaced: Row[] = [];
    let index = -1, seen = new Set<string>();
    rows.forEach(row => {
      const category = String(row[key]), outer = axisGroups!.outer.get(category) ?? '';
      if (!seen.has(category)) {
        const last = groupSpans[groupSpans.length - 1];
        if (last && last.label !== outer) {
          const gap = '__dw_gap_' + groupSpans.length;
          axisGroups!.gaps.add(gap); categoryLabels.set(gap, '');
          spaced.push({ [key]: gap, ...(legend ? { [legend]: rows[0][legend] } : {}) });
          index++;
        }
        seen.add(category); index++;
        if (last && last.label === outer) last.to = index; else groupSpans.push({ label: outer, from: index, to: index });
      }
      spaced.push(row);
    });
    rows = spaced;
  }
  const option = buildOption(c, rows, mapName, locale, originalHeatmapY);
  const legendObjects = ['pie', 'funnel'].includes(c.type) ? option.series[0].data : option.series;
  option.legend.show = chartLegend(c, new Set(legendObjects.map((item: any) => item.name).filter((name: unknown) => name != null)).size);
  if (c.type === 'funnel') option.legend.data = [...new Set(legendObjects.map((stage: { name: string }) => stage.name))];
  const shadeLegend = option._shadeLegend as { groups: string[]; metrics: string[]; combos: { name: string; group: string; metric: string }[] } | undefined;
  delete option._shadeLegend;
  if (shadeLegend) option.legend.data = shadeLegend.groups.map(name => ({ name, icon: 'roundRect' }));
  const verticalFunnelLegend = c.type === 'funnel' && c.legendOrient === 'vertical' && option.legend.show;
  if (verticalFunnelLegend) {
    const width = Math.min(152, Math.floor(size.width * 0.36));
    option.legend = {
      ...option.legend, type: 'scroll', orient: 'vertical', right: 8, top: 'middle', height: '85%', align: 'left', padding: 0, itemWidth: 14,
      // ECharts centers the text box on the icon. Anchor a one-line box and let wrapped lines flow below it.
      textStyle: { width: Math.max(1, width - 20), overflow: 'break', rich: {}, height: 16, lineHeight: 16 },
    };
    Object.assign(option.series[0], { left: 12, right: width + Math.min(54, Math.floor(size.width / 4)), top: 16, bottom: 16 });
  }
  // One legend entry per metric when grouped stacks share metric colours; tooltips still name the group.
  const seriesNames = new Map<string, string>(option.series.map((series: any) => [series.name, series._legendName || series._displayName || series.name]));
  const tooltipNames: string[] = option.series.map((series: any) => series._displayName || series.name);
  option.legend.formatter = (name: string) => {
    const text = seriesNames.get(name) || name;
    return verticalFunnelLegend ? text.replace(/\{(?=[a-zA-Z0-9_]+\|[^}]*\})/g, '{\u2060') : text;
  };
  const primary = c.measure || '', dimension = c.dimension || '';
  const formatted = (value: unknown, field: string) => c.fieldFormats ? formatField(value, c.fieldFormats[field]) : value == null ? 'NULL' : typeof value === 'number' ? formatValue(value, c.format) : String(value);
  const metricValue = (value: unknown, field: string) => metricFormat(c, field) ? formatField(value, metricFormat(c, field)) : formatted(value, field);
  const category = (value: unknown, field: string) => categoryLabels.get(String(value)) ?? (value == null || value === 'NULL' ? 'NULL' : formatted(c.fieldFormats?.[field] && c.fieldFormats[field].kind !== 'text' ? Number(value) : value, field));
  const labelValue = (value: unknown, field: string) => {
    const format = metricFormat(c, field);
    const setting = c.labelUnit || 'auto';
    if (setting === 'none' || typeof value !== 'number' || format?.format === 'percent' || (!format && c.format === 'percent')) return metricValue(value, field);
    const magnitude = Math.abs(value);
    const unit = setting === 'auto' ? magnitude >= 1e9 ? 'b' : magnitude >= 1e6 ? 'm' : magnitude >= 1e3 ? 'k' : 'none' : setting;
    if (unit === 'none') return metricValue(value, field);
    const divisor = { k: 1e3, m: 1e6, b: 1e9 }[unit];
    return formatField(value / divisor, { kind: 'decimal', format: 'number', decimals: c.labelUnitDecimals || 1, rounding: format?.rounding }) + unit.toUpperCase();
  };
  // Value axes follow the data label unit (K / M / B). "Auto" picks one unit per axis from the largest plotted value,
  // so every tick shares it; ticks and percentages drop trailing zeros (10% rather than 10.0%).
  const trimZeros = (text: string) => text.replace(/\.(\d*?)0+(?!\d)/, (_match, digits: string) => digits ? '.' + digits : '');
  const axisUnits = new Map<string, string>();
  const axisUnit = (field: string) => {
    const setting = c.labelUnit || 'auto';
    if (setting !== 'auto') return setting;
    if (!axisUnits.has(field)) {
      const totals = new Map<string, number>();
      rows.forEach(row => { const value = Number(row[field]); if (!Number.isFinite(value)) return; const key = c.stacked ? String(row[dimension]) : String(totals.size); totals.set(key, (totals.get(key) || 0) + Math.abs(value)); });
      const magnitude = Math.max(0, ...totals.values());
      axisUnits.set(field, magnitude >= 1e9 ? 'b' : magnitude >= 1e6 ? 'm' : magnitude >= 1e3 ? 'k' : 'none');
    }
    return axisUnits.get(field)!;
  };
  const axisValue = (value: number, field: string) => {
    const format = metricFormat(c, field);
    const percent = format?.format === 'percent' || (!format && c.format === 'percent');
    const unit = percent || typeof value !== 'number' ? 'none' : axisUnit(field);
    if (unit === 'none') { const text = metricValue(value, field); return percent ? trimZeros(text) : text; }
    if (value === 0) return '0';
    const divisor = { k: 1e3, m: 1e6, b: 1e9 }[unit as 'k' | 'm' | 'b'];
    return trimZeros(formatField(value / divisor, { kind: 'decimal', format: 'number', decimals: Math.max(c.labelUnitDecimals || 1, 3), rounding: format?.rounding })) + unit.toUpperCase();
  };
  const cartesian = ['bar', 'line', 'area', 'mixed'].includes(c.type);
  const count = Math.max(1, ...option.series.map((series: any) => series.data?.length || 1));
  const metricCount = cartesian ? option.series.length : 1;
  const labels = rows.flatMap(row => (c.measures || [primary, c.secondMeasure].filter(Boolean) as string[]).map(field => labelValue(row[field], field)));
  // ponytail: non-browser callers use a 7px glyph estimate; the live chart supplies canvas text measurements.
  const longest = labels.reduce((a, b) => b.length > a.length ? b : a, '');
  const textWidth = Math.max(12, size.measureText ? size.measureText(longest) : longest.length * 7);
  const span = Math.max(1, c.horizontal ? size.height - 80 : size.width - 95);
  const stride = !c.labelDensity || c.labelDensity === 'auto' ? Math.max(1, Math.ceil(count * metricCount * (c.horizontal ? 18 : textWidth + 10) / span)) : c.labelDensity === 'all' ? 1 : Number(c.labelDensity) + 1;
  const numberAxis = c.horizontal ? option.xAxis : option.yAxis;
  if (Array.isArray(numberAxis)) numberAxis.forEach((axis, index) => {
    const field = option.series.find((series: any) => series[c.horizontal ? 'xAxisIndex' : 'yAxisIndex'] === index)?._field || primary;
    axis.axisLabel = { formatter: (value: number) => axisValue(value, field) };
  });
  if (numberAxis?.type === 'value') numberAxis.axisLabel = { ...numberAxis.axisLabel, formatter: (value: number) => c.type === 'histogram' ? formatField(value, { kind: 'integer', format: 'number', decimals: 0 }) : axisValue(value, primary) };
  const categoryAxis = c.horizontal ? option.yAxis : option.xAxis;
  if (categoryAxis?.type === 'category' && c.type !== 'histogram') categoryAxis.axisLabel = { ...categoryAxis.axisLabel, formatter: (value: unknown) => category(value, dimension) };
  if (c.type === 'scatter') {
    option.xAxis.axisLabel = { formatter: (value: number) => formatted(value, dimension) };
    option.yAxis.axisLabel = { formatter: (value: number) => formatted(value, primary) };
  }
  const narrow = size.width < 720;
  if (c.type === 'heatmap') option.yAxis.axisLabel = { hideOverlap: narrow, formatter: (value: unknown) => category(value, c.secondDimension || '') };
  if (option.visualMap && c.palette) option.visualMap.inRange = { color: ['#f1f5f9', chartColors(c)[0]] };
  if (option.visualMap) option.visualMap.formatter = (value: number) => metricValue(value, primary);
  if (c.type === 'histogram') option.xAxis.axisLabel = { formatter: (value: unknown) => String(value).includes('–') ? String(value).split('–').map(part => formatted(Number(part), primary)).join('–') : formatted(Number(value), primary) };
  // "全部显示" is honored at any chart width; the other fixed densities fall back to auto on narrow charts.
  const showAllAxisLabels = c.axisLabelDensity === 'all';
  const autoDensity = (narrow && !showAllAxisLabels) || !c.axisLabelDensity || c.axisLabelDensity === 'auto';
  if (categoryAxis?.type === 'category') categoryAxis.axisLabel = { ...categoryAxis.axisLabel, hideOverlap: autoDensity, rotate: c.axisLabelRotate && !c.horizontal ? 45 : 0, interval: autoDensity ? 'auto' : c.axisLabelDensity === 'all' ? 0 : Number(c.axisLabelDensity) };
  if (c.axisLabelRotate && option.grid) option.grid.bottom = Math.max(Number(option.grid.bottom) || 55, 95);
  let groupLabelSeries: any, labelOffset = 30;
  if (axisGroups && groupSpans.length && categoryAxis?.type === 'category' && option.grid) {
    const groups = axisGroups;
    categoryAxis.axisLabel = { ...categoryAxis.axisLabel, formatter: (value: unknown) => groups.gaps.has(String(value)) ? '' : groups.inner.get(String(value)) ?? category(value, dimension) };
    categoryAxis.axisTick = { show: false };
    labelOffset = c.axisLabelRotate ? 75 : 30;
    option.grid.bottom = (Number(option.grid.bottom) || 55) + 22;
    // Added after the per-series label / tooltip setup below, which must not touch this helper series.
    groupLabelSeries = {
      type: 'custom', silent: true, clip: false, z: 0, tooltip: { show: false },
      data: groupSpans.map(span => [span.from, span.to]), encode: { x: [0, 1], y: [], tooltip: [] },
      renderItem: (params: any, api: any) => {
        const span = groupSpans[params.dataIndex], grid = params.coordSys;
        const first = api.coord([0, 0])[0], step = categoryAxis.data.length > 1 ? api.coord([1, 0])[0] - first : grid.width;
        return { type: 'text', style: { x: first + (span.from + span.to) / 2 * step, y: grid.y + grid.height + labelOffset, text: span.label, fill: '#1f2937', fontSize: 12, fontWeight: 700, align: 'center', verticalAlign: 'middle',
          ...(narrow ? { width: Math.max(0, (span.to - span.from + 1) * Math.abs(step) - 6), overflow: 'truncate' } : {}),
        } };
      },
    };
  }
  // Weekends are drawn like a date-range annotation (shaded band + dashed edges), without a label pill.
  let weekendSeries: any;
  if (c.highlightWeekends && option.xAxis?.type === 'category') {
    const weekend = (option.xAxis.data as unknown[]).map(value => {
      if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:$|T)/.test(value)) return false;
      const day = new Date(value.slice(0, 10) + 'T00:00:00Z').getUTCDay();
      return day === 6 || day === 0;
    });
    const weekendSpans: [number, number][] = [];
    weekend.forEach((on, index) => { if (!on) return; const last = weekendSpans[weekendSpans.length - 1]; if (last && last[1] === index - 1) last[1] = index; else weekendSpans.push([index, index]); });
    if (weekendSpans.length) weekendSeries = {
      type: 'custom', silent: true, clip: false, z: 0, tooltip: { show: false },
      data: weekendSpans, encode: { x: [0, 1], y: [], tooltip: [] },
      renderItem: (params: any, api: any) => {
        const [from, to] = weekendSpans[params.dataIndex], grid = params.coordSys;
        const first = api.coord([0, 0])[0], step = weekend.length > 1 ? api.coord([1, 0])[0] - first : grid.width;
        const coordinate = (position: number) => Math.max(grid.x, Math.min(grid.x + grid.width, first + position * step));
        const left = coordinate(Math.min(from, to) - .5), right = coordinate(Math.max(from, to) + .5);
        const color = '#22c55e', edge = (x: number) => ({ type: 'line', shape: { x1: x, x2: x, y1: grid.y, y2: grid.y + grid.height }, style: { stroke: color, lineWidth: 1, lineDash: [4, 3], opacity: .7 } });
        return { type: 'group', children: [{ type: 'rect', shape: { x: left, y: grid.y, width: right - left, height: grid.height }, style: { fill: color, opacity: .09 } }, edge(left), edge(right)] };
      },
    };
  }
  const labelStyle = { color: '#202738', fontWeight: 'normal', textBorderColor: '#fff', textBorderWidth: 3 };
  const labelPosition = c.labelPosition === 'center' ? 'inside' : c.labelPosition && c.labelPosition !== 'auto' ? c.labelPosition : undefined;
  const hideOverlap = !c.labelDensity || c.labelDensity === 'auto';
  // Combo charts: bar values sit inside the bar top so they don't cover the line's points and labels above.
  const barLabelPosition = c.type === 'mixed' && option.series.some((series: any) => series.type === 'line') ? (c.horizontal ? 'insideRight' : 'insideTop') : 'outside';
  type LabelRect = { x: number; y: number; width: number; height: number };
  const placedLabels = new Map<string, LabelRect>();
  const layoutLabel = (params: { seriesIndex: number; dataIndex: number; text: string; labelRect: LabelRect }) => {
    if (!params.text) return { hideOverlap };
    const key = `${params.seriesIndex}:${params.dataIndex}`;
    // ECharts reuses the callback on resize; a repeated label starts a new layout pass.
    if (placedLabels.has(key)) placedLabels.clear();
    const rect = { ...params.labelRect };
    const axis = c.horizontal ? 'x' : 'y', length = c.horizontal ? 'width' : 'height';
    const cross = c.horizontal ? 'y' : 'x', breadth = c.horizontal ? 'height' : 'width';
    const limit = Math.max(4, (c.horizontal ? size.width - 4 : size.height - 55) - rect[length]);
    const preferred = Math.max(4, Math.min(limit, rect[axis]));
    // shortcut: scans placed labels; use a spatial index if dense charts make layout slow.
    const blockers = [...placedLabels.values()].filter(other => rect[cross] < other[cross] + other[breadth] + 4 && rect[cross] + rect[breadth] + 4 > other[cross]);
    const candidates = [preferred, ...blockers.flatMap(other => [other[axis] - rect[length] - 4, other[axis] + other[length] + 4])]
      .filter(value => value >= 4 && value <= limit).sort((a, b) => Math.abs(a - preferred) - Math.abs(b - preferred));
    rect[axis] = candidates.find(value => blockers.every(other => value + rect[length] + 4 <= other[axis] || value >= other[axis] + other[length] + 4)) ?? preferred;
    placedLabels.set(key, rect);
    return rect[axis] === params.labelRect[axis] ? { hideOverlap } : { x: rect.x, y: rect.y, align: 'left', verticalAlign: 'top', hideOverlap };
  };
  option.series.forEach((series: any) => {
    const labelIndices = c.labelLimit ? new Set(series.data.map((value: unknown, index: number) => value == null ? -1 : index).filter((index: number) => index >= 0).slice(0, c.labelLimit)) : undefined;
    const field = series._field || primary;
    delete series._field;
    delete series._displayName; delete series._legendName; delete series._keepColor; delete series._group; delete series._metricIndex;
    const valueText = (value: any, label = false): string => {
      const metric = label ? labelValue : metricValue;
      if (c.type === 'histogram') return label ? labelValue(value, field) : formatField(value, { kind: 'integer', format: 'number', decimals: 0 });
      if (c.type === 'candlestick' && Array.isArray(value)) return (c.measures || []).map((measure, index) => metric(value[value.length - 4 + index], measure)).join(', ');
      if (Array.isArray(value)) {
        if (c.type === 'heatmap') return metric(value[2], field);
        if (c.type === 'scatter') return label ? [labelValue(value[0], dimension), labelValue(value[1], field), ...(c.secondMeasure ? [labelValue(value[2], c.secondMeasure)] : [])].join(', ') : [formatted(value[0], dimension), formatted(value[1], field), ...(c.secondMeasure ? [formatted(value[2], c.secondMeasure)] : [])].join(', ');
        if (c.type === 'waterfall') return metric(value[2] - value[1], field);
        return value.map(item => metric(item, field)).join(', ');
      }
      return metric(value, field);
    };
    series.tooltip = { ...series.tooltip, valueFormatter: (value: any) => valueText(value) };
    if (c.type === 'candlestick') series.tooltip.formatter = (params: any) => category(params.name, dimension) + '\n' + ['开盘', '收盘', '最低', '最高'].map((label, index) => translate(locale, label) + ': ' + metricValue(params.data[index], c.measures?.[index] || primary)).join('\n');
    if (cartesian) series.tooltip.formatter = (params: any) => category(params.name, dimension) + '\n' + (tooltipNames[params.seriesIndex] ?? params.seriesName) + ': ' + valueText(params.value);
    if (c.type === 'scatter') series.tooltip.formatter = (params: any) => [
      ...(c.legendField ? [tooltipNames[params.seriesIndex] ?? params.seriesName] : []),
      fieldLabel(c, dimension) + ': ' + formatted(params.value[0], dimension),
      fieldLabel(c, field) + ': ' + formatted(params.value[1], field),
      ...(c.secondMeasure ? [fieldLabel(c, c.secondMeasure) + ': ' + formatted(params.value[2], c.secondMeasure)] : []),
    ].join('\n');
    series.labelLayout = labelPosition ? { hideOverlap } : cartesian || c.type === 'scatter' ? layoutLabel : { ...series.labelLayout, moveOverlap: c.horizontal ? 'shiftX' : 'shiftY', hideOverlap };
    series.labelLine = { ...series.labelLine, show: true, lineStyle: { ...series.labelLine?.lineStyle, color: '#8790a4', width: 1 } };
    series.label = { ...series.label, ...labelStyle, show: showLabels, ...(labelPosition ? { position: labelPosition } : series.type === 'bar' ? { position: barLabelPosition } : {}), formatter: (params: any) => {
      if (labelIndices && !labelIndices.has(params.dataIndex)) return '';
      if ((cartesian || (c.labelDensity && c.labelDensity !== 'auto')) && (params.dimensionIndex ?? params.dataIndex) % stride !== 0) return '';
      if (['tree', 'treemap', 'sunburst'].includes(c.type)) return showLabels ? params.name + ': ' + valueText(params.value, true) : params.name;
      if (c.type === 'pie' && (c.piePercent ?? c.legendPercent)) return `${valueText(params.value, true)} (${formatField(Number(params.percent || 0) / 100, { kind: 'decimal', format: 'percent', decimals: 1 })})`;
      return valueText(params.value, true);
    } };
    if (c.type === 'candlestick' && showLabels) {
      const candleStride = !c.labelDensity || c.labelDensity === 'auto' ? Math.max(1, Math.ceil(series.data.length * (textWidth + 20) / Math.max(1, size.width - 95))) : stride;
      series.markPoint = {
        silent: true, symbol: 'circle', symbolSize: 0,
        label: { ...series.label, position: labelPosition || 'inside', align: 'center', formatter: (params: any) => labelValue(params.value, params.name) },
        data: series.data.flatMap((values: (number | null)[], index: number) => index % candleStride || (labelIndices && !labelIndices.has(index)) || values.some(value => value === null || !Number.isFinite(value)) ? [] : values.map((value, metricIndex) => ({ coord: [index, value], value, name: c.measures?.[metricIndex] || primary }))),
      };
    }
    if (c.type === 'waterfall' && showLabels) {
      const renderItem = series.renderItem;
      series.renderItem = (params: any, api: any) => {
        const shape = renderItem(params, api);
        shape.textContent = { type: 'text', style: { ...labelStyle, text: series.label.formatter({ dataIndex: params.dataIndex, value: [api.value(0), api.value(1), api.value(2)] }), fill: labelStyle.color, stroke: labelStyle.textBorderColor, lineWidth: labelStyle.textBorderWidth } };
        shape.textConfig = { position: labelPosition || 'top' };
        return shape;
      };
    }
    if (c.type === 'gauge') { series.detail = { ...series.detail, ...labelStyle, formatter: (value: number) => labelValue(value, field) }; series.axisLabel = { ...series.axisLabel, formatter: (value: number) => metricValue(value, field) }; }
  });
  if (c.axisHover && option.xAxis && option.yAxis) {
    const axis = option.yAxis.type === 'category' && option.xAxis.type !== 'category' ? 'y' : 'x';
    option.tooltip = { ...option.tooltip, trigger: 'axis', axisPointer: { axis, type: 'line' }, formatter: (items: any[]) => {
      if (!items.length) return '';
      const heading = c.type === 'histogram' ? items[0].axisValueLabel : category(items[0].axisValue, dimension);
      return [heading, ...items.map(item => (tooltipNames[item.seriesIndex] ?? item.seriesName) + ': ' + option.series[item.seriesIndex].tooltip.valueFormatter(item.value))].join('\n');
    } };
  }
  if (c.baselines?.length && baselineAxisCharts.includes(c.type) && option.xAxis && option.yAxis) {
    const series = option.series.find((item: any) => item._field === c.measure) || option.series[0];
    const horizontal = option.yAxis.type === 'category';
    const axes = horizontal ? option.xAxis : option.yAxis;
    const axis = Array.isArray(axes) ? axes[(horizontal ? series.xAxisIndex : series.yAxisIndex) || 0] : axes;
    if (axis?.type === 'value') {
      const values = c.baselines.map(baseline => baseline.value);
      axis.dataMin = minimumOf(values);
      axis.dataMax = maximumOf(values);
      series.markLine = {
        symbol: 'none', precision: -1,
        tooltip: { show: true, trigger: 'item', formatter: ({ name }: { name: string }) => name },
        lineStyle: { color: '#64728a', type: 'dashed' },
        label: { show: true, position: 'insideEndTop', formatter: ({ name }: { name: string }) => name },
        data: c.baselines.map(baseline => ({ [horizontal ? 'xAxis' : 'yAxis']: baseline.value, name: formatBaseline(baseline, locale) })),
      };
    }
  }
  if (groupLabelSeries) option.series.push(groupLabelSeries);
  if (weekendSeries) option.series.push(weekendSeries);
  // Category labels fit the space available automatically: longer ones end in "…" and show the full text on hover
  // (ChartView). Vertical charts give each label its category slot (at least 60px, so short dates are never cut and
  // dense axes still thin out by interval); horizontal charts give the left labels up to 30% of the width (≤ 160px)
  // and size the left margin to the labels actually shown, so bars start right after them.
  if (categoryAxis?.type === 'category' && typeof categoryAxis.axisLabel?.formatter === 'function' && option.grid) {
    const full = categoryAxis.axisLabel.formatter as (value: unknown) => string;
    const measure = (text: string) => size.measureText ? size.measureText(text) : Array.from(text).length * 7;
    const texts: string[] = (categoryAxis.data || []).map((value: unknown) => String(full(value) ?? ''));
    const longestText = Math.max(0, ...texts.map(measure));
    let limit: number;
    if (c.horizontal) {
      limit = Math.max(40, showAllAxisLabels ? size.width * .45 : Math.min(160, size.width * .3));
      option.grid.left = Math.min(limit, longestText) + 16;
    } else if (showAllAxisLabels) {
      // "全部显示": every category keeps its label in full. Labels wider than their slot are tilted (45°, or 90° when
      // the slots are too tight for a tilted line) and the bottom margin grows to fit them; only labels longer
      // than ~40% of the chart height end in "…" (full text on hover).
      const plot = size.width - (Number(option.grid.left) || 65) - (Number(option.grid.right) || 30);
      const slot = plot / Math.max(1, texts.length) - 6;
      const angle = c.axisLabelRotate ? 45 : longestText <= slot ? 0 : slot < 18 ? 90 : 45;
      const sin = Math.sin(angle * Math.PI / 180);
      limit = angle ? Math.min(longestText, Math.max(60, size.height * .4 / sin)) : Math.max(60, slot);
      categoryAxis.axisLabel.rotate = angle;
      if (angle) {
        const extent = Math.ceil(limit * sin + 14);
        if (groupLabelSeries) labelOffset = extent + 18;
        option.grid.bottom = Math.max(Number(option.grid.bottom) || 55, extent + 25 + (groupLabelSeries ? 22 : 0));
      }
    } else if (c.axisLabelRotate) limit = 120;
    else {
      const plot = size.width - (Number(option.grid.left) || 65) - (Number(option.grid.right) || 30);
      limit = Math.max(60, plot / Math.max(1, texts.length) - 6);
    }
    categoryAxis.axisLabel = { ...categoryAxis.axisLabel, triggerEvent: true, width: limit, overflow: 'truncate', ellipsis: '…' };
    option._axisFullLabel = (value: unknown) => { const text = String(full(value) ?? ''); return measure(text) > limit ? text : ''; };
  }
  if (c.annotations?.length && option.xAxis?.type === 'category' && !c.horizontal) {
    // Day or month categories (2026-01-15, 2026/1/15, 2026-01): a month stands for its first day, so daily
    // annotations still land inside the month bucket on monthly charts.
    // Numeric annotations (start / end are numbers) mark numeric categories such as day offsets -7 … 28.
    const numericAnnotations = c.annotations.some(item => typeof item.start === 'number' || typeof item.end === 'number');
    const annotationItems = c.annotations.filter(item => [item.start, item.end].every(value => value == null || (typeof value === 'number') === numericAnnotations));
    const bound = (value: string | number) => typeof value === 'number' ? value : Date.parse(value);
    const boundText = (value: string | number | null) => value == null ? '…' : typeof value === 'number' ? category(value, c.dimension || '') : value;
    const dates = option.xAxis.data.map((value: unknown) => {
      if (numericAnnotations) return typeof value === 'number' ? value : typeof value === 'string' && /^\s*[+-]?\d+(\.\d+)?\s*$/.test(value) ? Number(value) : NaN;
      const match = typeof value === 'string' ? /^\s*(\d{4})[-/.](\d{1,2})(?:[-/.](\d{1,2}))?(?:\s*$|[T ])/.exec(value) : null; return match ? Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3] || 1)) : NaN;
    });
    const ascending = dates.every((value: number, index: number) => Number.isFinite(value) && (!index || value >= dates[index - 1]));
    const descending = dates.every((value: number, index: number) => Number.isFinite(value) && (!index || value <= dates[index - 1]));
    if (dates.length && (ascending || descending)) {
      const minimum = dates[ascending ? 0 : dates.length - 1], maximum = dates[ascending ? dates.length - 1 : 0];
      const chronological = dates.map((date: number, index: number) => ({ date, index })).sort((a: any, b: any) => a.date - b.date);
      // The last point stands for its whole bucket (e.g. 10-01 = all of October), so annotations starting inside it still show.
      const lastBucketEnd = numericAnnotations ? maximum : maximum + Math.max(0, chronological.length > 1 ? maximum - chronological[chronological.length - 2].date - 864e5 : 0);
      const positionAt = (date: number) => {
        const index = chronological.findIndex((item: any) => item.date >= date);
        if (index < 0) {
          // Past the last point: continue at the last spacing, so 10-07 sits inside the October bucket.
          const last = chronological[chronological.length - 1], before = chronological[chronological.length - 2];
          return before && last.date > before.date ? last.index + (last.index - before.index) * (date - last.date) / (last.date - before.date) : last.index;
        }
        if (index === 0) return chronological[0].index;
        const before = chronological[index - 1], after = chronological[index];
        return before.index + (after.index - before.index) * (date - before.date) / (after.date - before.date);
      };
      const lanes: number[] = [];
      // Bounds may be 0 (e.g. release day), so presence is checked with != null, never truthiness.
      // Numeric point annotations (no end, e.g. -7 Before 7d, 0 Release Date, 7 1w) shown as ranges: each one colours
      // the axis from its point up to the next annotation point (the last one to the axis end), like date ranges.
      const pointStarts = numericAnnotations ? [...new Set(annotationItems.filter(item => item.start != null && item.start === item.end).map(item => item.start as number))].sort((a, b) => a - b) : [];
      const items = c.annotationStyle === 'start' || !numericAnnotations ? annotationItems : annotationItems.map(item => item.start != null && item.start === item.end ? { ...item, end: pointStarts.find(value => value > (item.start as number)) ?? Math.max(maximum, item.start as number) } : item);
      const spans = items.flatMap((item, index) => {
        const single = item.start != null && item.start === item.end;
        const start = item.start != null ? bound(item.start) : minimum, end = c.annotationStyle === 'start' ? start : item.end != null ? bound(item.end) : maximum;
        if (end < minimum || start > lastBucketEnd) return [];
        // Numeric categories are exact points, so a start line sits on its category, not on the bucket's left edge.
        const edge = single && c.annotationStyle !== 'start' || numericAnnotations && c.annotationStyle === 'start' ? 0 : .5 * (ascending ? 1 : -1);
        const sharedStart = item.start != null && items.some(other => other !== item && (c.annotationStyle === 'start' ? (other.start == null || other.start <= item.start!) && (other.end == null || other.end >= item.start!) : other.end === item.start));
        const sharedEnd = item.end != null && items.some(other => other !== item && other.start === item.end);
        const from = positionAt(Math.max(minimum, start)) - (sharedStart ? 0 : edge), to = c.annotationStyle === 'start' ? from : positionAt(Math.min(lastBucketEnd, end)) + (sharedEnd ? 0 : edge);
        return [{ ...item, startBoundary: start, endBoundary: end, from: Math.min(from, to), to: Math.max(from, to), color: chartColors(c)[index % chartColors(c).length], lane: 0 }];
      }).sort((a, b) => a.from - b.from || a.to - b.to);
      // Lanes are assigned by each label's estimated pixel extent (like a wrapped legend), so labels of nearby
      // annotations go to separate rows instead of overlapping; range pills widen to fit their full label.
      const plotLeft = Number(option.grid.left) || 65, plot = Math.max(1, size.width - plotLeft - (Number(option.grid.right) || 30));
      const gap = option.xAxis.boundaryGap !== false;
      const xAt = (position: number) => plotLeft + (gap ? (position + .5) * plot / dates.length : position * plot / Math.max(1, dates.length - 1));
      const textWidth = (text: string) => Math.ceil((size.measureText ? size.measureText(text) : Array.from(text).length * 7) * 1.1);
      const extents = new Map(spans.map(span => {
        const point = c.annotationStyle === 'start' || span.start != null && span.start === span.end;
        const width = textWidth(span.label) + (point ? 8 : 12), from = xAt(span.from), to = xAt(span.to), center = (from + to) / 2;
        const half = Math.max(point ? 0 : to - from, width) / 2;
        // Keep labels inside the plot, as drawn.
        const left = Math.max(plotLeft, Math.min(plotLeft + plot - 2 * half, center - half));
        return [span, [left, left + 2 * half]] as const;
      }));
      [...spans].sort((a, b) => extents.get(a)![0] - extents.get(b)![0]).forEach(span => {
        const [left, right] = extents.get(span)!;
        let lane = lanes.findIndex(end => end <= left + .5);
        if (lane < 0) lane = lanes.length;
        lanes[lane] = right; span.lane = lane;
      });
      const laneHeight = 23;
      // shortcut: keep at least 60px for the plot; compact cards may hide excess annotation lanes.
      const visibleLanes = Math.max(0, Math.min(lanes.length, Math.floor((size.height - 140) / laneHeight)));
      if (visibleLanes) {
        option.grid.top = Math.max(Number(option.grid.top) || 25, 8 + visibleLanes * laneHeight);
        option.series.push({
          type: 'custom', silent: false, clip: false, z: 0, tooltip: { show: true, trigger: 'item', renderMode: 'richText', borderRadius: 6, formatter: (params: any) => { const span = spans[params.dataIndex]; return [span.label, span.start != null && span.start === span.end ? boundText(span.start) : `${boundText(span.start)} – ${boundText(span.end)}`, span.comment].filter(Boolean).join('\n'); } },
          data: spans.map(span => [span.from, span.to]), encode: { x: [0, 1], y: [], tooltip: [] },
          renderItem: (params: any, api: any) => {
            const span = spans[params.dataIndex], grid = params.coordSys;
            const first = api.coord([0, 0])[0];
            const step = dates.length > 1 ? api.coord([1, 0])[0] - first : grid.width;
            const coordinate = (position: number) => Math.max(grid.x, Math.min(grid.x + grid.width, first + position * step));
            if (c.annotationStyle === 'start' || span.start != null && span.start === span.end) {
              const date = span.start != null ? bound(span.start) : NaN;
              if (!Number.isFinite(date) || date < minimum || date > lastBucketEnd) return { type: 'group', children: [] };
              const x = coordinate(c.annotationStyle === 'start' ? span.from : positionAt(date));
              return { type: 'group', children: [
                { type: 'line', shape: { x1: x, x2: x, y1: grid.y, y2: grid.y + grid.height }, style: { stroke: span.color, lineWidth: 1, lineDash: [4, 3] } },
                ...(span.lane < visibleLanes ? [{ type: 'text', style: { x: Math.max(grid.x + textWidth(span.label) / 2, Math.min(grid.x + grid.width - textWidth(span.label) / 2, x)), y: 18 + span.lane * laneHeight, text: span.label, fill: span.color, fontSize: 12, align: 'center', verticalAlign: 'middle' } }] : []),
              ] };
            }
            const leftBound = ascending ? span.startBoundary : span.endBoundary, rightBound = ascending ? span.endBoundary : span.startBoundary;
            const x = leftBound >= minimum && leftBound <= lastBucketEnd ? coordinate(span.from) : grid.x;
            const right = rightBound >= minimum && rightBound <= lastBucketEnd ? coordinate(span.to) : grid.x + grid.width;
            const width = right - x, top = 8 + span.lane * laneHeight;
            const pill = Math.min(grid.width, Math.max(width, textWidth(span.label) + 12)), pillX = Math.max(grid.x, Math.min(grid.x + grid.width - pill, x + width / 2 - pill / 2));
            const children: any[] = [{ type: 'rect', shape: { x, y: grid.y, width, height: grid.height }, style: { fill: span.color, opacity: .09 } }];
            if (span.lane < visibleLanes) children.push(
              { type: 'rect', shape: { x: pillX, y: top, width: pill, height: 20, r: 3 }, style: { fill: span.color, opacity: .18 } },
              { type: 'text', style: { x: pillX + pill / 2, y: top + 10, text: span.label, fill: span.color, fontSize: 12, fontWeight: 600, align: 'center', verticalAlign: 'middle', width: Math.max(0, pill - 8), overflow: 'truncate' } },
            );
            for (const [edgeValue, boundaryX] of [[ascending ? span.start : span.end, x], [ascending ? span.end : span.start, right]] as const) {
              if (edgeValue != null && bound(edgeValue) >= minimum && bound(edgeValue) <= lastBucketEnd) children.push({ type: 'line', shape: { x1: boundaryX, x2: boundaryX, y1: grid.y, y2: grid.y + grid.height }, style: { stroke: span.color, lineWidth: 1, lineDash: [4, 3], opacity: .7 } });
            }
            return { type: 'group', children };
          },
        });
      }
    }
  }
  // Bottom legend layout. ECharts packs items left to right (25px icon + 5px + text, 10px gaps). A legend that fits
  // in one row keeps the ECharts default (and the default plot bottom). One that wraps gets an explicit content width
  // with a 12px margin on both sides, leaving room for the "Reset" selector that ChartView appends while some series
  // are hidden; otherwise the centred box overflows the left edge. Each extra row moves the plot bottom up by one
  // legend row. Recomputed on every render, so removing the legend or widening the card restores the default bottom.
  if (option.legend?.show && option.legend.orient !== 'vertical' && option.grid) {
    const measure = (text: string) => size.measureText ? size.measureText(text) : Array.from(text).length * 7;
    const layoutRows = (legend: any, data: unknown[], selector: number) => {
      const names = [...new Set<string>(data.map((item: any) => String(item && typeof item === 'object' ? item.name : item)))];
      const itemWidths = names.map(name => 30 + measure(String(option.legend.formatter(name) ?? '')));
      const oneRow = itemWidths.reduce((sum, width) => sum + width, 0) + 10 * Math.max(0, itemWidths.length - 1);
      if (oneRow + selector <= size.width - 10) return 1;
      const content = Math.max(60, size.width - 34 - selector);
      let rowsUsed = 1, x = 0;
      itemWidths.forEach(width => {
        if (x > 0 && x + width > content) { rowsUsed++; x = 0; }
        x += width + 10;
      });
      legend.width = content;
      return rowsUsed;
    };
    const selector = size.legendReset ? measure(translate(locale, '重置')) + 20 + 10 : 0;
    const rowsUsed = layoutRows(option.legend, option.legend.data || legendObjects.map((item: any) => item.name).filter((name: unknown) => name != null), selector);
    // A second (shade) legend sits on its own row(s) below the first and adds them to the plot bottom.
    let extraRows = rowsUsed - 1;
    if (shadeLegend) {
      const second: any = { data: shadeLegend.metrics.map(name => ({ name, icon: 'roundRect' })), bottom: 0 };
      const secondRows = layoutRows(second, second.data, 0);
      option.legend.bottom = secondRows * 24;
      option._secondLegend = second;
      option._legendGroups = [shadeLegend.groups, shadeLegend.metrics];
      option._legendCombos = shadeLegend.combos;
      extraRows += secondRows;
    }
    if (extraRows > 0) option.grid.bottom = (Number(option.grid.bottom) || 55) + extraRows * 24;
  }
  return option;
}

