// Experiment results on a report canvas: added from the toolbar, configured in the properties sidebar. Read-only;
// published pages load the same trimmed payload through the public route of the report.
import { useEffect, useState } from 'react';
import type { ChartConfig } from '../charts/registry';
import { type Annotation, api, offlineExport } from '../dashboard';
import { Pagination } from '../Pagination';
import { PropertyDrill } from '../PropertyDrill';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { comparisonTone, comparisonVerdict, type Comparison, type ExperimentItem, type MetricDefinitionSpec, differenceValue, localDateTime, metricValue, pageOf, pValue, percent, plain, recommendationText, roleLabels, statusLabels, type Status } from './common';
import { CiBar, TrendChart, type TrendPoint } from './ExperimentDetail';
import './experiments.css';

export type TileData = { id: string; name: string; key: string; status: Status; start: string | null; end: string | null; variants: { key: string; name: string; is_control: boolean }[];
  decision: { type: string; variant: string | null; decided_at?: string | null } | null; trend: TrendPoint[];
  result: { analysis_end: string; health: 'ok' | 'warn' | 'critical'; summary?: { recommendation: string; variant?: string; reasons: string[] }; total_units: number; units: Record<string, number>;
    control: string; settings: { test: string }; metrics: Record<string, { name: string; definition: Partial<MetricDefinitionSpec> }>; comparisons: Comparison[] } | null };
type Roles = NonNullable<ChartConfig['experimentRoles']>;

const tileRequests = new Map<string, Promise<TileData>>();
function useTile(id?: string) {
  const [data, setData] = useState<TileData | null>(null), [error, setError] = useState('');
  useEffect(() => {
    setData(null); setError('');
    if (!id) return;
    if (offlineExport) { setError(t('离线页面不显示实验结果')); return; }
    let live = true, pending = false;
    const load = async () => {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const path = `/experiments/${encodeURIComponent(id)}/tile`;
        const request = tileRequests.get(path) ?? api(path).finally(() => tileRequests.delete(path));
        tileRequests.set(path, request);
        const value = await request;
        if (live) { setData(value); setError(''); }
      } catch (e) { if (live) setError((e as Error).message); }
      finally { pending = false; }
    };
    void load();
    const timer = window.setInterval(() => void load(), 5 * 60 * 1000);
    document.addEventListener('visibilitychange', load);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', load); };
  }, [id]);
  return { data, error };
}

export function ExperimentTile({ config }: { config: ChartConfig }) {
  useLanguage();
  const [requestedPage, setPage] = useState(0);
  const frozen = config.experimentSnapshot;
  const live = useTile(frozen === undefined ? config.experimentId : undefined);
  const data = frozen === undefined ? live.data : frozen;
  const error = frozen === null ? t('实验不存在或无权查看') : frozen ? '' : live.error;
  if (!config.experimentId) return <div className="exp-tile exp-tile-empty">{t('在属性栏选择要展示的实验')}</div>;
  if (error) return <div className="exp-tile exp-tile-empty" role="alert">{error}</div>;
  if (!data) return <div className="exp-tile exp-tile-empty">{t('加载中…')}</div>;
  const result = data.result;
  if (!result) return <div className="exp-tile exp-tile-empty">{data.name} · {t('暂无结果')}</div>;
  const columns = config.experimentColumns ?? [];
  const roles: Roles = config.experimentRoles?.length ? config.experimentRoles : ['primary'];
  const critical = result.health === 'critical';
  const comparisons = result.comparisons.filter(item => roles.includes(item.role) && (!config.experimentVariant || item.variant === config.experimentVariant));
  const page = pageOf(requestedPage, comparisons.length);
  const name = (metric: string) => result.metrics[metric]?.name || metric;
  const head = <div className="exp-tile-head">
    {result.health === 'critical' ? <strong className="exp-bad" role="alert">{t('健康检查存在严重问题，结果不可信')}</strong> : <span className={`exp-recommendation exp-rec-${result.summary?.recommendation}`}>{data.decision ? `${t('决策')}：${t({ ship: '上线', no_ship: '不上线', iterate: '迭代后重测', inconclusive: '无结论' }[data.decision.type] || data.decision.type)}${data.decision.type === 'ship' && data.decision.variant ? ' ' + data.decision.variant : ''}` : recommendationText(result.summary)}</span>}
    <span className="access-muted">{t(statusLabels[data.status])} · {plain(result.total_units, 0)} {t('单元')} · {t('截止')} {localDateTime(result.analysis_end)}</span>
    <span className={`exp-severity exp-severity-${result.health}`} title={t(result.health === 'ok' ? '健康检查正常' : '健康检查有问题')}><Icon name={result.health === 'ok' ? 'health-ok' : 'health-alert'} size={16} /></span>
  </div>;
  if (config.experimentView === 'trend') {
    const options = result.comparisons.filter(item => item.lift != null && (!config.experimentVariant || item.variant === config.experimentVariant));
    const chosen = options.find(item => item.metric === config.experimentMetric) || options.find(item => item.role === 'primary') || options[0];
    return <div className="exp-tile">{head}{chosen ? <><p className="access-muted exp-tile-caption">{name(chosen.metric)} · {chosen.variant} · {t('累计相对提升')}</p><TrendChart points={data.trend} metric={chosen.metric} variant={chosen.variant} /></> : <p className="access-muted">{t('暂无结果')}</p>}</div>;
  }
  if (config.experimentView === 'forest') {
    const scale = Math.max(0.0001, ...comparisons.flatMap(item => item.ci ? [Math.abs(item.ci[0]), Math.abs(item.ci[1])] : []));
    return <div className="exp-tile">{head}<div className="exp-forest">
      {comparisons.slice(page * 10, page * 10 + 10).map(item => <div key={JSON.stringify([item.metric, item.variant])} className="exp-forest-row">
        <span title={`${t(roleLabels[item.role])} · ${item.variant}`}>{name(item.metric)}{data.variants.length > 2 && <span className="access-muted"> · {item.variant}</span>}</span>
        <CiBar ci={item.ci} estimate={item.lift} scale={scale} outcome={comparisonTone(item, critical)} />
        <span className={`exp-lift exp-${comparisonTone(item, critical)}`}>{percent(item.lift)}</span>
      </div>)}
      <div className="exp-forest-row exp-forest-axis"><span /><span><span>{percent(-scale, 1)}</span><span>0</span><span>{percent(scale, 1)}</span></span><span /></div>
    </div>{comparisons.length > 10 && <Pagination page={page} total={comparisons.length} onChange={setPage} />}</div>;
  }
  return <div className="exp-tile">{head}<div className="exp-tile-scroll"><table className="reports-table exp-table"><thead><tr><th>{t('指标')}</th>{data.variants.length > 2 && <th>{t('变体')}</th>}<th>{t('对照组')}</th><th>{t('实验组')}</th>{columns.includes('difference') && <th>{t('绝对差值')}</th>}<th>{t('相对提升')}</th><th>{t('置信区间')}</th>{columns.includes('p') && <th>{t('p 值')}</th>}{columns.includes('bayes') && <th>{t('胜出概率')}</th>}<th>{t('结论')}</th></tr></thead><tbody>
    {comparisons.slice(page * 10, page * 10 + 10).map(item => <tr key={item.metric + ':' + item.variant}>
      <td title={t(roleLabels[item.role])}>{name(item.metric)}</td>{data.variants.length > 2 && <td>{item.variant}</td>}
      <td>{metricValue(item.control?.estimate, result.metrics[item.metric]?.definition as MetricDefinitionSpec)}</td>
      <td>{metricValue(item.treatment?.estimate, result.metrics[item.metric]?.definition as MetricDefinitionSpec)}</td>
      {columns.includes('difference') && <td>{differenceValue(item.difference, result.metrics[item.metric]?.definition)}</td>}
      <td className={`exp-lift exp-${comparisonTone(item, critical)}`}>{percent(item.lift)}</td>
      <td>{item.ci ? `[${percent(item.ci[0])}, ${percent(item.ci[1])}]` : '—'}</td>
      {columns.includes('p') && <td>{pValue(item.p_adjusted ?? item.p_value)}</td>}
      {columns.includes('bayes') && <td>{percent(item.bayes?.chance_to_win, 1, false)}</td>}
      <td className={`exp-${comparisonTone(item, critical)}`}>{comparisonVerdict(item, critical)}</td>
    </tr>)}
  </tbody></table></div>{comparisons.length > 10 && <Pagination page={page} total={comparisons.length} onChange={setPage} />}</div>;
}

// Run period (start → end, or today while running) and decision date of each experiment, as canvas annotations.
export function useExperimentAnnotations(ids: string[]): Annotation[] {
  const key = JSON.stringify([...new Set(ids)].sort());
  const [notes, setNotes] = useState<Annotation[]>([]);
  const { locale } = useLanguage();
  useEffect(() => {
    setNotes([]);
    const selected: string[] = JSON.parse(key);
    if (!selected.length || offlineExport) return;
    const controller = new AbortController();
    let pending = false;
    const load = async () => {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const items: Pick<TileData, 'id' | 'key' | 'name' | 'status' | 'start' | 'end' | 'decision'>[] = [];
        for (let i = 0; i < selected.length; i += 500) {
          const batch = await api('/experiments/annotations', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ids: selected.slice(i, i + 500) }), signal: controller.signal,
          });
          items.push(...batch);
        }
        if (controller.signal.aborted) return;
        const today = new Date().toISOString().slice(0, 10);
        setNotes(items.flatMap(item => {
          if (!item.start) return [];
          const source = 'experiment:' + item.id;
          const run: Annotation = { start: item.start.slice(0, 10), end: (item.end || today).slice(0, 10), label: `${t('实验')}：${item.name}`, source, comment: `${item.key} · ${t(statusLabels[item.status])}` };
          const decided = item.decision?.decided_at ? [{ start: item.decision.decided_at.slice(0, 10), end: null, label: `${t('决策')}：${item.name}`, source,
            comment: t({ ship: '上线', no_ship: '不上线', iterate: '迭代后重测', inconclusive: '无结论' }[item.decision.type] || item.decision.type) + (item.decision.type === 'ship' && item.decision.variant ? ' ' + item.decision.variant : '') } as Annotation] : [];
          return [run, ...decided];
        }));
      } catch {
        if (!controller.signal.aborted) setNotes([]);
      } finally { pending = false; }
    };
    void load();
    const timer = window.setInterval(load, 300000);
    document.addEventListener('visibilitychange', load);
    return () => { controller.abort(); window.clearInterval(timer); document.removeEventListener('visibilitychange', load); };
  }, [key, locale]);
  return notes;
}

export function ExperimentAnnotationSettings({ tabName, value, onChange }: { tabName: string; value: string[]; onChange: (ids: string[]) => void }) {
  useLanguage();
  const [items, setItems] = useState<ExperimentItem[]>([]);
  const [search, setSearch] = useState('');
  const [requested, setRequested] = useState(0);
  const query = search.trim().toLowerCase();
  const matches = items.filter(item => !query || [item.name, item.key].some(text => text.toLowerCase().includes(query)));
  const page = pageOf(requested, matches.length);
  useEffect(() => { api('/experiments').then((list: ExperimentItem[]) => setItems(list.filter(item => item.start && item.status !== 'draft'))).catch(() => {}); }, []);
  return <PropertyDrill label={t('实验标注')} value={value.length ? t('{0} 个实验', value.length) : t('无')}>
    <small className="source-hint">{t('在“{0}”中支持标注的图表上显示所选实验的运行区间和决策日期', tabName)}</small>
    {items.length ? <>
      <input type="search" aria-label={t('搜索实验名称或 key')} placeholder={t('搜索实验名称或 key')} value={search} onChange={event => { setSearch(event.target.value); setRequested(0); }} />
      {!matches.length && <small className="source-hint">{t('没有符合条件的实验')}</small>}
      <div className="exp-annotation-list">{matches.slice(page * 10, page * 10 + 10).map(item => <label key={item.id}><input type="checkbox" checked={value.includes(item.id)} onChange={event => onChange(event.target.checked ? [...value, item.id] : value.filter(id => id !== item.id))} />{item.name}</label>)}</div>
      {matches.length > 10 && <Pagination page={page} total={matches.length} onChange={setRequested} />}
    </> : <small className="source-hint">{t('暂无已开始的实验')}</small>}
  </PropertyDrill>;
}

export function ExperimentProperties({ config, onChange }: { config: ChartConfig; onChange: (patch: Partial<ChartConfig>) => void }) {
  useLanguage();
  const [items, setItems] = useState<ExperimentItem[]>([]);
  const { data } = useTile(config.experimentId);
  useEffect(() => { api('/experiments').then(setItems).catch(() => {}); }, []);
  const columns = config.experimentColumns ?? [];
  const roles: Roles = config.experimentRoles?.length ? config.experimentRoles : ['primary'];
  const metrics = Object.entries(data?.result?.metrics || {});
  return <>
    <label>{t('实验')}<select value={config.experimentId || ''} onChange={event => { const chosen = items.find(item => item.id === event.target.value); onChange({ experimentId: event.target.value || undefined, experimentVariant: undefined, experimentMetric: undefined, ...(chosen && (!config.title || config.title === t('实验结果') || items.some(item => item.name === config.title)) ? { title: chosen.name } : {}) }); }}>
      <option value="">{t('请选择')}</option>{items.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
    <label>{t('发布后')}<select value={config.freezeExperiment ? 'snapshot' : 'live'} onChange={event => onChange({ freezeExperiment: event.target.value === 'snapshot' })}>
      <option value="live">{t('跟随最新结果')}</option><option value="snapshot">{t('固定发布时的结果')}</option>
    </select></label>
    <label>{t('展示方式')}<select value={config.experimentView || 'scorecard'} onChange={event => onChange({ experimentView: event.target.value as ChartConfig['experimentView'] })}>
      <option value="scorecard">{t('记分卡')}</option><option value="forest">{t('提升区间图')}</option><option value="trend">{t('累计提升趋势')}</option></select></label>
    <label>{t('变体')}<select value={config.experimentVariant || ''} onChange={event => onChange({ experimentVariant: event.target.value || undefined })}>
      <option value="">{t('全部实验组')}</option>{(data?.variants || []).filter(variant => !variant.is_control).map(variant => <option key={variant.key} value={variant.key}>{variant.name || variant.key}</option>)}</select></label>
    {config.experimentView === 'trend' ? <label>{t('指标')}<select value={config.experimentMetric || ''} onChange={event => onChange({ experimentMetric: event.target.value || undefined })}>
      <option value="">{t('第一个主指标')}</option>{metrics.map(([id, metric]) => <option key={id} value={id}>{metric.name}</option>)}</select></label>
      : <div className="field-row exp-role-picks"><span>{t('指标分组')}</span><div>{(['primary', 'secondary', 'guardrail'] as const).map(role => <label key={role}><input type="checkbox" checked={roles.includes(role)} onChange={event => onChange({ experimentRoles: event.target.checked ? [...roles, role] : roles.filter(value => value !== role) })} />{t(roleLabels[role])}</label>)}</div></div>}
    {(!config.experimentView || config.experimentView === 'scorecard') && <PropertyDrill label={t('附加统计列')} value={columns.length ? t('{0} 列', columns.length) : t('无')}>
      {(['difference', 'p', 'bayes'] as const).map(key => <label key={key} className="exp-check"><input type="checkbox" checked={columns.includes(key)} onChange={event => onChange({ experimentColumns: event.target.checked ? [...columns, key] : columns.filter(value => value !== key) })} />{t({ difference: '绝对差值', p: 'p 值', bayes: '胜出概率' }[key])}</label>)}
    </PropertyDrill>}
    <small className="source-hint">{t('实验结果只读，不受画布筛选器影响；每 5 分钟刷新一次。发布后访问者只能看到结果，看不到 SQL 和数据来源。')}</small>
  </>;
}
