import { api, json } from '../dashboard';
import { getLocale, t } from '../i18n';

export type Field = { name: string; type: string; display_name: string };
export type DatasetOption = { id: string; name: string; dynamic: boolean; row_count: number; fields: Field[] };
export type SourceItem = { id: string; local_id: number; name: string; kind: 'assignment' | 'fact'; dataset_id: string; dataset_name: string | null; dynamic: boolean; mapping: Record<string, string>; description: string; version: number; references: { metrics: string[]; experiments: string[] } };
export type Filter = { column: string; op: 'in' | 'not_in'; values: (string | null)[] };
export type Part = { expression?: string | null; fact_source_id?: string | null; column?: string | null; aggregation: 'sum' | 'count' | 'count_distinct' | 'max' | 'min'; filters?: Filter[] };
export type MetricDefinitionSpec = {
  tags?: string[];
  type: 'mean' | 'proportion' | 'retention' | 'ratio' | 'quantile'; fact_source_id: string; quantile: { q: number; level?: 'unit' | 'event' }; value: Part; denominator: Part | null; filters: Filter[];
  window: { delay_hours: number; length_hours: number | null }; retention: { day_from: number; day_to: number }; proportion: { min_count: number };
  winsorize: { mode: 'none' | 'fixed' | 'percentile'; upper: number | null; ignore_zeros: boolean }; direction: 'increase' | 'decrease';
  cuped: { enabled: boolean; pre_days: number; metric_id?: string }; guardrail_margin: number; format: { kind: 'integer' | 'decimal' | 'percent'; decimals: number };
};
export type MetricItem = { id: string; local_id: number; name: string; description: string; status: 'draft' | 'certified' | 'deprecated'; owner: string; definition: MetricDefinitionSpec; version: number; history_count?: number; history: { version: number; changed_at: string; actor: string; name?: string; description?: string; owner?: string; definition: MetricDefinitionSpec }[]; updated_at: string | null; references: string[] };
export type Variant = { attachment?: string; key: string; name: string; weight: number; is_control: boolean; description: string };
export type StatsSettings = { engine: 'frequentist' | 'bayesian'; test: 'sequential' | 'fixed'; alpha: number; power: number; cuped: boolean; multiple_exposure: 'exclude' | 'first'; planned_units: number | null; compute: 'auto' | 'local' | 'warehouse'; bayes_prior_sd: number | null };
export type ExperimentDocument = {
  description: string; team?: string; tags: string[]; hypothesis: { change: string; metric: string; expectation: string; reason: string }; variants: Variant[];
  assignment_source_id: string | null; start: string | null; end: string | null; timezone: string; metrics: { primary: string[]; secondary: string[]; guardrail: string[]; post_hoc?: string[] };
  stats: StatsSettings; schedule: { enabled: boolean; time: string; timezone: string }; is_aa: boolean; global_holdout?: boolean; audience?: Filter[]; decision?: Decision; design_changed?: boolean; abort_reason?: string;
  slices: string[]; notify: NotifySettings; depends_on?: string[];
};
export type NotifySettings = { email?: boolean; webhook: string; style: 'generic' | 'slack' | 'wecom' | 'feishu' | 'dingtalk'; events: ('recommendation' | 'health' | 'sample' | 'final' | 'significant' | 'guardrail' | 'deadline')[]; language: 'zh' | 'en' };
export type SliceComparison = Pick<Comparison, 'metric' | 'role' | 'variant' | 'type' | 'direction' | 'lift' | 'ci' | 'p_value' | 'p_adjusted' | 'significant' | 'outcome' | 'flags'> & { control_n?: number; treatment_n?: number; control_value?: number; treatment_value?: number };
export type SliceResult = { correction?: 'bh'; segments: { value: string; units: Record<string, number>; total_units: number; comparisons: SliceComparison[] }[];
  heterogeneity: { metric: string; variant: string; q: number; df: number; p: number; i2: number; heterogeneous: boolean }[]; alpha: number };
export const segmentLabel = (value: string) => value === '__null__' ? t('（空）') : value === '__other__' ? t('（其他）') : value === '__none__' ? t('（未参与）') : value;
export type Decision = { type: 'ship' | 'no_ship' | 'iterate' | 'inconclusive'; variant: string | null; reason: string; learnings: string; next_steps: string; links: string[]; result_id?: string | null; decided_at?: string; actor?: string };
export type Estimate = { n: number; estimate: number; variance: number; numerator?: number; denominator?: number; unadjusted?: number };
export type Comparison = {
  metric: string; role: 'primary' | 'secondary' | 'guardrail'; variant: string; type: string; direction: 'increase' | 'decrease'; control?: Estimate | null; treatment?: Estimate | null;
  lift?: number; ci?: [number, number]; difference?: number; difference_ci?: [number, number]; welch_p?: number; welch_df?: number; bootstrap_difference_ci?: [number, number]; p_current?: number; p_value?: number; p_adjusted?: number; significant?: boolean;
  outcome?: 'good' | 'bad' | 'neutral'; guardrail?: 'pass' | 'fail' | 'inconclusive'; cuped?: { theta: number; variance_reduction: number } | null;
  bayes?: { chance_to_win: number; expected_loss: number; credible_interval: [number, number] }; flags: string[]; margin?: number | null; alpha_used?: number;
};
export function comparisonVerdict(item: Comparison, critical = false) {
  if (critical) return t('结果不可信');
  if (item.flags?.includes('insufficient')) return t('样本不足');
  if (item.flags?.includes('underpowered')) return t('未达计划样本量');
  if (item.role === 'guardrail' && item.guardrail) return t({ pass: '通过', fail: '未通过', inconclusive: '未定' }[item.guardrail]);
  return t(item.outcome === 'good' ? '显著变好' : item.outcome === 'bad' ? '显著变差' : '不显著');
}

export function comparisonTone(item: Comparison, critical = false) {
  if (critical || item.flags?.includes('underpowered') || item.flags?.includes('insufficient')) return 'neutral';
  return item.role === 'guardrail' ? { pass: 'good', fail: 'bad', inconclusive: 'neutral' }[item.guardrail || 'inconclusive'] : item.outcome || 'neutral';
}

export type Check = { code: string; severity: 'ok' | 'info' | 'warn' | 'critical'; value?: number | string; threshold?: number; detail?: Record<string, unknown> };
export type Analysis = { is_aa?: boolean; control: string; treatments: string[]; comparisons: Comparison[]; units: Record<string, number>; total_units: number; planned_units: number | null;
  settings: { alpha: number; test: string; engine: string; cuped: boolean; bayes_prior_sd: number | null }; summary?: { recommendation: string; variant?: string; reasons: string[] };
  slices?: Record<string, SliceResult> };
export type Result = { post_hoc?: string[]; id: string; created_at: string; kind: string; engine: string; duration_seconds: number | null; analysis_end: string; start: string; metrics: Record<string, { name: string; definition: MetricDefinitionSpec }>;
  source_names?: Record<string, string>; daily_srm?: { day: string; observed: Record<string, number>; p_value: number; total: number }[];
  analysis: Analysis; health: Check[]; daily: { day: string; variant: string; n: number }[]; snapshot_ids: Record<string, string | null> | null; sql_hash: string };
export type ResultSummary = { id: string; created_at: string; kind: string; engine: string; health: 'ok' | 'warn' | 'critical'; summary?: Analysis['summary']; total_units: number; analysis_end: string;
  primary: { metric: string; variant: string; lift?: number; ci?: [number, number]; outcome?: string; flags: string[] }[] };
export type ExperimentItem = { id: string; local_id: number; key: string; name: string; status: Status; alerts?: number; hypothesis?: ExperimentDocument['hypothesis']; owner: string; version: number; start: string | null; end: string | null; tags: string[];
  running: boolean; last_run_at: string | null; next_run_at: string | null; duration_seconds: number | null; last_error: string | null; latest: ResultSummary | null; created_at: string | null;
  decision?: Decision | null; primary_metrics: string[]; document?: ExperimentDocument; result?: Result | null };
export type Status = 'draft' | 'running' | 'stopped' | 'decided' | 'archived' | 'aborted' | 'template';

export const statusLabels: Record<Status, string> = { draft: '草稿', running: '运行中', stopped: '已停止', decided: '已决策', archived: '已归档', aborted: '已中止', template: '模板' };
export const typeLabels: Record<string, string> = { mean: '均值', proportion: '比例', retention: '留存', ratio: '比率', quantile: '分位数' };
export const roleLabels: Record<string, string> = { primary: '主指标', secondary: '次要指标', guardrail: '护栏指标' };
export const decisionLabels: Record<string, string> = { ship: '上线', no_ship: '不上线', iterate: '迭代后重测', inconclusive: '无结论' };
export const recommendationLabels: Record<string, string> = { ship: '建议上线 {0}', no_ship: '建议不上线', keep_running: '继续运行', investigate: '数据异常，请先排查', no_effect: '无显著差异' };
export const reasonLabels: Record<string, string> = {
  health_critical: '健康检查存在严重问题，结果不可信', insufficient_data: '样本不足，暂不能得出结论', guardrail_failed: '护栏指标显著变差', primary_worse: '主指标显著变差',
  aa_difference: 'A/A 测试发现显著差异，请排查分流和指标', aa_calibration: 'A/A 校准不提供上线建议', guardrail_pending: '护栏指标尚未通过非劣效检验',
  primary_better: '主指标显著变好', guardrails_pass: '护栏指标未变差', underpowered: '未达到计划样本量（固定样本检验）', not_yet_significant: '尚未显著，序贯检验可继续观察',
  no_significant_difference: '已达计划样本量，主指标无显著差异',
};

// Error text: structured details carry a message (start checks, reason required); others come from api().
export async function request<T = unknown>(path: string, options?: RequestInit): Promise<T> {
  try { return await api(path, options); }
  catch (error) {
    const detail = (error as { detail?: { message?: string } }).detail;
    if (detail && typeof detail === 'object' && !Array.isArray(detail) && detail.message) throw Object.assign(new Error(t(detail.message)), { detail });
    throw error;
  }
}
export const send = (path: string, body: unknown, method = 'POST') => request(path, { ...json(body), method });

const numberFormats = new Map<string, Intl.NumberFormat>();
function numberFormat(min: number, max: number, style: 'percent' | 'decimal' = 'decimal') {
  const locale = getLocale(), key = [locale, style, min, max].join('/');
  let format = numberFormats.get(key);
  if (!format) {
    format = new Intl.NumberFormat(locale, { style, minimumFractionDigits: min, maximumFractionDigits: max });
    numberFormats.set(key, format);
  }
  return format;
}

export function differenceValue(value: number | null | undefined, definition?: Partial<MetricDefinitionSpec>): string {
  if (value == null || !Number.isFinite(value)) return '—';
  if (definition?.type === 'proportion' || definition?.type === 'retention' || definition?.format?.kind === 'percent')
    return t('{0} 个百分点', plain(value * 100, Math.max(definition?.format?.decimals ?? 2, 1)));
  return plain(value, definition?.format?.kind === 'integer' ? 0 : definition?.format?.decimals ?? 4);
}

export function percent(value: number | null | undefined, digits = 2, signed = true): string {
  if (value == null || !Number.isFinite(value)) return '—';
  const text = numberFormat(digits, digits, 'percent').format(value);
  return signed && value > 0 ? '+' + text : text;
}
export function plain(value: number | null | undefined, digits = 2): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return numberFormat(0, digits).format(value);
}
// A metric value shown with its display format; proportions and retention are rates.
export function metricValue(value: number | null | undefined, definition?: MetricDefinitionSpec): string {
  if (value == null || !Number.isFinite(value)) return '—';
  if (!definition) return plain(value, 4);
  if (definition.type === 'proportion' || definition.type === 'retention' || definition.format?.kind === 'percent') return percent(value, Math.max(definition.format?.decimals ?? 2, 1), false);
  const decimals = definition.format?.kind === 'integer' ? 0 : definition.format?.decimals ?? 2;
  return numberFormat(decimals, decimals).format(value);
}
export function pValue(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return value < 0.001 ? '<0.001' : value.toFixed(3);
}
export function localDateTime(value: string | null | undefined): string {
  return value ? value.replace('T', ' ').slice(0, 16) : '—';
}
export function recommendationText(summary?: Analysis['summary']): string {
  if (!summary) return '—';
  return t(recommendationLabels[summary.recommendation] || summary.recommendation, summary.variant || '');
}
export const emptyDefinition = (): MetricDefinitionSpec => ({
  type: 'mean', fact_source_id: '', value: { column: null, aggregation: 'sum' }, denominator: null, filters: [], window: { delay_hours: 0, length_hours: null },
  retention: { day_from: 1, day_to: 1 }, proportion: { min_count: 1 }, quantile: { q: 0.5 }, winsorize: { mode: 'none', upper: null, ignore_zeros: true }, direction: 'increase',
  cuped: { enabled: true, pre_days: 14 }, guardrail_margin: 0.01, format: { kind: 'decimal', decimals: 2 },
});
export const pageOf = (requested: number, total: number) => Math.min(requested, Math.max(0, Math.ceil(total / 10) - 1));
