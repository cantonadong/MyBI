import { useEffect, useState } from 'react';
import { getLocale, t } from '../i18n';
import { Pagination } from '../Pagination';
import { Icon } from '../Icon';
import { TimePicker } from '../TimePicker';
import { TimezoneSelect } from '../TimezoneSelect';
import { defaultScheduleTime, localTimeZone } from '../dateTime';
import { type DatasetOption, type ExperimentDocument, type ExperimentItem, type MetricItem, type NotifySettings, type SourceItem, type Variant, pageOf, percent, request, send, typeLabels } from './common';

const notifyEvents: [NotifySettings['events'][number], string][] = [['recommendation', '建议变化'], ['health', '健康检查出现严重问题'], ['sample', '达到计划样本量'], ['deadline', '达到计划结束时间'], ['final', '最终结果'], ['significant', '序贯检验主指标首次显著'], ['guardrail', '护栏指标未通过']];
const notifyStyles: [NotifySettings['style'], string][] = [['generic', '通用 JSON / Slack'], ['wecom', '企业微信'], ['feishu', '飞书'], ['dingtalk', '钉钉']];
import { FiltersEditor } from './MetricLibrary';
import { DiscoverDialog, type Discovered } from './SourcesPage';
import { PowerCalculator } from './PowerCalculator';

type Form = { name: string; key: string; owner: string; reason: string; document: ExperimentDocument };

function nowLocal() {
  const now = new Date();
  return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export function newDocument(): ExperimentDocument {
  const zone = localTimeZone();
  return {
    description: '', tags: [], hypothesis: { change: '', metric: '', expectation: '', reason: '' },
    variants: [{ key: 'control', name: t('对照组'), weight: 0.5, is_control: true, description: '' }, { key: 'treatment', name: t('实验组'), weight: 0.5, is_control: false, description: '' }],
    assignment_source_id: null, start: nowLocal(), end: null, timezone: zone, metrics: { primary: [], secondary: [], guardrail: [] },
    stats: { engine: 'frequentist', test: 'sequential', alpha: 0.05, power: 0.8, cuped: true, multiple_exposure: 'exclude', planned_units: null, compute: 'auto', bayes_prior_sd: null },
    schedule: { enabled: true, time: defaultScheduleTime(), timezone: zone }, is_aa: false,
    slices: [], depends_on: [], notify: { webhook: '', style: 'generic', events: ['recommendation', 'health', 'sample', 'final', 'significant', 'guardrail', 'deadline'], language: getLocale() === 'en' ? 'en' : 'zh' },
  };
}

export function ExperimentEditor({ experiment, onSaved, onCancel, onMessage, sourceId, discoveredItem }: { sourceId?: string; discoveredItem?: Discovered; experiment: ExperimentItem | null; onSaved: (item: ExperimentItem) => void; onCancel: () => void; onMessage: (text: string) => void }) {
  const [form, setForm] = useState<Form>(() => ({ name: experiment?.name || '', key: experiment?.key || '', owner: experiment?.owner || '', reason: '', document: { ...newDocument(), assignment_source_id: sourceId || null, ...(experiment?.document || {}) } }));
  const [tags, setTags] = useState(() => form.document.tags.join(', '));
  const [sources, setSources] = useState<SourceItem[]>([]), [metrics, setMetrics] = useState<MetricItem[]>([]), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [discovered, setDiscovered] = useState<{ source: SourceItem; items: Discovered[]; engine: string } | null>(null), [power, setPower] = useState(false);
  const [defaultsReady, setDefaultsReady] = useState(!!experiment);
  const [emailReady, setEmailReady] = useState(false);
  const [datasets, setDatasets] = useState<DatasetOption[]>([]), [tasks, setTasks] = useState<{ id: string; name: string }[]>([]);
  useEffect(() => {
    if (!experiment) {
      request<ExperimentDocument['stats']>('/experiments/stats-defaults').then(stats => {
        setForm(current => ({ ...current, document: { ...current.document, stats } }));
        setDefaultsReady(true);
      }).catch(e => setError(e.message));
    }
    request<{ email: boolean }>('/experiments/notify-channels').then(result => setEmailReady(result.email)).catch(() => setEmailReady(false));
    request<SourceItem[]>('/experiment-sources').then(setSources).catch(e => setError(e.message));
    request<DatasetOption[]>('/experiment-sources/datasets').then(setDatasets).catch(() => {});
    Promise.all(['/scheduled-queries', '/scheduled-queries/reports'].map(path => request<{ id: string; name: string }[]>(path)))
      .then(([tasks, reports]) => setTasks([...tasks, ...reports.map(item => ({ ...item, name: t('报表') + ' · ' + item.name }))])).catch(e => setError(e.message));
    request<MetricItem[]>('/experiment-metrics?compact=true').then(setMetrics).catch(e => setError(e.message));
  }, []);
  const d = form.document, set = (patch: Partial<ExperimentDocument>) => setForm({ ...form, document: { ...d, ...patch } });
  const running = experiment && experiment.status !== 'draft' && experiment.status !== 'template';
  const assignments = sources.filter(item => item.kind === 'assignment');
  const setVariant = (index: number, patch: Partial<Variant>) => set({ variants: d.variants.map((variant, position) => position === index ? { ...variant, ...patch } : patch.is_control ? { ...variant, is_control: false } : variant) });
  const weightSum = d.variants.reduce((total, variant) => total + variant.weight, 0);
  const roleOf = (id: string) => (['primary', 'secondary', 'guardrail'] as const).find(role => d.metrics[role].includes(id)) || '';
  const setRole = (id: string, role: string) => set({ metrics: { ...d.metrics, primary: d.metrics.primary.filter(value => value !== id), secondary: d.metrics.secondary.filter(value => value !== id), guardrail: d.metrics.guardrail.filter(value => value !== id), ...(role ? { [role]: [...d.metrics[role as 'primary'].filter(value => value !== id), id] } : {}) } });
  const discover = async () => {
    const source = sources.find(item => item.id === d.assignment_source_id);
    if (!source) return;
    setBusy(true); setError('');
    try { const result = await send(`/experiment-sources/${source.id}/discover`, {}) as { engine: string; experiments: Discovered[] }; setDiscovered({ source, items: result.experiments, engine: result.engine }); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  const useDiscovered = (item: Discovered) => {
    const keys = item.variants.map(variant => variant.key).sort((a, b) => Number(/control|ctrl|base|^a$|对照/i.test(b)) - Number(/control|ctrl|base|^a$|对照/i.test(a)));
    const weight = +(1 / keys.length).toFixed(6);
    setForm({ ...form, key: item.key, name: form.name || item.key, document: { ...d, variants: keys.map((key, index) => ({ key, name: key, weight: index === keys.length - 1 ? +(1 - weight * (keys.length - 1)).toFixed(6) : weight, is_control: index === 0, description: '' })), start: item.first_seen?.slice(0, 16).replace(' ', 'T') || d.start } });
    setDiscovered(null);
  };
  useEffect(() => { if (discoveredItem) useDiscovered(discoveredItem); }, [discoveredItem]);
  const save = async () => {
    setBusy(true); setError('');
    try {
      const body = { ...d, name: form.name, key: form.key, owner: form.owner, version: experiment?.version, reason: form.reason, metrics: { primary: d.metrics.primary, secondary: d.metrics.secondary, guardrail: d.metrics.guardrail } };
      const saved = await send(experiment ? `/experiments/${experiment.id}` : '/experiments', body, experiment ? 'PUT' : 'POST') as ExperimentItem;
      onMessage(t('已保存')); onSaved(saved);
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  const [requestedPage, setPage] = useState(0);
  const selectable = metrics.filter(item => item.status !== 'deprecated' || roleOf(item.id));
  const page = pageOf(requestedPage, selectable.length);
  const primaryDefinition = metrics.find(metric => metric.id === d.metrics.primary[0])?.definition;
  const assignment = sources.find(item => item.id === d.assignment_source_id);
  const mapped = new Set(['unit', 'timestamp', 'experiment_key', 'variant'].map(role => assignment?.mapping[role]));
  const dimensions = (datasets.find(item => item.id === assignment?.dataset_id)?.fields || []).filter(field => (field.type === 'string' || field.type === 'date') && !mapped.has(field.name) && (assignment?.mapping.dimensions !== 'explicit' || assignment.mapping['dim:' + field.name] === field.name));
  const notify = { ...newDocument().notify, ...d.notify }, setNotify = (patch: Partial<NotifySettings>) => set({ notify: { ...notify, ...patch } });
  const testWebhook = async () => {
    setBusy(true); setError('');
    try { await send('/experiments/notify-test', { webhook: notify.webhook, style: notify.style, language: notify.language }); onMessage(t('已发送测试消息')); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  if (!defaultsReady) return <section className="access-section">
    {error ? <p role="alert" className="source-error">{error}</p> : <p className="source-hint">{t('加载中…')}</p>}
    <div className="source-actions"><button onClick={onCancel}>{t('返回')}</button></div>
  </section>;
  return <section className="access-section exp-editor">
    <header className="reports-heading"><h2>{experiment ? t('编辑实验') : t('新建实验')}</h2></header>
    {running && <p className="source-hint">{t('实验已开始：假设、实验 key、变体、分流来源、开始时间、主指标和统计设置属于预注册内容，修改需要填写原因并记入日志；新增的次要 / 护栏指标标记为“事后添加”。')}</p>}
    <fieldset className="exp-cards" disabled={busy}>
      <div className="settings-card access-form exp-form"><h3>{t('基本信息')}</h3>
        <label>{t('名称')}<input value={form.name} maxLength={255} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
        <label>{t('负责人')}<input value={form.owner} maxLength={255} placeholder={t('留空时使用当前账号')} onChange={event => setForm({ ...form, owner: event.target.value })} /></label>
        <label>{t('说明')}<textarea rows={2} maxLength={5000} value={d.description} onChange={event => set({ description: event.target.value })} /></label>
        <label>{t('团队')}<input value={d.team ?? ''} maxLength={255} onChange={event => set({ team: event.target.value })} /></label>
        <label>{t('标签')}<input value={tags} placeholder={t('多个标签用英文逗号分隔')} onChange={event => { setTags(event.target.value); set({ tags: event.target.value.split(',').map(value => value.trim()).filter(Boolean) }); }} /></label>
        <label className="exp-check"><input type="checkbox" disabled={!!experiment && experiment.status !== 'draft'} checked={!!d.global_holdout} onChange={event => set({ global_holdout: event.target.checked, is_aa: false })} />{t('全局保留组对照')}</label>
        {d.global_holdout && <p className="source-hint">{t('接入全量人群的两组记录，对照组为全局保留用户，权重须与分流设置一致。计算时将逐个核对分桶。')}</p>}
        <label className="exp-check"><input type="checkbox" disabled={d.global_holdout} checked={d.is_aa} onChange={event => set({ is_aa: event.target.checked })} />{t('A/A 测试（各组无差异，用于校验分流与指标）')}</label>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('假设')}</h3>
        <label>{t('如果我们…（改动）')}<textarea rows={2} maxLength={2000} value={d.hypothesis.change} onChange={event => set({ hypothesis: { ...d.hypothesis, change: event.target.value } })} /></label>
        <div className="exp-inline">
          <label>{t('那么…（指标）')}<input maxLength={2000} value={d.hypothesis.metric} onChange={event => set({ hypothesis: { ...d.hypothesis, metric: event.target.value } })} /></label>
          <label>{t('会…（预期变化）')}<input maxLength={2000} value={d.hypothesis.expectation} onChange={event => set({ hypothesis: { ...d.hypothesis, expectation: event.target.value } })} /></label>
        </div>
        <label>{t('因为…（原因）')}<textarea rows={2} maxLength={2000} value={d.hypothesis.reason} onChange={event => set({ hypothesis: { ...d.hypothesis, reason: event.target.value } })} /></label>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('分流与变体')}</h3>
        <div className="exp-inline">
          <label>{t('分流来源')}<select value={d.assignment_source_id || ''} onChange={event => set({ assignment_source_id: event.target.value || null, audience: [], slices: [] })}><option value="">{t('请选择')}</option>{assignments.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          <label>{t('实验 key')}<input value={form.key} maxLength={255} onChange={event => setForm({ ...form, key: event.target.value })} /></label>
          <div className="exp-inline-action"><button type="button" disabled={!d.assignment_source_id} onClick={() => void discover()}><Icon name="search" size={16} />{t('发现实验')}</button></div>
        </div>
        {!assignments.length && <small className="access-muted">{t('请先在“数据来源”中新建分流来源')}</small>}
        <table className="exp-variants"><thead><tr><th>{t('变体 key')}</th><th>{t('名称')}</th><th>{t('流量（%）')}</th><th>{t('对照组')}</th><th>{t('说明')}</th><th>{t('附件链接')}</th><th /></tr></thead><tbody>
          {d.variants.map((variant, index) => <tr key={index}>
            <td><input aria-label={t('变体 key')} value={variant.key} maxLength={100} onChange={event => setVariant(index, { key: event.target.value })} /></td>
            <td><input aria-label={t('名称')} value={variant.name} maxLength={255} onChange={event => setVariant(index, { name: event.target.value })} /></td>
            <td><input aria-label={t('流量（%）')} type="number" min={0.1} max={100} step={0.1} value={+(variant.weight * 100).toFixed(4)} onChange={event => setVariant(index, { weight: Number(event.target.value) / 100 })} /></td>
            <td><input type="radio" name="control" aria-label={t('对照组')} checked={variant.is_control} onChange={() => setVariant(index, { is_control: true })} /></td>
            <td><input aria-label={t('说明')} maxLength={2000} value={variant.description} onChange={event => setVariant(index, { description: event.target.value })} /></td>
            <td><input aria-label={t('附件链接')} type="url" maxLength={2083} placeholder="https://" value={variant.attachment ?? ''} onChange={event => setVariant(index, { attachment: event.target.value })} /></td>
            <td><button type="button" disabled={d.variants.length <= 2} title={t('移除')} aria-label={t('移除')} onClick={() => set({ variants: d.variants.filter((_, position) => position !== index) })}><Icon name="remove" size={16} /></button></td>
          </tr>)}
        </tbody></table>
        <div className="source-actions">
          <button type="button" disabled={d.variants.length >= 10} onClick={() => set({ variants: [...d.variants, { key: `variant_${d.variants.length}`, name: '', weight: 0, is_control: false, description: '' }] })}><Icon name="add" size={16} />{t('添加变体')}</button>
          <button type="button" onClick={() => { const weight = +(1 / d.variants.length).toFixed(6); set({ variants: d.variants.map((variant, index) => ({ ...variant, weight: index === d.variants.length - 1 ? +(1 - weight * (d.variants.length - 1)).toFixed(6) : weight })) }); }}>{t('均分流量')}</button>
          <span className={Math.abs(weightSum - 1) > 1e-6 ? 'source-error' : 'access-muted'}>{t('合计')} {percent(weightSum, 1, false)}</span>
        </div>
        {!!dimensions.length && <FiltersEditor label="目标人群过滤" value={d.audience ?? []} fields={dimensions} onChange={audience => set({ audience })} />}
        <div className="access-field"><span>{t('切片维度')}</span>
          {dimensions.length ? <div className="exp-chips">{dimensions.map(field => { const on = (d.slices || []).includes(field.name); return <label key={field.name} className="exp-check"><input type="checkbox" checked={on} disabled={!on && (d.slices || []).length >= 5} onChange={() => set({ slices: on ? d.slices.filter(name => name !== field.name) : [...(d.slices || []), field.name] })} />{field.display_name || field.name}</label>; })}</div>
            : <small className="access-muted">{t(assignment ? '请在分流来源中勾选曝光前已确定的分流维度' : '先选择分流来源')}</small>}
          <small className="access-muted">{t('按首次有效曝光时的字段值分组，后续变化不影响分组。最多选择 5 个维度，仅供探索。')}</small>
        </div>
        <label>{t('同一单元出现在多个变体')}<select value={d.stats.multiple_exposure} onChange={event => set({ stats: { ...d.stats, multiple_exposure: event.target.value as 'exclude' | 'first' } })}><option value="exclude">{t('剔除这些单元（推荐）')}</option><option value="first">{t('按首次曝光的变体')}</option></select></label>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('时间')}</h3>
        <div className="exp-inline">
          {experiment?.status !== 'template' && <>
          <label>{t('开始时间')}<input type="datetime-local" step={1} value={d.start || ''} onChange={event => set({ start: event.target.value || null })} /></label>
          <label>{t('结束时间')}<input type="datetime-local" step={1} disabled={experiment?.status === 'stopped'} value={d.end || ''} onChange={event => set({ end: event.target.value || null })} /></label>
          </>}
          <label>{t('时区')}<TimezoneSelect value={d.timezone} onChange={timezone => set({ timezone })} /></label>
        </div>
        <small className="access-muted">{t(experiment?.status === 'stopped' ? '停止后不能修改结束时间，请先继续运行' : experiment?.status === 'template' ? '用模板新建实验时再设置起止时间' : '数据来源中的时间按该时区理解；结束时间留空表示持续运行，停止实验时自动记录')}</small>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('指标')}</h3>
        {selectable.length ? <><table className="exp-roles"><thead><tr><th>{t('指标')}</th><th>{t('类型')}</th><th>{t('用途')}</th></tr></thead><tbody>
          {selectable.slice(page * 10, page * 10 + 10).map(item => <tr key={item.id}><td title={item.description}>{item.name}{item.status === 'certified' && <span className="access-tag">{t('已认证')}</span>}{d.metrics.post_hoc?.includes(item.id) && <span className="access-tag">{t('事后添加')}</span>}</td><td>{t(typeLabels[item.definition.type])}</td>
            <td><select aria-label={t('用途')} value={roleOf(item.id)} onChange={event => setRole(item.id, event.target.value)}><option value="">{t('不使用')}</option><option value="primary">{t('主指标')}</option><option value="secondary">{t('次要指标')}</option><option value="guardrail">{t('护栏指标')}</option></select></td></tr>)}
        </tbody></table><Pagination page={page} total={selectable.length} onChange={setPage} disabled={busy} /></> : <small className="access-muted">{t('指标库为空，请先在“指标库”中新建指标')}</small>}
        <small className="access-muted">{t('主指标决定实验成败，建议只选一个；护栏指标不能显著变差')}</small>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('统计设置')}</h3>
        {!experiment && <p className="source-hint">{t('已载入组织默认值，修改仅适用于当前实验。')}</p>}
        <div className="exp-inline">
          <label>{t('检验方式')}<select value={d.stats.test} onChange={event => set({ stats: { ...d.stats, test: event.target.value as 'sequential' | 'fixed' } })}><option value="sequential">{t('序贯检验（可随时查看）')}</option><option value="fixed">{t('固定样本检验')}</option></select></label>
          <label>{t('显著性水平 α')}<input type="number" min={0.001} max={0.2} step={0.001} value={d.stats.alpha} onChange={event => set({ stats: { ...d.stats, alpha: Number(event.target.value) } })} /></label>
          <label>{t('统计功效（%）')}<input type="number" min={50} max={99} step="any" value={+(d.stats.power * 100).toFixed(6)} onChange={event => set({ stats: { ...d.stats, power: Number(event.target.value) / 100 } })} /></label>
        </div>
        <div className="exp-inline">
          <label>{t('计划样本量（单元）')}<input type="number" min={0} value={d.stats.planned_units ?? ''} placeholder={t('未设置')} onChange={event => set({ stats: { ...d.stats, planned_units: event.target.value ? Number(event.target.value) : null } })} /></label>
          <div className="exp-inline-action"><button type="button" onClick={() => setPower(true)}><Icon name="calculator" size={16} />{t('样本量计算')}</button></div>
        </div>
        <div className="exp-inline">
          <label>{t('统计视图')}<select value={d.stats.engine} onChange={event => set({ stats: { ...d.stats, engine: event.target.value as 'frequentist' | 'bayesian' } })}><option value="frequentist">{t('频率学派')}</option><option value="bayesian">{t('频率学派 + 贝叶斯（胜出概率）')}</option></select></label>
          <label>{t('计算位置')}<select value={d.stats.compute} onChange={event => set({ stats: { ...d.stats, compute: event.target.value as 'auto' | 'local' | 'warehouse' } })}><option value="auto">{t('自动（能下推到数据库时下推）')}</option><option value="warehouse">{t('仅在数据仓库计算')}</option><option value="local">{t('本地快照')}</option></select></label>
        </div>
        <label className="exp-check"><input type="checkbox" checked={d.stats.cuped} onChange={event => set({ stats: { ...d.stats, cuped: event.target.checked } })} />{t('启用 CUPED 方差缩减（对指标中开启了 CUPED 的均值 / 比例指标生效）')}</label>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('自动计算')}</h3>
        <div className="exp-inline">
          <label className="exp-check"><input type="checkbox" checked={d.schedule.enabled} onChange={event => set({ schedule: { ...d.schedule, enabled: event.target.checked } })} />{t('运行中每天自动计算')}</label>
          <label>{t('时间')}<TimePicker label={t('时间')} value={d.schedule.time} disabled={!d.schedule.enabled} onChange={time => set({ schedule: { ...d.schedule, time } })} /></label>
          <label>{t('时区')}<TimezoneSelect value={d.schedule.timezone} disabled={!d.schedule.enabled} onChange={timezone => set({ schedule: { ...d.schedule, timezone } })} /></label>
        </div>
        {d.schedule.enabled && <div className="access-field"><span>{t('等待前置定时任务')}</span>
          {tasks.length ? <div className="exp-chips">{tasks.map(task => { const on = (d.depends_on || []).includes(task.id); return <label key={task.id} className="exp-check"><input type="checkbox" checked={on} onChange={() => set({ depends_on: on ? (d.depends_on || []).filter(id => id !== task.id) : [...(d.depends_on || []), task.id] })} />{task.name}</label>; })}</div> : <small className="access-muted">{t('暂无定时任务')}</small>}
          <small className="access-muted">{t('到点后先等所选任务在上次计算之后成功跑完（例如写入曝光表的 ETL）；最多等待 12 小时，之后照常计算，数据未更新会在健康检查中提示')}</small>
        </div>}
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('通知')}</h3>
        <div className="exp-inline">
          <label>{t('Webhook 地址')}<input value={notify.webhook} maxLength={2000} placeholder="https://" onChange={event => setNotify({ webhook: event.target.value })} /></label>
          <label>{t('消息格式')}<select value={notify.style} onChange={event => setNotify({ style: event.target.value as NotifySettings['style'] })}>{notifyStyles.map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}</select></label>
          <label>{t('消息语言')}<select value={notify.language} onChange={event => setNotify({ language: event.target.value as 'zh' | 'en' })}><option value="zh">简体中文</option><option value="en">English</option></select></label>
          <div className="exp-inline-action"><button type="button" disabled={!notify.webhook.trim()} onClick={() => void testWebhook()}>{t('发送测试')}</button></div>
        </div>
        <label className="exp-check"><input type="checkbox" checked={!!notify.email} disabled={!emailReady && !notify.email} onChange={event => setNotify({ email: event.target.checked })} />{t('向服务器指定的收件人发送邮件')}</label>
        {!emailReady && <small className="access-muted">{t('邮件通道不可用，请联系管理员检查 SMTP 配置')}</small>}
        <div className="exp-chips">{notifyEvents.map(([value, label]) => <label key={value} className="exp-check"><input type="checkbox" checked={notify.events.includes(value)} onChange={() => setNotify({ events: notify.events.includes(value) ? notify.events.filter(item => item !== value) : [...notify.events, value] })} />{t(label)}</label>)}</div>
        <small className="access-muted">{t('所选事件发生时写入实验日志；填写了 Webhook 时同时推送到群机器人')}</small>
      </div>
      {running && <div className="settings-card access-form exp-form"><h3>{t('修改原因')}</h3>
        <label>{t('修改了预注册内容时必填')}<textarea rows={2} maxLength={2000} value={form.reason} onChange={event => setForm({ ...form, reason: event.target.value })} /></label>
      </div>}
      <div className="source-actions exp-editor-actions"><button type="button" onClick={onCancel}>{t('取消')}</button><button type="button" className="primary" disabled={!form.name.trim() || !form.key.trim()} onClick={() => void save()}>{busy ? t('处理中…') : t('保存')}</button></div>
    </fieldset>
    {error && <p role="alert" className="source-error">{error}</p>}
    {discovered && <DiscoverDialog data={discovered} onClose={() => setDiscovered(null)} onUse={useDiscovered} />}
    {power && <PowerCalculator defaults={{ primaryCount: d.metrics.primary.length, cuped: d.stats.cuped && (!primaryDefinition || (primaryDefinition.type !== 'retention' && !!primaryDefinition.cuped?.enabled)), baseline: d.assignment_source_id && d.metrics.primary.length ? { key: form.key, design: d } : undefined, variants: d.variants, alpha: d.stats.alpha, power: d.stats.power, sequential: d.stats.test === 'sequential' }} onClose={() => setPower(false)} onApply={plan => set({ stats: { ...d.stats, ...plan } })} />}
  </section>;
}
