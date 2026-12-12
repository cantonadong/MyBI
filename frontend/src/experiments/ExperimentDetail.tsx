import { useEffect, useMemo, useRef, useState } from 'react';
import * as echarts from 'echarts';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { Pagination } from '../Pagination';
import { RunStatus } from '../RunStatus';
import { confirmAction } from '../confirmAction';
import { formatUpdatedAt } from '../dateTime';
import { queryDuration } from '../DynamicSource';
import {
  type Analysis, type Check, type Comparison, type Decision, type ExperimentItem, type Result, type ResultSummary, decisionLabels, differenceValue, localDateTime, metricValue, pageOf, percent,
  comparisonTone, comparisonVerdict, plain, pValue, reasonLabels, recommendationText, request, roleLabels, segmentLabel, send, statusLabels, typeLabels, type SliceResult,
} from './common';
import { Modal } from './Modal';
import { CommentsPanel } from '../CommentsPanel';
import { PowerCalculator } from './PowerCalculator';

type Tab = 'results' | 'slices' | 'trend' | 'health' | 'design' | 'history' | 'events' | 'comments';
type AaResult = { alpha: number; salts: number; units: number; metrics: { metric: string; name: string; runs: number; p_bins: number[]; significant: number; rate: number | null; limit: number | null; suspicious: boolean; lift_spread: [number, number] | null }[] };
type SampleResult = { columns: { id: string; name: string }[]; rows: { unit_id: string; variant: string; exposed_at: string; values: (number | null)[] }[] };
type InteractionResult = SliceResult & { independence: { statistic: number; df: number; p: number; total: number; sparse: boolean } | null };
type Overlap = { shared_primary: string[]; id: string; name: string; key: string; status: ExperimentItem['status']; start: string | null; end: string | null; same_key: boolean };
type ResultPage<T> = { items: T[]; total: number; page: number };
type EventItem = { snapshot?: boolean; id: string; at: string; actor: string; kind: string; detail: Record<string, unknown> };
export type TrendPoint = { critical?: boolean; day: string; analysis_end: string; total_units: number; comparisons: { metric: string; variant: string; lift: number; ci: [number, number]; outcome: string }[] };

const checkText: Record<string, [string, string]> = {
  srm: ['样本比例失衡（SRM）', '各组单元数与计划流量比例的卡方检验；p < 0.001 说明分流或曝光记录有问题，结果不可信，请先排查分流逻辑和曝光日志。'],
  no_units: ['没有曝光单元', '分析时间范围内没有找到该实验 key 的曝光记录，请检查实验 key、变体 key 和开始时间。'],
  assignment_mismatch: ['分流不一致率', '曝光变体与分流规范不一致的比例超过 0.1% 时暂停上线建议。'],
  daily_srm: ['某天开始比例失衡', '从这一天起各组比例明显偏离，通常是发版、分流配置或日志变更导致。'],
  multiple_exposure: ['同一单元进入多个变体', '这些单元按设置被剔除或按首次曝光归组；比例偏高说明分流不稳定（例如未登录 / 登录后单元 ID 变化）。'],
  unknown_variants: ['未定义的变体', '曝光记录中出现了实验未定义的变体 key，这些单元不参与分析。'],
  after_end: ['结束后仍有曝光', '结束时间之后仍有曝光，请检查停流时间和时区。'],
  unmatched: ['事实来源匹配率过低', '超过 90% 的单元在查询窗口中没有匹配到事件，请检查关联字段和时间范围。'],
  before_start: ['开始前已有曝光', '实验开始时间之前已存在该实验 key 的曝光，可能是测试流量或开始时间设置有误。'],
  stale_assignment: ['分流数据未更新', '分流来源的最新曝光早于分析截止一天以上，请检查数据同步任务。'],
  stale_facts: ['事实数据未更新', '事实来源的最新事件早于分析截止一天以上，近期指标可能偏低。'],
  pre_period_bias: ['实验前已有差异', 'CUPED 使用的曝光前指标在各组间显著不同，随机分流可能有问题。'],
  underpowered: ['未达到计划样本量', '固定样本检验在达到计划样本量前不应做决策。'],
  null_rows: ['曝光记录有空值', '这些曝光行的单元、变体或时间为空或无法识别（例如时间格式不支持），不参与分析。'],
};
const severityLabel: Record<string, string> = { ok: '正常', info: '提示', warn: '警告', critical: '严重' };
const eventLabels: Record<string, string> = { create: '创建', update: '修改', design_change: '修改预注册内容', metric_added: '新增指标', start: '开始', stop: '停止', resume: '继续运行', abort: '中止', archive: '归档', decide: '记录决策', alert: '提醒', permissions: '权限', allocation: '分流' };
const kindLabels: Record<string, string> = { manual: '手动', scheduled: '定时', final: '最终', backfill: '回填' };

function SliceView({ slices, names, metrics }: { metrics?: Result['metrics']; slices: Record<string, SliceResult>; names: Record<string, string> }) {
  const dimensions = Object.keys(slices);
  const [page, setPage] = useState(0);
  const [dimension, setDimension] = useState(dimensions[0] || '');
  const current = slices[dimension] || slices[dimensions[0]];
  const pairs = useMemo(() => {
    const seen = new Map<string, { metric: string; variant: string }>();
    current?.segments.forEach(segment => segment.comparisons.forEach(item => seen.set(item.metric + '\u0000' + item.variant, { metric: item.metric, variant: item.variant })));
    return [...seen.values()];
  }, [current]);
  const [pick, setPick] = useState('');
  const chosen = pairs.find(pair => pair.metric + '\u0000' + pair.variant === pick) || pairs[0];
  if (!current || !chosen) return <p className="source-hint">{t('暂无切片结果')}</p>;
  const rows = current.segments.map(segment => ({ segment, item: segment.comparisons.find(value => value.metric === chosen.metric && value.variant === chosen.variant) }));
  const index = pageOf(page, rows.length);
  const bh = current.correction === 'bh';
  const definition = metrics?.[chosen.metric]?.definition;
  const scale = Math.max(0.0001, ...rows.flatMap(row => row.item?.ci ? [Math.abs(row.item.ci[0]), Math.abs(row.item.ci[1])] : []));
  const test = current.heterogeneity.find(value => value.metric === chosen.metric && value.variant === chosen.variant);
  return <div className="settings-card exp-slices">
    <div className="exp-inline">
      <label>{t('切片维度')}<select value={dimension} onChange={event => { setDimension(event.target.value); setPage(0); }}>{dimensions.map(value => <option key={value} value={value}>{value}</option>)}</select></label>
      <label>{t('指标 · 变体')}<select value={chosen.metric + '\u0000' + chosen.variant} onChange={event => { setPick(event.target.value); setPage(0); }}>{pairs.map(pair => <option key={pair.metric + pair.variant} value={pair.metric + '\u0000' + pair.variant}>{`${names[pair.metric] || pair.metric} · ${pair.variant}`}</option>)}</select></label>
    </div>
    {test && <p className={`exp-hte ${test.heterogeneous ? 'exp-warning' : 'source-hint'}`}>{t(test.heterogeneous ? '各分组效果差异显著（异质效应）' : '未发现各分组效果有显著差异')} · Q = {plain(test.q, 2)} · df = {test.df} · p = {pValue(test.p)} · I² = {percent(test.i2, 0, false)}</p>}
    {bh && <p className="source-hint">{t('切片仅供探索。同一维度内的比较采用 BH 校正，置信区间为未校正的固定样本区间。任一组不足 100 个单元时显示为灰色。')}</p>}
    <div className="exp-segment-scroll"><table className="reports-table exp-table"><thead><tr><th>{t('分组')}</th><th>{t('单元数')}</th>{bh && <><th>{t('对照组')}</th><th>{t('实验组')}</th></>}<th>{t('相对提升')}</th><th>{t('置信区间')}</th><th className="exp-ci-head" /><th>{t(bh ? 'BH 校正 p 值' : 'p 值')}</th><th>{t('结论')}</th></tr></thead><tbody>
      {rows.slice(index * 10, index * 10 + 10).map(({ segment, item }) => <tr key={segment.value} className={item?.flags.includes('small_segment') ? 'exp-small-segment' : ''}>
        <td>{segmentLabel(segment.value)}</td><td>{plain(segment.total_units, 0)}</td>
        {bh && <><td>{metricValue(item?.control_value, definition)}<div className="access-muted">n = {plain(item?.control_n ?? 0, 0)}</div></td>
          <td>{metricValue(item?.treatment_value, definition)}<div className="access-muted">n = {plain(item?.treatment_n ?? 0, 0)}</div></td></>}
        <td className={`exp-lift exp-${item?.outcome || 'neutral'}`}>{percent(item?.lift)}</td>
        <td>{item?.ci ? `[${percent(item.ci[0])}, ${percent(item.ci[1])}]` : '—'}</td>
        <td><CiBar ci={item?.ci} estimate={item?.lift} scale={scale} outcome={item?.outcome} /></td>
        <td title={bh && item ? t('原始 p 值 {0}', pValue(item.p_value)) : ''}>{pValue(item?.p_adjusted ?? item?.p_value)}</td>
        <td className={`exp-verdict exp-${item?.outcome || 'neutral'}`}>{!item || item.flags?.includes('insufficient') ? t('样本不足') : item.outcome === 'good' ? t('显著变好') : item.outcome === 'bad' ? t('显著变差') : t('不显著')}</td>
      </tr>)}
    </tbody></table></div>
    <Pagination page={index} total={rows.length} onChange={setPage} />
    <p className="source-hint">{bh ? t('按单元数显示前 20 个分组，其余合并为“其他”。异质效应采用 Cochran Q 检验。') : t('切片结果仅供探索：按固定样本检验，并对同一维度的分组数做 Bonferroni 校正（α = {0}）；单元数最多的 20 个分组单独列出，其余合并为“其他”。异质效应用 Cochran Q 检验（p < 0.01 视为显著）。', plain(current.alpha, 4))}</p>
  </div>;
}

export function CiBar({ ci, estimate, scale, outcome }: { ci?: [number, number]; estimate?: number; scale: number; outcome?: string }) {
  if (!ci || estimate == null || !scale) return <span className="exp-ci" />;
  const x = (value: number) => 50 + Math.max(-50, Math.min(50, value / scale * 50));
  return <span className={`exp-ci exp-${outcome || 'neutral'}`} aria-hidden="true"><span className="exp-ci-zero" /><span className="exp-ci-range" style={{ left: x(ci[0]) + '%', width: Math.max(1, x(ci[1]) - x(ci[0])) + '%' }} /><span className="exp-ci-point" style={{ left: x(estimate) + '%' }} /></span>;
}

function PDistribution({ bins }: { bins: number[] }) {
  const peak = Math.max(1, ...bins);
  return <div className="exp-p-bins" role="list" aria-label={t('原始 p 值分布')}>
    {bins.map((count, i) => {
      const range = `[${i / 10}, ${(i + 1) / 10}${i === 9 ? ']' : ')'}`;
      return <div key={i} role="listitem" title={range} aria-label={`${range} · ${count}`}>
        <span>{count}</span><div style={{ height: 48 * count / peak }} /><small>{i / 10}</small>
      </div>;
    })}
  </div>;
}

function AaOverview({ analysis, health, onHealth }: { analysis: Analysis; health: Check[]; onHealth: () => void }) {
  const bins = Array<number>(10).fill(0);
  for (const { p_value: p } of analysis.comparisons) {
    if (p != null && p >= 0 && p <= 1) bins[Math.min(9, Math.floor(p * 10))]++;
  }
  const srm = health.find(check => check.code === 'srm');
  const total = bins.reduce((a, b) => a + b, 0);
  return <div className="settings-card">
    <div className="exp-preview-actions"><strong>A/A · {t('原始 p 值分布')}</strong>
      <button type="button" className={srm?.severity === 'critical' ? 'exp-bad' : ''} onClick={onHealth}>SRM · p {typeof srm?.value === 'number' ? pValue(srm.value) : '—'} <Icon name="chevron-right" size={16} /></button>
    </div>
    {total > 0 && <PDistribution bins={bins} />}
    <p className="source-hint">{total ? t('共 {0} 项有效比较，横轴为区间下界，最后一组含 1。少量或相关比较不足以判断校准效果。', total) : t('样本不足')}</p>
  </div>;
}

function PrimarySummary({ analysis, names }: { analysis: Analysis; names: Record<string, string> }) {
  const [choice, setChoice] = useState('');
  const primary = analysis.comparisons.filter(row => row.role === 'primary');
  const keyOf = (row: Comparison) => JSON.stringify([row.metric, row.variant]);
  const row = primary.find(item => keyOf(item) === choice)
    ?? primary.find(item => item.variant === analysis.summary?.variant) ?? primary[0];
  if (!row) return null;
  const label = (item: Comparison) => (names[item.metric] || item.metric) + ' · ' + item.variant;
  const guards = analysis.comparisons.filter(item => item.role === 'guardrail' && item.variant === row.variant);
  const passed = guards.filter(item => item.guardrail === 'pass').length;
  return <div className="exp-primary-summary">
    {primary.length > 1 ? <div className="exp-toolbar"><select aria-label={t('主指标与变体')} value={keyOf(row)} onChange={event => setChoice(event.target.value)}>
      {primary.map(item => <option key={keyOf(item)} value={keyOf(item)}>{label(item)}</option>)}
    </select></div> : <strong>{label(row)}</strong>}
    {row.lift == null || !row.ci || row.flags.includes('insufficient') ? <p>{t('暂无可用的提升区间')}</p> : <>
      <p>{t('相对提升')} <strong className={'exp-' + (row.outcome || 'neutral')}>{percent(row.lift)}</strong> · {t(row.outcome === 'good' ? '显著变好' : row.outcome === 'bad' ? '显著变差' : '不显著')}</p>
      <p className="source-hint">{t('置信区间')} [{percent(row.ci[0])}, {percent(row.ci[1])}]</p>
    </>}
    {guards.length > 0 && <p className="source-hint">{t('该变体通过的护栏指标：{0}/{1}', passed, guards.length)}</p>}
  </div>;
}

function Scorecard({ result, analysis, names, critical }: { critical: boolean; result: Result; analysis: Analysis; names: Record<string, string> }) {
  const [sideBySide, setSideBySide] = useState(analysis.treatments.length > 1);
  const [pages, setPages] = useState<Record<string, number>>({});
  const bayes = analysis.comparisons.some(item => item.bayes);
  const scale = Math.max(0.0001, ...analysis.comparisons.flatMap(item => item.ci ? [Math.abs(item.ci[0]), Math.abs(item.ci[1])] : []));
  return <>
    <div className="link-type-switch" role="group" aria-label={t('记分卡布局')}>
      <button type="button" aria-pressed={sideBySide} onClick={() => setSideBySide(true)}>{t('并排对比')}</button>
      <button type="button" aria-pressed={!sideBySide} onClick={() => setSideBySide(false)}>{t('详细数据')}</button>
    </div>
    {(['primary', 'secondary', 'guardrail'] as const).map(role => {
    const items = analysis.comparisons.filter(item => item.role === role);
    if (!items.length) return null;
    if (sideBySide) {
      const grouped = new Map<string, Map<string, Comparison>>();
      for (const item of items) {
        if (!grouped.has(item.metric)) grouped.set(item.metric, new Map());
        grouped.get(item.metric)!.set(item.variant, item);
      }
      const pageKey = 'matrix-' + role;
      const page = pageOf(pages[pageKey] ?? 0, grouped.size);
      return <div key={role} className="exp-scorecard" role="region" aria-label={t(roleLabels[role])} tabIndex={0}>
        <h3>{t(roleLabels[role])}</h3>
        <table className="reports-table exp-table exp-matrix">
          <thead><tr><th>{t('指标')}</th>{analysis.treatments.map(variant => <th key={variant} scope="col">{variant} / {analysis.control}</th>)}</tr></thead>
          <tbody>{Array.from(grouped).slice(page * 10, page * 10 + 10).map(([metric, comparisons]) => {
            const definition = result.metrics[metric]?.definition;
            return <tr key={metric}><th scope="row">{names[metric] || metric}{result.post_hoc?.includes(metric) && <div className="access-tag">{t('事后添加')}</div>}</th>
              {analysis.treatments.map(variant => {
                const item = comparisons.get(variant);
                if (!item) return <td key={variant}>—</td>;
                return <td key={variant}>
                  <div className={'exp-lift exp-' + (comparisonTone(item, critical))}>{percent(item.lift)} · {comparisonVerdict(item, critical)}</div>
                  <div>{t('对照组')} {metricValue(item.control?.estimate, definition)} → {metricValue(item.treatment?.estimate, definition)}</div>
                  <div>{t('绝对差值')} {differenceValue(item.difference, definition)}</div>
                  {item.ci && <><CiBar ci={item.ci} estimate={item.lift} scale={scale} outcome={comparisonTone(item, critical)} />
                    <div>{t('置信区间')} [{percent(item.ci[0])}, {percent(item.ci[1])}]</div></>}
                  <div className="access-muted">{t(item.p_adjusted == null ? '相对提升 p 值' : '校正后 p 值')} {pValue(item.p_adjusted ?? item.p_value)}</div>
                  {item.bayes && <div>{t('胜出概率')} {percent(item.bayes.chance_to_win, 1, false)} · {t('期望损失 {0}', percent(item.bayes.expected_loss, 3, false))}</div>}
                </td>;
              })}
            </tr>;
          })}</tbody>
        </table>
        {grouped.size > 10 && <Pagination page={page} total={grouped.size} onChange={value => setPages({ ...pages, [pageKey]: value })} />}
      </div>;
    }
    const page = pageOf(pages[role] ?? 0, items.length);
    return <div key={role} className="exp-scorecard" role="region" aria-label={t(roleLabels[role])} tabIndex={0}><h3>{t(roleLabels[role])}</h3>
      <table className="reports-table exp-table"><thead><tr><th>{t('指标')}</th><th>{t('变体')}</th><th>{t('对照组')}</th><th>{t('实验组')}</th><th>{t('绝对差值')}</th><th>{t('相对提升')}</th><th>{t('置信区间')}</th><th className="exp-ci-head" /><th>{t('相对提升 p 值')}</th>{bayes && <th>{t('胜出概率')}</th>}<th>{t('结论')}</th></tr></thead><tbody>
        {items.slice(page * 10, page * 10 + 10).map(item => <ScoreRow critical={critical} postHoc={!!result.post_hoc?.includes(item.metric)} key={item.metric + ':' + item.variant} item={item} definition={result.metrics[item.metric]?.definition} name={names[item.metric] || item.metric} scale={scale} bayes={bayes} />)}
      </tbody></table>
      {items.some(item => item.welch_p != null) && <p className="source-hint">{t('均值的绝对差值采用 Welch t 检验。显著性与建议依据相对提升，不使用 Welch 原始 p 值。')}</p>}
      {items.length > 10 && <Pagination page={page} total={items.length} onChange={value => setPages({ ...pages, [role]: value })} />}</div>;
  })}</>;
}

function ScoreRow({ postHoc, item, definition, name, scale, bayes, critical }: { critical: boolean; postHoc: boolean; item: Comparison; definition: Result['metrics'][string]['definition'] | undefined; name: string; scale: number; bayes: boolean }) {
  const verdict = comparisonVerdict(item, critical);
  const notes = [item.flags.includes('underpowered') && t('未达计划样本量'), item.cuped && t('CUPED 方差缩减 {0}', percent(item.cuped.variance_reduction, 0, false))].filter(Boolean).join(' · ');
  return <tr>
    <td title={`${t(typeLabels[item.type] || item.type)} · ${t(item.direction === 'increase' ? '越高越好' : '越低越好')}${notes ? ' · ' + notes : ''}`}>{name}{postHoc && <span className="access-tag">{t('事后添加')}</span>}</td>
    <td>{item.variant}</td>
    <td title={item.control ? `n = ${plain(item.control.n, 0)}` : ''}>{metricValue(item.control?.estimate, definition)}</td>
    <td title={item.treatment ? `n = ${plain(item.treatment.n, 0)}` : ''}>{metricValue(item.treatment?.estimate, definition)}</td>
    <td>{differenceValue(item.difference, definition)}
      {item.difference_ci && <div className="access-muted" title={t('绝对差值置信区间')}>[{item.difference_ci.map(value => differenceValue(value, definition)).join(', ')}]</div>}
      {item.welch_p != null && <div className="access-muted" title={t('Welch 双侧检验，自由度 {0}。该 p 值未做多重比较校正。', plain(item.welch_df, 2))}>{t('Welch 原始 p 值 {0}', pValue(item.welch_p))}</div>}
      {item.bootstrap_difference_ci && <div className="access-muted" title={t('1,000 次 Poisson Bootstrap，固定样本区间，未校正多重比较')}>{t('绝对差值 95% Bootstrap 区间')} [{item.bootstrap_difference_ci.map(value => differenceValue(value, definition)).join(', ')}]</div>}
    </td>
    <td className={`exp-lift exp-${comparisonTone(item, critical)}`}>{percent(item.lift)}</td>
    <td>{item.ci ? `[${percent(item.ci[0])}, ${percent(item.ci[1])}]` : '—'}</td>
    <td><CiBar ci={item.ci} estimate={item.lift} scale={scale} outcome={comparisonTone(item, critical)} /></td>
    <td title={item.p_adjusted != null ? t('原始 p 值 {0}', pValue(item.p_value)) : ''}>{pValue(item.p_adjusted ?? item.p_value)}
      {item.p_current != null && <div className="access-muted" title={t('序贯 p 值保留历次最低值，当前结论按本次置信区间判断。')}>{t('本次原始 p 值 {0}', pValue(item.p_current))}</div>}
      {item.flags.includes('sequential_reset') && <div className="access-muted" title={t('上次快照口径不一致、截止时间更晚或缺少口径记录，未继承历史最低值。')}>{t('序贯统计重新开始')}</div>}
    </td>
    {bayes && <td title={item.bayes ? t('期望损失 {0}', percent(item.bayes.expected_loss, 3, false)) : ''}>{item.bayes ? <>{percent(item.bayes.chance_to_win, 1, false)}<div className="access-muted">{t('期望损失 {0}', percent(item.bayes.expected_loss, 3, false))}</div></> : '—'}</td>}
    <td className={`exp-verdict exp-${comparisonTone(item, critical)}`}>{verdict}</td>
  </tr>;
}

export function TrendChart({ points, metric, variant }: { points: TrendPoint[]; metric: string; variant: string }) {
  const node = useRef<HTMLDivElement>(null);
  const { locale } = useLanguage();
  useEffect(() => {
    if (!node.current) return;
    const chart = echarts.init(node.current);
    const rows = points.map(point => ({ day: point.day, critical: point.critical, item: point.comparisons.find(item => item.metric === metric && item.variant === variant) }));
    chart.setOption({
      animation: false, grid: { left: 56, right: 24, top: 24, bottom: 32 },
      tooltip: { trigger: 'axis', renderMode: 'richText', formatter: (params: { dataIndex: number }[]) => {
        const row = rows[params[0]?.dataIndex];
        if (!row) return '';
        if (!row.item) return row.day + '\n' + t('暂无结果');
        return [row.day, row.critical && t('结果不可信'), t('相对提升') + ' ' + percent(row.item.lift),
          t('置信区间') + ' [' + row.item.ci.map(value => percent(value)).join(', ') + ']'].filter(Boolean).join('\n');
      } },
      xAxis: { type: 'category', data: rows.map(row => row.day) },
      yAxis: { type: 'value', axisLabel: { formatter: (value: number) => percent(value, 0) } },
      series: [
        { type: 'line', data: rows.map(row => row.item?.ci[0] ?? null), lineStyle: { opacity: 0 }, stack: 'ci', stackStrategy: 'all', symbol: 'none' },
        { type: 'line', data: rows.map(row => row.item ? row.item.ci[1] - row.item.ci[0] : null), lineStyle: { opacity: 0 }, areaStyle: { color: '#5264f6', opacity: 0.15 }, stack: 'ci', stackStrategy: 'all', symbol: 'none' },
        { type: 'line', data: rows.map(row => row.critical && row.item ? { value: row.item.lift, symbolSize: 9, itemStyle: { color: '#b42318' } } : row.item?.lift ?? null), color: '#5264f6', symbolSize: 5, markLine: { silent: true, symbol: 'none', data: [{ yAxis: 0 }], lineStyle: { color: '#737c8f', type: 'dashed' }, label: { show: false } } },
      ],
    });
    const resize = () => chart.resize();
    const observer = new ResizeObserver(resize);
    observer.observe(node.current);
    return () => { observer.disconnect(); chart.dispose(); };
  }, [points, metric, variant, locale]);
  return <div ref={node} className="exp-trend-chart" role="img" aria-label={t('累计提升趋势')} />;
}

function DecisionForm({ experiment, onClose, onSaved }: { experiment: ExperimentItem; onClose: () => void; onSaved: (item: ExperimentItem) => void }) {
  const variants = (experiment.document?.variants || []).filter(variant => !variant.is_control);
  const recommended = experiment.latest?.summary;
  const [form, setForm] = useState<Decision>(experiment.decision || { type: recommended?.recommendation === 'ship' ? 'ship' : recommended?.recommendation === 'no_ship' ? 'no_ship' : 'inconclusive', variant: recommended?.variant || variants[0]?.key || null, reason: '', learnings: '', next_steps: '', links: [] });
  const [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const save = async () => { setBusy(true); setError(''); try { onSaved(await send(`/experiments/${experiment.id}/decision`, { ...form, result_id: experiment.result?.id, links: form.links.map(link => link.trim()).filter(Boolean) }, 'PUT') as ExperimentItem); onClose(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  return <Modal label={t('记录决策')} onClose={onClose}>
    <h2>{t('记录决策')}</h2>
    {recommended && <p className="source-hint">{t('系统建议')}：{recommendationText(recommended)}</p>}
    <div className="access-form exp-form"><fieldset disabled={busy}>
      <div className="exp-inline">
        <label>{t('决策')}<select value={form.type} onChange={event => setForm({ ...form, type: event.target.value as Decision['type'] })}>{Object.entries(decisionLabels).map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}</select></label>
        {form.type === 'ship' && <label>{t('上线变体')}<select value={form.variant || ''} onChange={event => setForm({ ...form, variant: event.target.value })}>{variants.map(variant => <option key={variant.key} value={variant.key}>{variant.name || variant.key}</option>)}</select></label>}
      </div>
      <label>{t('理由')}<textarea rows={3} maxLength={5000} value={form.reason} onChange={event => setForm({ ...form, reason: event.target.value })} /></label>
      <label>{t('学到了什么')}<textarea rows={2} maxLength={5000} value={form.learnings} onChange={event => setForm({ ...form, learnings: event.target.value })} /></label>
      <label>{t('关联链接（每行一个，最多 20 个）')}<textarea rows={2} placeholder="https://" value={form.links.join('\n')} onChange={event => setForm({ ...form, links: event.target.value.split('\n') })} /></label>
      <label>{t('后续动作')}<textarea rows={2} maxLength={5000} value={form.next_steps} onChange={event => setForm({ ...form, next_steps: event.target.value })} /></label>
    </fieldset></div>
    {error && <p role="alert" className="source-error">{error}</p>}
    <div className="modal-actions"><button onClick={onClose}>{t('取消')}</button><button className="primary" disabled={busy || !form.reason.trim()} onClick={() => void save()}>{busy ? t('处理中…') : t('保存')}</button></div>
  </Modal>;
}

export type PublishExperiment = (id: string, title: string, frozen: boolean) => Promise<{ reportId: string; url: string }>;

export function ExperimentDetail({ id, initialAlerts = false, onEdit, onBack, onMessage, onCopied, onPublish }: { initialAlerts?: boolean; onPublish: PublishExperiment; id: string; onEdit: (item: ExperimentItem) => void; onBack: (template: boolean) => void; onMessage: (text: string) => void; onCopied: (item: ExperimentItem) => void }) {
  useLanguage();
  const operation = useRef('');
  const [diagnosing, setDiagnosing] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  useEffect(() => () => {
    if (operation.current) void send(`/experiments/${id}/cancel?operation_id=${operation.current}`, {}).catch(() => {});
  }, [id]);
  const [item, setItem] = useState<ExperimentItem | null>(null), [error, setError] = useState(''), [busy, setBusy] = useState(false), [tab, setTab] = useState<Tab>(initialAlerts ? 'events' : 'results');
  const [viewing, setViewing] = useState<Result | null>(null), [preview, setPreview] = useState<{ analysis: Analysis; health: Check[]; label: string } | null>(null);
  const [history, setHistory] = useState<ResultPage<ResultSummary> | null>(null), [events, setEvents] = useState<ResultPage<EventItem> | null>(null);
  const [alertsOnly, setAlertsOnly] = useState(initialAlerts);
  const [trend, setTrend] = useState<TrendPoint[] | null>(null);
  const [historyPage, setHistoryPage] = useState(0), [eventsPage, setEventsPage] = useState(0), [trendPick, setTrendPick] = useState(''), [decision, setDecision] = useState(false);
  const [trendMode, setTrendMode] = useState<'calendar' | 'exposure'>('calendar'), [exposureTrend, setExposureTrend] = useState<TrendPoint[] | null>(null);
  const [sql, setSql] = useState<{ engine: string; health: string; metrics: string; slices?: Record<string, string> } | null>(null), [power, setPower] = useState(false);
  const [overlapPage, setOverlapPage] = useState(0);
  const [metricNames, setMetricNames] = useState<Record<string, string>>({});
  const [overlaps, setOverlaps] = useState<Overlap[] | null>(null);
  const [healthPage, setHealthPage] = useState(0);
  const [aaRuns, setAaRuns] = useState(100);
  const [samplePage, setSamplePage] = useState(0), [aaPage, setAaPage] = useState(0), [aaIndex, setAaIndex] = useState(0);
  const [interaction, setInteraction] = useState<{ name: string; result: InteractionResult } | null>(null), [aa, setAa] = useState<AaResult | null>(null), [sample, setSample] = useState<SampleResult | null>(null);
  const [publish, setPublish] = useState<{ name: string; frozen: boolean; url?: string; reportId?: string } | null>(null);
  const [portals, setPortals] = useState<{ id: string; name: string }[]>([]);
  const [portal, setPortal] = useState('');
  const [joined, setJoined] = useState(false);
  const [publishError, setPublishError] = useState('');
  const wasRunning = useRef(false);
  const load = () => request<ExperimentItem>(`/experiments/${id}`).then(value => { setItem(value); return value; }).catch(e => { setError(e.message); return null; });
  useEffect(() => { void load(); }, [id]);
  useEffect(() => {
    if (!item?.running) {
      if (wasRunning.current && item) onMessage(item.last_error ? t('计算失败：{0}', t(item.last_error)) : t('计算完成'));
      wasRunning.current = false; return;
    }
    wasRunning.current = true;
    let pending = false, live = true;
    const refresh = async () => {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const state = await request<{ running: boolean }>(`/experiments/${id}/running`);
        if (live && !state.running) await load();
      } catch (e) { if (live) setError((e as Error).message); }
      finally { pending = false; }
    };
    const timer = window.setInterval(refresh, 3000);
    document.addEventListener('visibilitychange', refresh);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener('visibilitychange', refresh); };
  }, [item?.running]);
  useEffect(() => {
    if (!item) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    const failed = (e: Error) => {
      if (controller.signal.aborted) return;
      if (tab === 'history') setHistoryPage(history?.page ?? 0);
      if (tab === 'events') setEventsPage(events?.page ?? 0);
      setError(e.message);
    };
    if (tab === 'history') {
      request<ResultPage<ResultSummary>>(`/experiments/${id}/results?page=${historyPage}`, options)
        .then(value => { if (!controller.signal.aborted) setHistory(value); }).catch(failed);
    }
    if (tab === 'events') {
      request<ResultPage<EventItem>>(`/experiments/${id}/events?page=${eventsPage}&alerts=${alertsOnly}`, options)
        .then(value => { if (!controller.signal.aborted) setEvents(value); }).catch(failed);
    }
    if (tab === 'trend') request<TrendPoint[]>(`/experiments/${id}/trend`, options).then(setTrend).catch(failed);
    if (tab === 'design' || tab === 'health') request<Record<string, string>>('/experiment-metrics/names', options).then(setMetricNames).catch(failed);
    if (tab === 'design' || tab === 'health') request<Overlap[]>(`/experiments/${id}/overlaps`, options).then(setOverlaps).catch(failed);
    return () => controller.abort();
  }, [tab, id, item?.latest?.id, item?.running, alertsOnly, eventsPage, historyPage]);
  useEffect(() => { setExposureTrend(null); setTrendMode('calendar'); }, [item?.latest?.id]);
  const result = viewing || item?.result || null;
  const analysis = preview?.analysis || result?.analysis;
  const health = preview?.health || result?.health || [];
  const names = useMemo(() => ({ ...metricNames, ...Object.fromEntries(Object.entries(result?.metrics || {}).map(([key, value]) => [key, value.name])) }), [metricNames, result]);
  // A template never runs: only its design and log are shown.
  const template = item?.status === 'template';
  const tabs: Tab[] = template ? ['design', 'events'] : ['results', 'slices', 'trend', 'health', 'design', 'history', 'events', 'comments'];
  useEffect(() => { if (template && tab !== 'design' && tab !== 'events') setTab('design'); }, [template, tab]);
  if (!item) return <section className="access-section">{error ? <p role="alert" className="source-error">{error}</p> : <p className="source-hint">{t('加载中…')}</p>}</section>;
  const document_ = item.document!;
  const act = async (work: () => Promise<unknown>, done?: string) => { setBusy(true); setError(''); try { const outcome = await work(); if (done && outcome !== false) onMessage(done); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const transition = (action: string, message: string, confirm?: string) => act(async () => {
    const skipPower = action === 'start' && !document_.stats.planned_units;
    if (skipPower) confirm = t('尚未设置计划样本量。跳过功效分析并开始实验？开始后修改预注册内容需要填写原因。');
    if (confirm && !(await confirmAction(confirm))) return false;
    setItem(await send(`/experiments/${id}/transition`, { action, skip_power: skipPower }) as ExperimentItem);
    setViewing(null); setPreview(null);
  }, message);
  const runNow = (force: boolean) => act(async () => {
    const state = await send(`/experiments/${id}/run?force=${force}`, {}) as { cached?: boolean };
    if (state.cached) onMessage(t('数据与设置未变化，已使用今日结果'));
    setViewing(null); setPreview(null); await load();
  });
  const diagnose = (work: (operationId: string) => Promise<void>) => act(async () => {
    if (operation.current) return;
    operation.current = crypto.randomUUID();
    setDiagnosing(true);
    try { await work(operation.current); }
    finally { operation.current = ''; setDiagnosing(false); setCancelling(false); }
  });
  const cancel = async () => {
    const target = operation.current;
    setCancelling(true);
    try {
      const path = `/experiments/${id}/cancel` + (target ? '?operation_id=' + target : '');
      const response = await send(path, {}) as { cancelled: boolean };
      if (response.cancelled) onMessage(t('已请求取消'));
      else {
        if (!target) await load();
        onMessage(t('未找到可取消的计算'));
      }
    } catch (e) { setError((e as Error).message); }
    finally { if (target === operation.current) setCancelling(false); }
  };
  const copy = () => act(async () => { onCopied(await send(`/experiments/${id}/copy`, {}) as ExperimentItem); }, t(template ? '已用模板新建实验' : '已复制'));
  const saveTemplate = () => act(async () => { await send(`/experiments/${id}/copy?as_template=true`, {}); }, t('已存为模板，可在列表“从模板新建”中使用'));
  const reanalyze = (overrides: Record<string, unknown>, label: string) => act(async () => {
    if (!result) return;
    const value = await send(`/experiments/${id}/results/${result.id}/reanalyze`, { overrides }) as { analysis: Analysis; health: Check[] };
    setPreview({ ...value, label });
  });
  const checkInteraction = (other: Overlap) => diagnose(async operationId => { const value = await send(`/experiments/${id}/interaction?operation_id=${operationId}`, { other_id: other.id }) as InteractionResult & { other: { name: string } }; setInteraction({ name: other.name, result: value }); });
  const overlapIndex = pageOf(overlapPage, overlaps?.length ?? 0);
  const overlapCard = (
      <div className="settings-card"><h3>{t('同期实验')}</h3>
        {overlaps == null ? <p className="source-hint">{t('加载中…')}</p> : overlaps.length ? <>
          <p className="source-hint">{t('以下实验使用同一分流来源且运行时间重叠，同一单元可能同时参与；如果改动会相互影响，结论需要谨慎解读。')}</p>
          {overlaps.slice(overlapIndex * 10, overlapIndex * 10 + 10).map(other => <p key={other.id} className="exp-overlap"><span>{other.name}</span><span className="access-muted">{other.key}</span><span className={`exp-status exp-status-${other.status}`}>{t(statusLabels[other.status])}</span><span className="access-muted">{localDateTime(other.start).slice(0, 10)} – {other.end ? localDateTime(other.end).slice(0, 10) : t('进行中')}</span>{other.shared_primary?.length > 0 && <span className="access-tag">{t('共用主指标：{0}', other.shared_primary.map(key => names[key] || key).join(', '))}</span>}{other.same_key ? <span className="exp-bad">{t('实验 key 相同')}</span> : <button type="button" disabled={busy || item.running} title={t('按单元在该实验中的变体拆分本实验的结果，检验两个实验是否相互影响')} onClick={() => void checkInteraction(other)}>{t('检验交互')}</button>}</p>)}
          {overlaps.length > 10 && <Pagination page={overlapIndex} total={overlaps.length} onChange={setOverlapPage} />}
        </> : <p className="source-hint">{t('没有时间重叠的同源实验')}</p>}
      </div>
  );
  const simulateAa = () => diagnose(async operationId => { setAaPage(0); setAaIndex(0); setAa(await send(`/experiments/${id}/aa-simulation?runs=${aaRuns}&operation_id=${operationId}`, {}) as AaResult); });
  const loadExposure = () => diagnose(async operationId => { setExposureTrend((await request<{ points: TrendPoint[] }>(`/experiments/${id}/exposure-days?operation_id=${operationId}`)).points); });
  const loadSample = () => diagnose(async operationId => {
    const path = `/experiments/${id}/sample?operation_id=${operationId}`;
    const response = await request<SampleResult | { requires_confirmation: true; limit: number }>(path);
    if ('requires_confirmation' in response) {
      if (!await confirmAction(t('将从数据仓库读取最多 {0} 个单元的 ID、变体、曝光时间和指标值。确认读取？', response.limit))) return;
      setSample(await request<SampleResult>(path + '&confirmed=true'));
    } else setSample(response);
    setSamplePage(0);
  });
  const backfill = () => act(async () => { await send(`/experiments/${id}/backfill`, {}); await load(); }, t('已开始回填'));
  const showSql = () => act(async () => { if (result) setSql(await request(`/experiments/${id}/results/${result.id}/sql`)); });
  const openResult = (summary: { id: string }) => act(async () => { setViewing(await request<Result>(`/experiments/${id}/results/${summary.id}`)); setPreview(null); setTab('results'); });
  const healthIndex = pageOf(healthPage, health.length);
  const critical = health.filter(check => check.severity === 'critical');
  const settings = analysis?.settings;
  const premature = settings?.test === 'fixed' && analysis?.planned_units != null && analysis.total_units < analysis.planned_units;
  const progress = analysis && analysis.planned_units ? Math.min(1, analysis.total_units / analysis.planned_units) : null;
  const trendOptions = (result?.analysis.comparisons || []).filter(value => value.lift != null).map(value => ({ key: value.metric + '\u0000' + value.variant, label: `${names[value.metric] || value.metric} · ${value.variant}` }));
  const pick = trendPick && trendOptions.some(option => option.key === trendPick) ? trendPick : trendOptions[0]?.key || '';
  const [trendMetric, trendVariant] = pick.split('\u0000');
  return <section className="access-section exp-detail">
    <header className="reports-heading exp-detail-heading">
      <button type="button" title={t('返回')} aria-label={t('返回')} onClick={() => onBack(template)}><Icon name="chevron-left" size={16} /></button>
      <h2 title={item.name}>{item.name}</h2>
      <span className={`exp-status exp-status-${item.status}`}>{t(statusLabels[item.status])}</span>
      <RunStatus state={item} onMessage={onMessage} />
      <div className="exp-detail-actions">
        {diagnosing || item.running ? <button disabled={cancelling} onClick={() => void cancel()}><Icon name="stop" size={16} />{t('取消计算')}</button> : template || item.status === 'archived' || item.status === 'aborted' ? null : <button disabled={busy || item.status === 'draft' && !document_.start} title={t('按住 Shift 点击可强制重新计算')} onClick={event => void runNow(event.shiftKey)}><Icon name="run" size={16} />{t('立即计算')}</button>}
        {item.status === 'draft' && <button disabled={busy || item.running} onClick={() => void transition('start', t('实验已开始'), t('开始后预注册内容将被锁定，修改需要填写原因。确定开始实验？'))}><Icon name="run" size={16} />{t('开始实验')}</button>}
        {item.status === 'running' && <button disabled={busy || item.running} onClick={() => void transition('stop', t('实验已停止'), t('停止后将生成最终结果。确定停止实验？'))}><Icon name="stop" size={16} />{t('停止实验')}</button>}
        {item.status === 'stopped' && <button disabled={busy || item.running} onClick={() => void transition('resume', t('实验继续运行'))}><Icon name="run" size={16} />{t('继续运行')}</button>}
        {(item.status === 'stopped' || item.status === 'decided') && <button disabled={busy || item.running || !!viewing || !!preview || item.result?.kind !== 'final' || !!item.last_error} onClick={() => setDecision(true)}><Icon name="decision" size={16} />{t('记录决策')}</button>}
        {['decided', 'aborted'].includes(item.status) && <button disabled={busy || item.running} onClick={() => void transition('archive', t('实验已归档'), t('归档后实验只读。确定归档？'))}><Icon name="archive" size={16} />{t('归档')}</button>}
        {!['decided', 'archived', 'aborted'].includes(item.status) && <button disabled={busy || item.running} onClick={() => onEdit(item)}><Icon name="edit" size={16} />{t('编辑')}</button>}
        <button disabled={busy} onClick={() => void copy()}><Icon name={template ? 'new' : 'copy'} size={16} />{t(template ? '用此模板新建' : '复制')}</button>
        {!template && item.result && <button disabled={busy || !!viewing || !!preview} onClick={() => { setPublishError(''); setPortal(''); setJoined(false); setPortals([]); setPublish({ name: item.name, frozen: true }); }}><Icon name="publish" size={16} />{t('发布结果')}</button>}
        {!template && <button disabled={busy} title={t('保存假设、变体、指标、统计设置、切片、调度和通知，不含日期和决策')} onClick={() => void saveTemplate()}><Icon name="copy" size={16} />{t('存为模板')}</button>}
        {['draft', 'running', 'stopped'].includes(item.status) && <button className="report-delete" disabled={busy || item.running} onClick={() => void transition('abort', t('实验已中止'), t('中止表示实验因故作废，结果不再用于决策。确定中止？'))}>{t('中止')}</button>}
      </div>
    </header>
    <p className="source-hint exp-meta">{t('实验 key')} <span className="allow-select">{item.key}</span> · {t('负责人')} {item.owner || '—'}{!template && document_.start && <> · {localDateTime(document_.start)} – {document_.end ? localDateTime(document_.end) : t('进行中')}</>}{item.last_run_at && <> · {t('最近计算')} {formatUpdatedAt(item.last_run_at)}{item.duration_seconds != null && ` (${queryDuration(item.duration_seconds)})`}</>}{item.next_run_at && <> · {t('下次计算')} {formatUpdatedAt(item.next_run_at)}</>}</p>
    {item.last_error && !item.running && <p role="alert" className="source-error">{t(item.latest ? '最近一次计算失败，显示的是上一次成功的结果' : '计算失败，暂无成功结果')} · {t(item.last_error)}</p>}
    {document_.design_changed && <p className="source-hint exp-warning">{t('实验开始后修改过预注册内容，详见日志')}</p>}
    {['stopped', 'decided'].includes(item.status) && !item.running && (viewing || preview || item.result?.kind !== 'final' || item.last_error) && <p className="source-hint">{t(viewing || preview ? '请返回最新结果后记录决策' : '请先重新计算当前设计的最终结果')}</p>}
    {item.decision && <div className="settings-card exp-decision"><strong>{t('决策')}：{t(decisionLabels[item.decision.type])}{item.decision.variant && item.decision.type === 'ship' ? ` · ${item.decision.variant}` : ''}</strong><p>{item.decision.reason}</p><div className="report-actions"><span className="source-hint">{[item.decision.actor, item.decision.decided_at && formatUpdatedAt(item.decision.decided_at)].filter(Boolean).join(' · ')}</span>{item.decision.result_id && <button disabled={busy} onClick={() => void openResult({ id: item.decision!.result_id! })}>{t('查看决策快照')}</button>}</div>{item.decision.learnings && <p className="source-hint">{t('学到了什么')}：{item.decision.learnings}</p>}{item.decision.next_steps && <p className="source-hint">{t('后续动作')}：{item.decision.next_steps}</p>}{item.decision.links?.filter(link => /^https?:\/\//i.test(link)).map((link, i) => <p key={i}><a href={link} target="_blank" rel="noopener noreferrer">{link}</a></p>)}</div>}
    <div className="link-type-switch exp-tabs" role="tablist" aria-label={item.name} onKeyDown={event => {
      const index = tabs.indexOf(tab);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
        : event.key === 'ArrowRight' ? (index + 1) % tabs.length : event.key === 'ArrowLeft' ? (index + tabs.length - 1) % tabs.length : -1;
      if (next < 0) return;
      event.preventDefault();
      setTab(tabs[next]);
      event.currentTarget.querySelectorAll<HTMLButtonElement>('[role="tab"]')[next]?.focus();
    }}>{tabs.map(value => <button key={value} type="button" role="tab" id={`exp-tab-${value}`} aria-controls="exp-panel" tabIndex={tab === value ? 0 : -1} aria-selected={tab === value} aria-pressed={tab === value} onClick={() => setTab(value)}>
      {t({ results: '结果', slices: '切片', trend: '趋势', health: '健康检查', design: '设计', history: '历史结果', events: '日志', comments: '评论' }[value])}{value === 'health' && critical.length > 0 && <span className="exp-badge">{critical.length}</span>}</button>)}</div>
    <div id="exp-panel" role="tabpanel" aria-labelledby={`exp-tab-${tab}`} tabIndex={0}>
    {tab === 'comments' && <div className="settings-card exp-discussion"><CommentsPanel reportId="experiments" chartId={id} onCount={() => {}} onClose={() => setTab('results')} /></div>}
    {tab === 'results' && (!result || !analysis ? <p className="source-hint">{t(item.status === 'draft' ? '实验尚未计算：设置好分流来源和指标后点击“立即计算”预览，或开始实验' : '暂无结果，点击“立即计算”')}</p> : <>
      {viewing && <p className="source-hint exp-warning">{t('正在查看 {0} 的历史结果', localDateTime(viewing.analysis_end))} <button type="button" onClick={() => { setViewing(null); setPreview(null); }}>{t('返回最新结果')}</button></p>}
      {preview && <p className="source-hint exp-warning">{t('预览：{0}（未保存）', preview.label)} <button type="button" onClick={() => setPreview(null)}>{t('恢复实验设置')}</button></p>}
      {critical.length > 0 && <div role="alert" className="exp-banner exp-bad"><Icon name="health-alert" size={18} />{t('健康检查发现严重问题，结果不可信：{0}', critical.map(check => t(checkText[check.code]?.[0] || check.code)).join('、'))}</div>}
      {premature && <p className="source-hint exp-warning">{t('固定样本尚未达到计划样本量，请勿根据当前显著性作决策。')}</p>}
      {analysis.is_aa && <AaOverview analysis={analysis} health={health} onHealth={() => { setHealthPage(Math.floor(Math.max(0, health.findIndex(check => check.code === 'srm')) / 10)); setTab('health'); }} />}
      <div className="exp-summary">
        <div className="settings-card"><h3>{t('建议')}</h3><p className={`exp-recommendation exp-rec-${premature ? 'pending' : analysis.summary?.recommendation}`}>{recommendationText(analysis.summary)}</p>{analysis.summary?.reasons.map(reason => <p key={reason} className="source-hint">{t(reasonLabels[reason] || reason)}</p>)}</div>
        {!analysis.is_aa && !critical.length && !premature && <div className="settings-card"><h3>{t('主指标摘要')}</h3><PrimarySummary key={result.id} analysis={analysis} names={names} /></div>}
        <div className="settings-card"><h3>{t('样本')}</h3>
          {Object.entries(analysis.units).map(([key, value]) => <p key={key} className="exp-units"><span>{key}{key === analysis.control && ` (${t('对照')})`}</span><span>{plain(value, 0)}</span><span className="access-muted">{percent(analysis.total_units ? value / analysis.total_units : 0, 1, false)}</span></p>)}
          {progress != null && <div className="exp-progress" title={`${plain(analysis.total_units, 0)} / ${plain(analysis.planned_units, 0)}`}><span style={{ width: progress * 100 + '%' }} /></div>}
          {progress != null && <p className="source-hint">{t('计划样本完成 {0}', percent(progress, 0, false))}</p>}
        </div>
        <div className="settings-card"><h3>{t('统计设置')}</h3>
          <p className="source-hint">{t(settings?.test === 'sequential' ? '序贯检验' : '固定样本检验')} · α = {settings?.alpha} · {t(settings?.cuped ? 'CUPED 开' : 'CUPED 关')} · {t(result.engine === 'duckdb' ? '本地计算' : '数据库下推')}</p>
          <p className="source-hint">{t('截止')} {localDateTime(result.analysis_end)} · {t(kindLabels[result.kind] || result.kind)}</p>
          <div className="exp-preview-actions">
            <button type="button" disabled={busy} onClick={() => void reanalyze({ test: settings?.test === 'sequential' ? 'fixed' : 'sequential' }, t(settings?.test === 'sequential' ? '固定样本检验' : '序贯检验'))}>{t(settings?.test === 'sequential' ? '按固定样本看' : '按序贯检验看')}</button>
            <button type="button" disabled={busy} onClick={() => void reanalyze({ cuped: !settings?.cuped }, t(settings?.cuped ? '关闭 CUPED' : '开启 CUPED'))}>{t(settings?.cuped ? '关闭 CUPED 看' : '开启 CUPED 看')}</button>
            {settings?.engine !== 'bayesian' && <button type="button" disabled={busy} onClick={() => void reanalyze({ engine: 'bayesian' }, t('贝叶斯视图'))}>{t('贝叶斯视图')}</button>}
          </div>
        </div>
      </div>
      <Scorecard critical={critical.length > 0} key={result.id} result={result} analysis={analysis} names={names} />
    </>)}
    {(tab === 'slices' || tab === 'trend') && critical.length > 0 && <div className="exp-banner exp-bad" role="alert">{t('健康检查存在严重问题，结果不可信')}</div>}
    {tab === 'slices' && (analysis?.slices && Object.keys(analysis.slices).length ? <SliceView key={result?.id} slices={analysis.slices} names={names} metrics={result?.metrics} />
      : <p className="source-hint">{t(document_.slices?.length ? '暂无切片结果，点击“立即计算”' : '尚未设置切片维度：在“编辑”的“分流与变体”中选择平台、国家等维度')}</p>)}
    {tab === 'trend' && (trendOptions.length ? <div className="settings-card exp-trend">
      <div className="exp-trend-bar">
        <div className="link-type-switch" role="group" aria-label={t('横轴')}>{(['calendar', 'exposure'] as const).map(mode => <button key={mode} type="button" disabled={busy || !!item.running} aria-pressed={trendMode === mode} onClick={() => { setTrendMode(mode); if (mode === 'exposure' && !exposureTrend) void loadExposure(); }}>{t(mode === 'calendar' ? '按日期累计' : '按曝光后天数')}</button>)}</div>
        <label className="exp-trend-pick">{t('指标 · 变体')}<select value={pick} onChange={event => setTrendPick(event.target.value)}>{trendOptions.map(option => <option key={option.key} value={option.key}>{option.label}</option>)}</select></label>
        {trendMode === 'exposure' && <button type="button" disabled={busy || item.running} onClick={() => void loadExposure()}><Icon name="run" size={16} />{t('重新计算')}</button>}
        {trendMode === 'calendar' && ['running', 'stopped', 'decided'].includes(item.status) && <button type="button" disabled={busy || item.running} title={t('为开始以来每一天补算一次结果（已有结果的日期跳过）')} onClick={() => void backfill()}><Icon name="history" size={16} />{t('回填历史')}</button>}
      </div>
      {trendMode === 'calendar' ? <>
        {trend?.length ? <TrendChart points={trend} metric={trendMetric} variant={trendVariant} /> : <p className="source-hint">{t(trend || error ? '暂无结果' : item.running ? '计算中…' : '加载中…')}</p>}
        <p className="source-hint">{t('每天保留一次结果，曲线为累计相对提升及其置信区间；序贯检验下区间随样本增加收窄')}</p>
      </> : <>
        {exposureTrend ? (exposureTrend.some(point => point.comparisons.some(value => value.metric === trendMetric && value.variant === trendVariant)) ? <TrendChart points={exposureTrend} metric={trendMetric} variant={trendVariant} /> : <p className="source-hint">{t('该指标不支持按曝光后天数查看（只支持均值和比例指标）')}</p>) : <p className="source-hint">{busy ? t('计算中…') : t('暂无结果')}</p>}
        <p className="source-hint">{t('第 D 天只统计曝光后第 D 天（24 小时）内的行为，且只包含这一天已经过完的单元；曲线逐日下降说明有新奇效应，逐日上升说明有学习效应。按天固定样本检验，不做多重校正，仅用于诊断；百分位截尾不适用')}</p>
      </>}
    </div> : <p className="source-hint">{t('暂无结果')}</p>)}
    {tab === 'health' && (health.length ? <><div className="exp-scorecard" role="region" aria-label={t('健康检查')} tabIndex={0}><table className="reports-table exp-table exp-health"><thead><tr><th>{t('检查项')}</th><th>{t('状态')}</th><th>{t('数值')}</th><th>{t('说明')}</th></tr></thead><tbody>
      {health.slice(healthIndex * 10, healthIndex * 10 + 10).map(check => <tr key={check.code + JSON.stringify(check.detail || {})}><td>{t(checkText[check.code]?.[0] || check.code)}<div className="access-muted exp-check-context">{checkContext(check, names, result)}</div></td><td className={`exp-severity exp-severity-${check.severity}`}><Icon name={check.severity === 'ok' ? 'health-ok' : 'health-alert'} size={16} />{t(severityLabel[check.severity])}</td>
        <td>{checkValue(check)}</td><td className="exp-wrap">{t(checkText[check.code]?.[1] || '')}</td></tr>)}
    </tbody></table></div><Pagination page={healthIndex} total={health.length} onChange={setHealthPage} /></> : <p className="source-hint">{t('暂无结果')}</p>)}
    {tab === 'health' && result && <DailyRatios key={result.id} result={result} />}
    {tab === 'health' && !viewing && overlapCard}
    {tab === 'design' && <div className="exp-design">
      <div className="settings-card"><h3>{t('假设')}</h3><p className="exp-wrap">{[document_.hypothesis.change && `${t('如果我们')} ${document_.hypothesis.change}`, document_.hypothesis.metric && `${t('那么')} ${document_.hypothesis.metric} ${document_.hypothesis.expectation}`, document_.hypothesis.reason && `${t('因为')} ${document_.hypothesis.reason}`].filter(Boolean).join('，') || '—'}</p>{document_.description && <p className="source-hint exp-wrap">{document_.description}</p>}</div>
      {!!document_.audience?.length && <div className="settings-card"><h3>{t('目标人群过滤')}</h3>{document_.audience.map((filter, index) => <p key={index}>{filter.column} · {t(filter.op === 'in' ? '只保留' : '排除')} · {filter.values.join(', ')}</p>)}</div>}
      <div className="settings-card exp-scorecard"><h3>{t('变体')}</h3><table className="reports-table exp-table"><thead><tr><th>{t('变体 key')}</th><th>{t('名称')}</th><th>{t('流量')}</th><th>{t('说明')}</th></tr></thead><tbody>{document_.variants.map(variant => <tr key={variant.key}><td className="allow-select">{variant.key}{variant.is_control && <span className="access-tag">{t('对照组')}</span>}</td><td>{variant.name || '—'}</td><td>{percent(variant.weight, 1, false)}</td><td className="exp-wrap">{variant.description} {variant.attachment && /^https?:\/\//i.test(variant.attachment) && <a href={variant.attachment} rel="noopener noreferrer" target="_blank">{t('附件链接')}</a>}</td></tr>)}</tbody></table></div>
      <div className="settings-card"><h3>{t('指标')}</h3>{(['primary', 'secondary', 'guardrail'] as const).map(role => <p key={role}><strong>{t(roleLabels[role])}</strong>：{document_.metrics[role].map(metric => names[metric] || metric).join('、') || '—'}</p>)}</div>
      <div className="settings-card"><h3>{t('统计设置')}</h3><p className="source-hint">{t(document_.stats.test === 'sequential' ? '序贯检验' : '固定样本检验')} · α = {document_.stats.alpha} · {t('功效')} {percent(document_.stats.power, 0, false)} · {t('计划样本量')} {document_.stats.planned_units ? plain(document_.stats.planned_units, 0) : '—'} · {t(document_.stats.multiple_exposure === 'exclude' ? '剔除多重曝光单元' : '按首次曝光归组')}</p>
        <div className="source-actions"><button type="button" onClick={() => setPower(true)}><Icon name="calculator" size={16} />{t('样本量计算')}</button><button type="button" disabled={!result || busy} onClick={() => void showSql()}><Icon name="sql" size={16} />{t('查看 SQL')}</button></div></div>
      {overlapCard}
      <div className="settings-card"><h3>{t('诊断')}</h3>
        <p className="source-hint">{t('模拟 A/A：把对照组单元按所选次数随机分成两组并逐一检验，显著的比例应接近 α；明显偏高说明方差被低估（例如分析单元与分流单元不一致）。单元抽样：查看前 100 个单元的变体、曝光时间和各指标取值，用于核对口径。')}</p>
        <div className="exp-toolbar">
          <label>{t('随机拆分次数')} <select value={aaRuns} disabled={busy} onChange={event => setAaRuns(Number(event.target.value))}>
            {[10, 25, 50, 100, 200].map(count => <option key={count}>{count}</option>)}
          </select></label>
          <button type="button" disabled={busy || item.running || !document_.start} onClick={() => void simulateAa()}>{busy ? t('计算中…') : t('模拟 A/A')}</button><button type="button" disabled={busy || item.running || !document_.start} onClick={() => void loadSample()}>{t('单元抽样')}</button></div>
      </div>
    </div>}
    {tab === 'history' && <><div className="exp-scorecard" role="region" aria-label={t('历史结果')} aria-busy={!error && (!history || history.page !== pageOf(historyPage, history.total))} tabIndex={0}><table className="reports-table exp-table"><thead><tr><th>{t('分析截止')}</th><th>{t('类型')}</th><th>{t('单元数')}</th><th>{t('健康')}</th><th>{t('建议')}</th><th>{t('计算时间')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {history?.items.length ? history.items.map(entry => <tr key={entry.id}><td>{localDateTime(entry.analysis_end)}</td><td>{t(kindLabels[entry.kind] || entry.kind)}</td><td>{plain(entry.total_units, 0)}</td>
        <td className={`exp-severity exp-severity-${entry.health}`}><Icon name={entry.health === 'ok' ? 'health-ok' : 'health-alert'} size={16} />{t(severityLabel[entry.health])}</td><td>{recommendationText(entry.summary)}</td><td>{formatUpdatedAt(entry.created_at)}</td>
        <td><div className="report-actions"><button onClick={() => void openResult(entry)} title={t('查看')} aria-label={t('查看')}><Icon name="view" /></button></div></td></tr>) : <tr><td colSpan={7} className="reports-empty">{t(!history ? error ? '加载失败' : '加载中…' : '暂无结果')}</td></tr>}
    </tbody></table></div>{history && <Pagination page={pageOf(historyPage, history.total)} total={history.total} onChange={setHistoryPage} />}</>}
    {tab === 'events' && <><div className="exp-preview-actions"><button aria-pressed={alertsOnly} onClick={() => { setEvents(null); setAlertsOnly(!alertsOnly); setEventsPage(0); }}>{t(alertsOnly ? '显示全部日志' : '只看提醒')}</button></div><div className="exp-scorecard" role="region" aria-label={t('日志')} aria-busy={!error && (!events || events.page !== pageOf(eventsPage, events.total))} tabIndex={0}><table className="reports-table exp-table"><thead><tr><th>{t('时间')}</th><th>{t('操作人')}</th><th>{t('操作')}</th><th>{t('详情')}</th></tr></thead><tbody>
      {events?.items.length ? events.items.map(entry => <tr key={entry.id}><td>{formatUpdatedAt(entry.at)}</td><td>{entry.actor || '—'}</td><td>{t(eventLabels[entry.kind] || entry.kind)}</td><td className="exp-wrap">{eventDetail(entry, names)}{entry.snapshot && !!entry.detail.result_id && <button disabled={busy} onClick={() => void openResult({ id: String(entry.detail.result_id) })}>{t(entry.kind === 'alert' ? '查看提醒快照' : '查看决策快照')}</button>}</td></tr>) : <tr><td colSpan={4} className="reports-empty">{t(!events ? error ? '加载失败' : '加载中…' : alertsOnly ? '暂无提醒' : '暂无日志')}</td></tr>}
    </tbody></table></div>{events && <Pagination page={pageOf(eventsPage, events.total)} total={events.total} onChange={setEventsPage} />}</>}
    </div>
    {error && <p role="alert" className="source-error">{error}</p>}
    {interaction && <Modal label={t('交互检验')} onClose={() => setInteraction(null)} className="exp-sql"><h2>{t('交互检验')}</h2><p className="source-hint">{t('按单元在“{0}”中的变体拆分；“（未参与）”是没有进入该实验的单元。', interaction.name)}</p>{interaction.result.independence ? <>
        <p>{t('分配独立性检验')} · n = {plain(interaction.result.independence.total, 0)} · χ² = {plain(interaction.result.independence.statistic, 3)} · df = {interaction.result.independence.df} · p = {pValue(interaction.result.independence.p)}</p>
        <p className="source-hint">{t(interaction.result.independence.sparse ? '存在期望频数小于 5 的组合，卡方近似可能不准确。' : '卡方检验只判断双重曝光单元的分配是否独立，指标效果差异请看异质性检验。')}</p>
      </> : <p className="source-hint">{t('共同曝光的变体组合不足，无法检验分配独立性。')}</p>}
      <SliceView slices={{ [interaction.name]: interaction.result }} names={names} metrics={result?.metrics} /><div className="modal-actions"><button onClick={() => setInteraction(null)}>{t('关闭')}</button></div></Modal>}
    {aa && <Modal label={t('模拟 A/A')} onClose={() => setAa(null)} className="exp-sql"><h2>{t('模拟 A/A')}</h2><p className="source-hint">{t('对照组约 {0} 个单元，随机拆分 {1} 次，α = {2}；超过上限说明该指标的假阳性偏高。', plain(aa.units, 0), aa.salts, aa.alpha)}</p>
      <table className="reports-table exp-table"><thead><tr><th>{t('指标')}</th><th>{t('次数')}</th><th>{t('显著比例')}</th><th>{t('上限')}</th><th>{t('随机拆分的提升范围（95%）')}</th><th>{t('结论')}</th></tr></thead><tbody>{aa.metrics.slice(aaPage * 10, aaPage * 10 + 10).map((row, index) => <tr key={row.metric}><td><button type="button" aria-pressed={aaIndex === aaPage * 10 + index} onClick={() => setAaIndex(aaPage * 10 + index)}>{row.name}</button></td><td>{row.runs}</td><td>{percent(row.rate, 1, false)}</td><td>{percent(row.limit, 1, false)}</td><td>{row.lift_spread ? `[${percent(row.lift_spread[0])}, ${percent(row.lift_spread[1])}]` : '—'}</td><td className={row.suspicious ? 'exp-bad' : 'exp-good'}>{t(row.runs ? row.suspicious ? '假阳性偏高' : '正常' : '样本不足')}</td></tr>)}</tbody></table>
      <Pagination page={aaPage} total={aa.metrics.length} onChange={page => { setAaPage(page); setAaIndex(page * 10); }} />
      {aa.metrics[aaIndex] ? <><p className="source-hint">{aa.metrics[aaIndex].name} · {t('原始 p 值分布')} · {t('固定样本检验')}</p><PDistribution bins={aa.metrics[aaIndex].p_bins} /></> : <p className="source-hint">{t('暂无结果')}</p>}
      <div className="modal-actions"><button onClick={() => setAa(null)}>{t('关闭')}</button></div></Modal>}
    {sample && <Modal label={t('单元抽样')} onClose={() => setSample(null)} className="exp-sql"><h2>{t('单元抽样')}</h2><p className="source-hint">{t('按单元 ID 排序的前 {0} 个单元；显示截尾后的单元级取值，不含事件级分位数。', sample.rows.length)}</p>
      <div className="exp-tile-scroll exp-sample"><table className="reports-table exp-table"><thead><tr><th>{t('单元')}</th><th>{t('变体')}</th><th>{t('曝光时间')}</th>{sample.columns.map(column => <th key={column.id}>{column.name}</th>)}</tr></thead><tbody>{sample.rows.slice(samplePage * 10, samplePage * 10 + 10).map(row => <tr key={row.unit_id}><td className="allow-select">{row.unit_id}</td><td>{row.variant}</td><td>{localDateTime(row.exposed_at)}</td>{row.values.map((value, index) => <td key={index}>{value == null ? '—' : plain(value, 4)}</td>)}</tr>)}</tbody></table></div>
      <Pagination page={samplePage} total={sample.rows.length} onChange={setSamplePage} />
      <div className="modal-actions"><button onClick={() => setSample(null)}>{t('关闭')}</button></div></Modal>}
    {publish && <Modal label={t('发布结果')} onClose={() => { if (!busy) setPublish(null); }}>
      <h2>{t('发布结果')}</h2>
      {publish.url ? <>
        <p><a href={publish.url} target="_blank" rel="noopener noreferrer">{t('查看报表')}</a></p>
        {joined ? <a href={`/portal/${encodeURIComponent(portal)}`} target="_blank" rel="noopener noreferrer">{t('查看门户')}</a>
          : portals.length > 0 ? <div className="exp-toolbar">
            <select aria-label={t('选择门户')} disabled={busy} value={portal} onChange={event => setPortal(event.target.value)}>
              <option value="">{t('选择门户')}</option>
              {portals.map(entry => <option key={entry.id} value={entry.id}>{entry.name}</option>)}
            </select>
            <button disabled={busy || !portal} onClick={async () => {
              setBusy(true); setPublishError('');
              try {
                await send(`/portals/${encodeURIComponent(portal)}/reports/${encodeURIComponent(publish.reportId!)}`, {});
                setJoined(true); onMessage(t('已加入门户'));
              } catch (e) { setPublishError((e as Error).message); }
              finally { setBusy(false); }
            }}>{t('加入门户')}</button>
          </div> : !busy && !publishError && <p className="source-hint">{t('暂无门户，可在门户管理中创建后添加此报表。')}</p>}
      </> :
        <div className="access-form exp-form"><fieldset disabled={busy}>
          <p className="source-hint">{t('新建并发布包含记分卡、森林图和趋势的报表。获得链接的人可查看未限制的实验结果。')}</p>
          <label>{t('名称')}<input maxLength={255} value={publish.name} onChange={event => setPublish({ ...publish, name: event.target.value })} /></label>
          <label>{t('发布后')}<select value={publish.frozen ? 'snapshot' : 'live'} onChange={event => setPublish({ ...publish, frozen: event.target.value === 'snapshot' })}>
            <option value="snapshot">{t('固定发布时的结果')}</option><option value="live">{t('跟随最新结果')}</option>
          </select></label>
        </fieldset></div>}
      {publishError && <p role="alert" className="source-error">{publishError}</p>}
      <div className="modal-actions"><button disabled={busy} onClick={() => setPublish(null)}>{t(publish.url ? '关闭' : '取消')}</button>
        {!publish.url && <button className="primary" disabled={busy || !publish.name.trim()} onClick={async () => {
          setBusy(true); setPublishError('');
          try {
            const published = await onPublish(id, publish.name.trim(), publish.frozen);
            setPublish({ ...publish, ...published });
            setPortals(await request<{ id: string; name: string }[]>('/portals'));
          }
          catch (e) { setPublishError((e as Error).message); }
          finally { setBusy(false); }
        }}>{t('发布')}</button>}
      </div>
    </Modal>}
    {decision && <DecisionForm experiment={item} onClose={() => setDecision(false)} onSaved={value => { setItem(value); onMessage(t('已保存')); }} />}
    {power && <PowerCalculator defaults={powerDefaults(item, result)} onClose={() => setPower(false)} />}
    {sql && <Modal label={t('查看 SQL')} onClose={() => setSql(null)} className="exp-sql"><h2>{t('查看 SQL')}</h2><p className="source-hint">{t(sql.engine === 'duckdb' ? '本地 DuckDB 执行' : '在数据库中执行')}</p><pre className="allow-select">{sqlText(sql)}</pre><div className="modal-actions"><button onClick={() => void navigator.clipboard?.writeText(sqlText(sql)).then(() => onMessage(t('已复制')))}>{t('复制')}</button><button onClick={() => setSql(null)}>{t('关闭')}</button></div></Modal>}
  </section>;
}

function DailyRatios({ result }: { result: Result }) {
  const [requested, setPage] = useState(0);
  const [flagged, setFlagged] = useState(false);
  const daily = result.daily_srm ?? [];
  if (!daily.length) return null;
  const rows = flagged ? daily.filter(row => row.total >= 100 && row.p_value < 0.001) : daily;
  const variants = [result.analysis.control, ...result.analysis.treatments];
  const page = pageOf(requested, rows.length);
  return <div className="settings-card">
    <div className="exp-toolbar"><strong>{t('每日样本比例')}</strong>
      <button type="button" aria-pressed={flagged} onClick={() => { setFlagged(!flagged); setPage(0); }}>{t(flagged ? '显示全部日期' : '只看失衡日期')}</button>
    </div>
    <p className="source-hint">{t('按首次曝光日期统计。当天至少 100 个单元且 p < 0.001 时标为失衡。')}</p>
    <div className="exp-scorecard" role="region" aria-label={t('每日样本比例')} tabIndex={0}>
      <table className="reports-table exp-table"><thead><tr><th>{t('日期')}</th><th>{t('单元数')}</th>
        {variants.map(key => <th key={key}>{key}</th>)}<th>{t('p 值')}</th><th>{t('状态')}</th></tr></thead>
        <tbody>{rows.length ? rows.slice(page * 10, page * 10 + 10).map(row => {
          const bad = row.total >= 100 && row.p_value < 0.001;
          return <tr key={row.day}><td>{row.day}</td><td>{plain(row.total, 0)}</td>
            {variants.map(key => <td key={key}>{plain(row.observed[key] ?? 0, 0)} · {percent((row.observed[key] ?? 0) / row.total, 1, false)}</td>)}
            <td>{pValue(row.p_value)}</td><td className={bad ? 'exp-bad' : 'access-muted'}>{t(row.total < 100 ? '样本不足' : bad ? '比例失衡' : '正常')}</td></tr>;
        }) : <tr><td className="reports-empty" colSpan={variants.length + 4}>{t('没有失衡日期')}</td></tr>}</tbody>
      </table>
    </div>
    {rows.length > 10 && <Pagination page={page} total={rows.length} onChange={setPage} />}
  </div>;
}

function checkContext(check: Check, names: Record<string, string>, result: Result | null) {
  const detail = check.detail;
  if (!detail) return '';
  if (typeof detail.source === 'string') return result?.source_names?.[detail.source] ?? detail.source;
  if (typeof detail.metric === 'string') return [names[detail.metric] || detail.metric, detail.variant].filter(Boolean).join(' · ');
  if (check.code === 'assignment_mismatch') return [detail.layer, t('不一致 {0} / {1}', detail.errors, detail.count)].join(' · ');
  if (check.code === 'unknown_variants' && detail.variants) return Object.entries(detail.variants).map(([key, n]) => key + ' (' + n + ')').join(', ');
  return '';
}

function checkValue(check: Check): string {
  if (check.code === 'srm' || check.code === 'daily_srm' || check.code === 'pre_period_bias') return `p = ${pValue(Number(check.value))}${check.detail?.day ? ` · ${check.detail.day}` : ''}`;
  if (check.code === 'assignment_mismatch') return percent(Number(check.value), 3, false);
  if (check.code === 'multiple_exposure' || check.code === 'unmatched' || check.code === 'null_rows') return percent(Number(check.value), 2, false);
  if (typeof check.value === 'number') return plain(check.value, 0) + (check.threshold != null && check.code === 'underpowered' ? ` / ${plain(check.threshold, 0)}` : '');
  return check.value != null ? String(check.value) : '—';
}

function sqlText(sql: { health: string; metrics: string; slices?: Record<string, string> }): string {
  return [sql.health && `-- ${t('健康检查')}\n${sql.health}`, sql.metrics && `-- ${t('指标')}\n${sql.metrics}`, ...Object.entries(sql.slices || {}).map(([name, text]) => `-- ${t('切片')}: ${name}\n${text}`)].filter(Boolean).join('\n\n');
}

function eventDetail(entry: EventItem, names: Record<string, string>): string {
  const detail = entry.detail || {};
  const parts: string[] = [];
  if (entry.kind === 'alert' && detail.text) return String(detail.text);
  if (detail.skip_power) parts.push(t('已跳过功效分析'));
  if (Array.isArray(detail.metrics)) parts.push(detail.metrics.map(id => names[id] || id).join(', '));
  if (Array.isArray(detail.fields)) {
    const labels: Record<string, string> = { key: '实验 key', variants: '变体', audience: '目标人群', assignment_source_id: '分流来源', start: '开始时间', timezone: '时区', hypothesis: '假设', primary: '主指标', stats: '统计设置' };
    parts.push(t('字段') + '：' + detail.fields.map(field => t(labels[field] || field)).join(', '));
  }
  if (detail.reason) parts.push(t('原因') + '：' + String(detail.reason));
  if (detail.type) parts.push(t(decisionLabels[String(detail.type)] || String(detail.type)));
  return parts.join(' · ') || '—';
}

function powerDefaults(item: ExperimentItem, result: Result | null) {
  const primary = result?.analysis.comparisons.find(value => value.role === 'primary' && value.control);
  const definition = primary ? result!.metrics[primary.metric]?.definition : undefined;
  const control = primary?.control;
  const proportion = definition && (definition.type === 'proportion' || definition.type === 'retention');
  return { kind: proportion ? 'proportion' as const : 'mean' as const, mean: control?.estimate, sd: control && !proportion ? Math.sqrt(control.variance * control.n) : undefined,
    baseline: item.document?.assignment_source_id && item.primary_metrics.length ? { key: item.key, design: item.document } : undefined,
    primaryCount: item.primary_metrics.length, cuped: item.document?.stats.cuped && (!definition || (definition.type !== 'retention' && !!definition.cuped?.enabled)),
    variants: item.document?.variants, alpha: item.document?.stats.alpha, power: item.document?.stats.power, sequential: item.document?.stats.test === 'sequential' };
}
