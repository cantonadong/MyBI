import { useState } from 'react';
import { t } from '../i18n';
import { type ExperimentDocument, type StatsSettings, type Variant, percent, plain, send } from './common';
import { Modal } from './Modal';

type Baseline = { mean: number; sd: number; correlation: number };
type Estimate = Baseline & { kind: 'mean' | 'proportion'; daily_units: number; uncapped: Baseline | null; metric_type: string };
type PowerResult = { total_units: number; per_variant: number[]; days: number | null; days_without_cuped: number | null; fixed_units: number; inflation: number; alpha_per_comparison: number; mde_curve: { days: number; units: number; mde: number }[] };
export type PowerDefaults = { primaryCount?: number; cuped?: boolean; baseline?: { key: string; design: ExperimentDocument }; kind?: 'mean' | 'proportion'; mean?: number; sd?: number; variants?: Variant[]; alpha?: number; power?: number; sequential?: boolean };

// 样本量计算: total units / days needed to detect a relative MDE; sequential testing needs more units than fixed.
export function PowerCalculator({ defaults, onClose, onApply }: { defaults: PowerDefaults; onClose: () => void; onApply?: (settings: Pick<StatsSettings, 'planned_units' | 'alpha' | 'power' | 'test'>) => void }) {
  const [form, setForm] = useState({ kind: defaults.kind || 'proportion', mean: defaults.mean ?? 0.05, sd: defaults.sd ?? 1, mde: 0.05, alpha: defaults.alpha ?? 0.05, power: defaults.power ?? 0.8,
    daily_units: 10000, correlation: 0, sequential: defaults.sequential ?? true });
  const [population, setPopulation] = useState(!defaults.baseline?.key);
  const [historical, setHistorical] = useState<Estimate | null>(null);
  const [days, setDays] = useState(28);
  const [absolute, setAbsolute] = useState(false);
  const [split, setSplit] = useState([1, 1]);
  const weights = defaults.variants?.map(variant => variant.weight) ?? split;
  const control = defaults.variants?.findIndex(variant => variant.is_control) ?? 0;
  const primaryCount = Math.max(1, defaults.primaryCount ?? 1);
  const comparisons = primaryCount * (weights.length - 1);
  const changed = form.alpha !== defaults.alpha || form.power !== defaults.power || form.sequential !== defaults.sequential;
  const total = weights.reduce((sum, weight) => sum + weight, 0);
  const [result, setResult] = useState<PowerResult | null>(null), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const number = (key: keyof typeof form, scale = 1) => ({ value: +((form[key] as number) * scale).toFixed(6), onChange: (event: { target: { value: string } }) => setForm({ ...form, [key]: Number(event.target.value) / scale }) });
  const estimate = async () => {
    if (!defaults.baseline) return;
    const { key, design } = defaults.baseline;
    setBusy(true); setResult(null); setHistorical(null); setError('');
    try {
      const baseline = await send(`/experiments/power/baseline?days=${days}&population=${population}`, {
        key: key || 'baseline', name: key || 'baseline', variants: design.variants, metrics: { primary: design.metrics.primary.slice(0, 1) },
        assignment_source_id: design.assignment_source_id, audience: design.audience, timezone: design.timezone, stats: design.stats,
      }) as Estimate;
      const { kind, mean, sd, daily_units, correlation } = baseline;
      setHistorical(baseline);
      setForm({ ...form, kind, mean, sd, daily_units, correlation: defaults.cuped === false ? 0 : correlation });
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  const calculate = async () => {
    setBusy(true); setError(''); setResult(null);
    try { setResult(await send('/experiments/power', { ...form, correlation: defaults.cuped === false ? 0 : form.correlation, primary_count: primaryCount, control_index: control, mde: absolute && form.mean > 0 ? form.mde / form.mean : form.mde, sd: form.kind === 'mean' ? form.sd : null, weights }) as PowerResult); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return <Modal label={t('样本量计算')} onClose={onClose} className="exp-power">
    <h2>{t('样本量计算')}</h2>
    <div className="access-form exp-form"><fieldset disabled={busy} onChange={() => { setResult(null); setError(''); }}>
      {defaults.baseline && <div className="exp-inline">
        <label>{t('最近天数')}<input type="number" min={1} max={365} value={days} onChange={event => { setHistorical(null); setDays(Number(event.target.value)); }} /></label>
        <label>{t('估算人群')}<select value={population ? 'source' : 'control'} onChange={event => { setHistorical(null); setPopulation(event.target.value === 'source'); }}>
          <option value="control" disabled={!defaults.baseline.key}>{t('当前实验对照组')}</option>
          <option value="source">{t('分流来源全部实验')}</option>
        </select></label>
        <button type="button" onClick={() => void estimate()}>{t('估算首个主指标')}</button>
      </div>}
      {population && defaults.baseline && <p className="source-hint">{t('按时间范围内每个单元的首次曝光过滤目标人群，跨实验去重。预计天数假设这些单元均参与新实验。')}</p>}
      {historical?.uncapped && <div className="exp-scorecard">
        <table className="reports-table exp-table"><thead><tr><th>{t('历史估算')}</th><th>{t('基线均值')}</th><th>{t('标准差')}</th></tr></thead>
          <tbody>{[historical.uncapped, historical].map((entry, i) => <tr key={i}><td>{t(i ? '截尾后' : '截尾前')}</td><td>{plain(entry.mean, 6)}</td><td>{plain(entry.sd, 6)}</td></tr>)}</tbody>
        </table></div>}
      {historical && ['ratio', 'quantile'].includes(historical.metric_type) && <p className="source-hint">{t('比率或分位数按历史估计量方差换算等效标准差，使用均值模型近似规划。')}</p>}
      <div className="link-type-switch">{(['proportion', 'mean'] as const).map(kind => <button key={kind} type="button" aria-pressed={form.kind === kind} onClick={() => { setResult(null); setError(''); setForm({ ...form, kind }); }}>{t(kind === 'proportion' ? '比例指标' : '均值指标')}</button>)}</div>
      <div className="exp-inline">
        {form.kind === 'proportion' ? <label>{t('基线转化率（%）')}<input type="number" min={0.01} max={99.99} step={0.1} {...number('mean', 100)} /></label>
          : <><label>{t('基线均值')}<input type="number" step="any" {...number('mean')} /></label><label>{t('标准差')}<input type="number" step="any" min={0} {...number('sd')} /></label></>}
        <label>MDE<select value={absolute ? 'absolute' : 'relative'} onChange={event => {
          setAbsolute(event.target.value === 'absolute');
          if (form.mean > 0) setForm({ ...form, mde: absolute ? form.mde / form.mean : form.mde * form.mean });
        }}><option value="relative">{t('相对提升')}</option><option value="absolute">{t('绝对差值')}</option></select></label>
        <label>{t(!absolute ? '最小可检测提升（%）' : form.kind === 'proportion' ? '绝对差值（百分点）' : '绝对差值')}<input type="number" min={0} step="any" {...number('mde', absolute && form.kind === 'mean' ? 1 : 100)} /></label>
      </div>
      <div className="exp-inline">
        <label>{t('显著性水平 α')}<input type="number" min={0.001} max={0.2} step={0.001} {...number('alpha')} /></label>
        <label>{t('统计功效（%）')}<input type="number" min={50} max={99} step="any" {...number('power', 100)} /></label>
        <label>{t('每日新进单元数')}<input type="number" min={1} {...number('daily_units')} /></label>
      </div>
      <div className="exp-inline">
        <label>{t('CUPED 相关系数')}<input type="number" min={0} max={0.99} step={0.01} disabled={defaults.cuped === false} {...number('correlation')} /></label>
        <label className="exp-check"><input type="checkbox" checked={form.sequential} onChange={event => setForm({ ...form, sequential: event.target.checked })} />{t('序贯检验（可随时查看）')}</label>
      </div>
      {!defaults.variants && <div className="exp-inline">
        <label>{t('组数（含对照组）')}<select value={split.length} onChange={event => setSplit(Array(Number(event.target.value)).fill(1))}>{Array.from({ length: 9 }, (_, i) => <option key={i}>{i + 2}</option>)}</select></label>
        {split.map((value, i) => <label key={i}>{i ? t('实验组 {0} 权重', i) : t('对照组权重')}<input type="number" min={0} step="any" value={value} onChange={event => setSplit(split.map((w, j) => i === j ? Number(event.target.value) : w))} /></label>)}
      </div>}
      <p className="source-hint">{t('流量权重')}：{weights.map((value, i) => [defaults.variants?.[i]?.key, total ? percent(value / total, 1, false) : '—'].join(' ')).join(' / ')}</p>
      {defaults.cuped === false && <p className="source-hint">{t('实验或首个主指标未启用 CUPED，样本量按未缩减方差估算。')}</p>}
      {primaryCount > 1 && <p className="source-hint">{t('按 {0} 个主指标校正。历史基线取首个主指标，其他指标可能需要更多样本。', primaryCount)}</p>}
      <div className="source-actions"><button type="button" onClick={() => void calculate()}>{busy ? t('计算中…') : t('计算')}</button></div>
    </fieldset></div>
    {result && <div className="exp-power-result">
      <p><strong>{plain(result.total_units, 0)}</strong> {t('个单元（合计）')} · {t('各组')} {result.per_variant.map(value => plain(value, 0)).join(' / ')}{result.days != null && <> · {t('约 {0} 天', result.days)}</>}</p>
      {comparisons > 1 && <p className="source-hint">{t('共 {0} 项比较，按每项 α = {1} 规划。', comparisons, plain(result.alpha_per_comparison, 8))}</p>}
      {defaults.cuped !== false && form.correlation > 0 && result.days_without_cuped != null && result.days != null && <p className="source-hint">{t('未使用 CUPED 约 {0} 天，使用后约 {1} 天', result.days_without_cuped, result.days)}</p>}
      {Math.min(...result.per_variant) === 30 && <p className="source-hint">{t('样本量按每组至少 30 个单元规划')}</p>}
      {form.sequential && <p className="source-hint">{t('序贯检验所需样本是固定样本的 {0} 倍，但可以随时查看结果并提前停止', plain(result.inflation, 2))}</p>}
      {result.days != null && result.days < 7 && <p className="source-hint">{t('建议至少运行 7 天，覆盖完整的周周期')}</p>}
      {result.mde_curve.length > 0 && <table className="reports-table exp-table"><thead><tr><th>{t('运行天数')}</th><th>{t('单元数')}</th><th>{t('可检测提升')}</th></tr></thead>
        <tbody>{result.mde_curve.map(item => <tr key={item.days}><td>{item.days}</td><td>{plain(item.units, 0)}</td><td>{absolute ? form.kind === 'mean' ? plain(item.mde * form.mean, 6) : t('{0} 个百分点', plain(item.mde * form.mean * 100, 3)) : percent(item.mde, 2, false)}<div className="exp-progress"><span style={{ width: 100 * item.mde / result.mde_curve[0].mde + '%' }} /></div></td></tr>)}</tbody></table>}
    </div>}
    {result && onApply && changed && <p className="source-hint exp-warning">{t('同时更新实验设置：α = {0}，功效 {1}，{2}。', form.alpha, percent(form.power, 2, false), t(form.sequential ? '序贯检验' : '固定样本检验'))}</p>}
    {error && <p role="alert" className="source-error">{error}</p>}
    <div className="modal-actions"><button onClick={onClose}>{t('关闭')}</button>{onApply && <button className="primary" disabled={busy || !result} onClick={() => { onApply({ planned_units: result!.total_units, alpha: form.alpha, power: form.power, test: form.sequential ? 'sequential' : 'fixed' }); onClose(); }}>{t(changed ? '写入样本量和统计设置' : '写入计划样本量')}</button>}</div>
  </Modal>;
}
