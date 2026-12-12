import { getChartLocale, translate, useChartLanguage } from '../i18n';
import { useEffect, useId, useRef, useState } from 'react';
import * as echarts from 'echarts';
import { ChartConfig } from './registry';
import { optionFor, Row } from './options';
import { chartColors } from './palettes';
import { formatChartField as fieldValue, metricFormat, type FieldFormat } from '../fieldDisplay';
import { ChartDescription } from '../ChartDescription';
export function ChartView({ config, rows, page = 0, pageSize = 10, onPageChange, animate = true }: { config: ChartConfig; rows: Row[]; page?: number; pageSize?: number; onPageChange?: (page: number) => void; animate?: boolean }) {
  const { locale: defaultLocale } = useChartLanguage();
  const locale = config.locale || defaultLocale;
  const ref = useRef<HTMLDivElement>(null), [error, setError] = useState('');
  const mapName = useId();
  const latest = useRef({ config, rows, animate }); latest.current = { config, rows, animate };
  const t = (text: string, ...values: unknown[]) => translate(latest.current.config.locale || getChartLocale(), text, values);
  const formatField = (value: unknown, format?: FieldFormat) => fieldValue(value, format, locale);
  const updateChart = useRef<() => void>();
  useEffect(() => {
    if (!ref.current || ['kpi', 'table'].includes(config.type)) return;
    let chart: echarts.ECharts | undefined;
    let selected: Record<string, boolean> | undefined;
    let legendScrollIndex = 0;
    let legendGroups: string[][] | undefined;
    let axisFullLabel: ((value: unknown) => string) | undefined;
    const context = document.createElement('canvas').getContext('2d');
    if (context) context.font = '12px sans-serif';
    const node = ref.current;
    let width = 0, height = 0;
    let registeredMap: ChartConfig['mapGeoJSON'];
    const update = () => {
      if (!chart || !node.clientWidth || !node.clientHeight) { width = height = 0; return; }
      if (width !== node.clientWidth || height !== node.clientHeight) {
        width = node.clientWidth; height = node.clientHeight;
        chart.resize();
      }
      const { config, rows } = latest.current;
      if (config.type === 'map' && config.mapGeoJSON && registeredMap !== config.mapGeoJSON) {
        echarts.registerMap(mapName, config.mapGeoJSON as any);
        registeredMap = config.mapGeoJSON;
      }
      // The "Reset" selector exists only while some series are hidden, so it never takes legend space otherwise.
      const partial = !!selected && Object.values(selected).some(value => !value);
      const option = optionFor(config, rows, mapName, { width: chart.getWidth(), height: chart.getHeight(), measureText: context ? text => context.measureText(text).width : undefined, legendReset: partial });
      if (!latest.current.animate) (option as { animation?: boolean }).animation = false;
      axisFullLabel = option._axisFullLabel; delete option._axisFullLabel;
      if (selected) option.legend.selected = selected;
      if (option.legend.orient === 'vertical') option.legend.scrollDataIndex = legendScrollIndex;
      else option.legend.left = 'center';
      option.legend.selector = partial ? [{ type: 'all', title: t('重置') }] : false;
      option.legend.selectorPosition = 'end';
      const style = getComputedStyle(document.documentElement);
      const legendFont = { fontFamily: style.fontFamily, fontSize: 12, color: style.getPropertyValue('--ui-text').trim() };
      option.legend.textStyle = { ...option.legend.textStyle, ...legendFont };
      option.legend.selectorLabel = { ...legendFont, opacity: partial ? 1 : 0, backgroundColor: '#fff', borderColor: style.getPropertyValue('--ui-border').trim(), borderWidth: 1, borderRadius: 5, padding: [5, 9], lineHeight: 16 };
      option.legend.emphasis = { selectorLabel: { opacity: partial ? 1 : 0, color: style.getPropertyValue('--ui-accent').trim(), backgroundColor: style.getPropertyValue('--ui-hover').trim(), borderColor: style.getPropertyValue('--ui-accent').trim() } };
      // Colour + shade legends: a series is hidden when its legend value or its metric is switched off.
      legendGroups = option._legendGroups; delete option._legendGroups;
      const combos: { name: string; group: string; metric: string }[] | undefined = option._legendCombos; delete option._legendCombos;
      const second = option._secondLegend; delete option._secondLegend;
      if (second) {
        const shown = { ...selected, ...Object.fromEntries((combos || []).filter(combo => selected?.[combo.group] === false || selected?.[combo.metric] === false).map(combo => [combo.name, false])) };
        option.legend.selected = shown;
        option.legend = [option.legend, { ...option.legend, ...second, selector: false, selected: shown }];
      }
      chart.setOption(option, true);
    };
    const observer = new ResizeObserver(() => {
      if (width !== node.clientWidth || height !== node.clientHeight) update();
    });
    try {
      setError(''); chart = echarts.init(node); updateChart.current = update; observer.observe(node);
      chart.on('legendselectchanged', (event: any) => {
        if (legendGroups) {
          // Each legend works on its own: the first click on a fully shown legend keeps only that entry, later clicks
          // toggle; a legend with nothing left shown comes back in full.
          const group = legendGroups.find(names => names.includes(event.name)) || [event.name];
          const next = { ...selected };
          if (group.every(name => next[name] !== false)) group.forEach(name => { next[name] = name === event.name; });
          else next[event.name] = next[event.name] === false;
          if (!group.some(name => next[name] !== false)) group.forEach(name => { delete next[name]; });
          selected = Object.values(next).some(value => !value) ? next : undefined;
          update();
          return;
        }
        const names = Object.keys(event.selected);
        selected = Object.fromEntries(names.map(name => [name, selected ? !!event.selected[name] : name === event.name]));
        if (!Object.values(selected).some(Boolean)) selected = undefined;
        update();
      });
      chart.on('legendscroll', (event: any) => { legendScrollIndex = event.scrollDataIndex; });
      // Truncated category axis labels: hovering shows the full text as a tooltip.
      chart.on('mouseover', (event: any) => {
        if (!ref.current || !axisFullLabel || !['xAxis', 'yAxis'].includes(event.componentType) || event.targetType !== 'axisLabel') return;
        ref.current.title = axisFullLabel(event.value);
      });
      chart.on('mouseout', (event: any) => { if (ref.current && ['xAxis', 'yAxis'].includes(event.componentType)) ref.current.title = ''; });
      chart.on('legendselectall', () => { selected = undefined; update(); });
    }
    catch (e) { setError((e as Error).message); }
    return () => { updateChart.current = undefined; observer.disconnect(); chart?.dispose(); };
  }, [config.type, mapName]);
  useEffect(() => {
    try { setError(''); updateChart.current?.(); }
    catch (e) { setError((e as Error).message); }
  }, [config, rows, locale]);
  if (config.type === 'kpi') {
    const value = rows[0]?.[config.measure || ''];
    const description = config.description?.trim();
    return <div className="metric" style={{ color: chartColors(config)[0] }}>
      <div className="metric-value">{value === null || value === undefined ? '—' : formatField(value, metricFormat(config, config.measure || ''))}</div>
      <div className="metric-title"><span>{config.title}</span>{description && <ChartDescription text={description} label={translate(locale, '图表说明')} />}</div>
    </div>;
  }
  if (config.type === 'table') { const fields = Object.keys(rows[0] || {}); return <div className="table-component"><div className="table-scroll"><table className={config.horizontal ? 'table-transposed' : undefined}>{config.horizontal ? <tbody>{fields.map(f => <tr key={f}><th scope="row">{config.fieldLabels?.[f] || f}</th>{rows.map((row, i) => <td key={i}>{formatField(row[f], config.fieldFormats?.[f])}</td>)}</tr>)}</tbody> : <><thead><tr>{fields.map(f => <th key={f}>{config.fieldLabels?.[f] || f}</th>)}</tr></thead><tbody>{rows.map((row, i) => <tr key={i}>{fields.map(f => <td key={f}>{formatField(row[f], config.fieldFormats?.[f])}</td>)}</tr>)}</tbody></>}</table></div><div className="table-pagination"><button disabled={!page} onClick={() => onPageChange?.(page - 1)}>{t("上一页")}</button><span> {t("第")} {page + 1} {t("页")} </span><button disabled={rows.length < pageSize || !!config.limit && (page + 1) * pageSize >= config.limit} onClick={() => onPageChange?.(page + 1)}>{t("下一页")}</button></div></div>; }
  return <>{error && <div role="alert">{error}</div>}<div ref={ref} className="chart-view" aria-label={`${config.title || config.type} chart`} /></>;
}
