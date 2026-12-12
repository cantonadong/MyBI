// 指标库: metric definitions reused by every experiment; certified metrics keep their earlier definitions.
import { useEffect, useState } from 'react';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { Pagination } from '../Pagination';
import { confirmAction } from '../confirmAction';
import { BatchBar, PageCheckbox, RowCheckbox, deleteAction, runEach, useSelection } from '../BatchSelection';
import { Modal } from './Modal';
import { localDateTime, type DatasetOption, type Filter, type MetricDefinitionSpec, type MetricItem, type Part, type SourceItem, emptyDefinition, pageOf, request, send, typeLabels } from './common';

type Form = { revision?: number; id?: string; version?: number; name: string; description: string; owner: string; definition: MetricDefinitionSpec };
const statusText: Record<string, string> = { draft: '草稿', certified: '已认证', deprecated: '已废弃' };
const aggregations: [Part['aggregation'], string][] = [['sum', '求和'], ['count', '计数'], ['count_distinct', '去重计数'], ['max', '最大值'], ['min', '最小值']];

export function FiltersEditor({ value, onChange, fields, label = '事件筛选' }: { label?: string; value: Filter[]; onChange: (value: Filter[]) => void; fields: { name: string; display_name: string; type: string }[] }) {
  const choices = fields.filter(field => field.type === 'string' || field.type === 'date');
  return <div className="access-field"><span>{t(label)}</span>
    {value.map((item, index) => <div className="exp-filter-row" key={index}>
      <select aria-label={t('筛选字段')} value={item.column} onChange={event => onChange(value.map((current, position) => position === index ? { ...current, column: event.target.value } : current))}>{choices.map(field => <option key={field.name} value={field.name}>{field.display_name || field.name}</option>)}</select>
      <select aria-label={t('筛选方式')} value={item.op} onChange={event => onChange(value.map((current, position) => position === index ? { ...current, op: event.target.value as Filter['op'] } : current))}><option value="in">{t('只保留')}</option><option value="not_in">{t('排除')}</option></select>
      <input aria-label={t('维值')} placeholder={t('多个值用英文逗号分隔')} value={item.values.join(',')} onChange={event => onChange(value.map((current, position) => position === index ? { ...current, values: event.target.value.split(/[,，]/).map(text => text.trim()) } : current))} />
      <button type="button" title={t('移除条件')} aria-label={t('移除条件')} onClick={() => onChange(value.filter((_, position) => position !== index))}><Icon name="remove" size={16} /></button>
    </div>)}
    <div><button type="button" disabled={!choices.length} onClick={() => onChange([...value, { column: choices[0].name, op: 'in', values: [] }])}><Icon name="add" size={16} />{t('添加条件')}</button></div>
    <small>{t('只能使用文本或日期字段')}</small>
  </div>;
}

export function MetricLibrary({ onMessage }: { onMessage: (text: string) => void }) {
  useLanguage();
  const [items, setItems] = useState<MetricItem[]>([]), [sources, setSources] = useState<SourceItem[]>([]), [datasets, setDatasets] = useState<DatasetOption[]>([]);
  const [error, setError] = useState(''), [form, setForm] = useState<Form | null>(null), [busy, setBusy] = useState(false), [requestedPage, setPage] = useState(0), [search, setSearch] = useState('');
  useEffect(() => {
    request<MetricItem[]>('/experiment-metrics?compact=true').then(setItems).catch(e => setError(e.message));
    request<SourceItem[]>('/experiment-sources').then(setSources).catch(e => setError(e.message));
    request<DatasetOption[]>('/experiment-sources/datasets').then(setDatasets).catch(e => setError(e.message));
  }, []);
  const [history, setHistory] = useState<MetricItem | null>(null);
  const [historyPage, setHistoryPage] = useState(0);
  const [status, setStatusFilter] = useState('');
  const filtered = items.filter(item => (!status || item.status === status) && (!search.trim() || [item.name, item.owner, ...(item.definition.tags ?? [])].some(text => text.toLowerCase().includes(search.trim().toLowerCase()))));
  const page = pageOf(requestedPage, filtered.length), rows = filtered.slice(page * 10, page * 10 + 10), ids = filtered.map(item => item.id), selection = useSelection(ids);
  const facts = sources.filter(item => item.kind === 'fact');
  const fieldsOf = (sourceId?: string | null) => datasets.find(item => item.id === sources.find(source => source.id === sourceId)?.dataset_id)?.fields || [];
  const sourceName = (sourceId?: string | null) => sources.find(item => item.id === sourceId)?.name || '—';
  const run = async (work: () => Promise<void>) => { setBusy(true); setError(''); try { await work(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const upsert = (saved: MetricItem) => setItems(previous => previous.some(item => item.id === saved.id) ? previous.map(item => item.id === saved.id ? saved : item) : [...previous, saved]);
  const showHistory = (item: MetricItem, page: number) => run(async () => {
    const data = await request<{ version: number; items: MetricItem['history']; total: number }>(`/experiment-metrics/${item.id}/history?page=${page}`);
    if (data.version !== item.version) {
      setHistory(null);
      throw new Error(t('指标已被修改，请刷新后重试'));
    }
    setHistory({ ...item, history: data.items, history_count: data.total });
    setHistoryPage(page);
  });
  const save = () => run(async () => {
    upsert(await send(form!.id ? `/experiment-metrics/${form!.id}` : '/experiment-metrics', { name: form!.name, description: form!.description, owner: form!.owner, definition: form!.definition, version: form!.version }, form!.id ? 'PUT' : 'POST') as MetricItem);
    setForm(null); onMessage(t('已保存'));
  });
  const setStatus = (item: MetricItem, status: MetricItem['status']) => run(async () => { upsert(await send(`/experiment-metrics/${item.id}/status`, { status, version: item.version }, 'PUT') as MetricItem); onMessage(t('已保存')); });
  const remove = async (item: MetricItem) => { if (await confirmAction(t('确定删除指标“{0}”？', item.name))) await run(async () => { await request(`/experiment-metrics/${item.id}`, { method: 'DELETE' }); setItems(previous => previous.filter(value => value.id !== item.id)); }); };
  const removeMany = (values: string[]) => runEach(values, async value => { await request(`/experiment-metrics/${value}`, { method: 'DELETE' }); setItems(previous => previous.filter(item => item.id !== value)); }).then(() => undefined);
  const edit = (item: MetricItem) => { setForm({ id: item.id, version: item.version, name: item.name, description: item.description, owner: item.owner, definition: { ...emptyDefinition(), ...item.definition } }); setError(''); };
  if (form) {
    const d = form.definition, set = (patch: Partial<MetricDefinitionSpec>) => setForm({ ...form, definition: { ...d, ...patch } });
    const fields = fieldsOf(d.fact_source_id), numeric = fields.filter(field => field.type === 'number' || field.type === 'integer');
    const counting = d.type === 'proportion';
    const eventLevel = d.type === 'quantile' && d.quantile?.level === 'event';
    const partEditor = (part: Part, onPart: (part: Part) => void, partFields: typeof fields) => <div className="exp-inline">
      {!eventLevel && <label>{t('聚合方式')}<select value={part.aggregation} onChange={event => onPart({ ...part, aggregation: event.target.value as Part['aggregation'], expression: null })}>{aggregations.filter(([value]) => counting ? value === 'count' || value === 'count_distinct' : value !== 'count_distinct' || part.aggregation === value).map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}</select></label>}
      <label>{t('字段')}<select disabled={!!part.expression} value={part.column || ''} onChange={event => onPart({ ...part, column: event.target.value || null })}><option value="">{part.aggregation === 'count' ? t('（计数事件行）') : t('请选择')}</option>
        {(['sum', 'max', 'min'].includes(part.aggregation) ? partFields.filter(field => field.type === 'number' || field.type === 'integer') : partFields).map(field => <option key={field.name} value={field.name}>{field.display_name || field.name}</option>)}</select></label>
      {['sum', 'max', 'min'].includes(part.aggregation) && <label>{t('计算字段')}<input maxLength={1000} value={part.expression || ''} placeholder={t('[字段] 四则运算')} onChange={event => onPart({ ...part, column: null, expression: event.target.value })} /></label>}
    </div>;
    return <section className="access-section">
      <header className="reports-heading"><h2>{form.id ? t('编辑指标') : t('新建指标')}</h2></header>
      {form.revision != null && <p className="source-hint exp-warning">{t('已载入版本 {0}，保存后才会生成新版本。', form.revision)}</p>}
      <div className="settings-card access-form exp-form"><fieldset disabled={busy}>
        <label>{t('名称')}<input value={form.name} maxLength={255} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
        <label>{t('标签')}<input value={d.tags?.join(',') ?? ''} placeholder={t('多个标签用英文逗号分隔')} onChange={event => set({ tags: event.target.value.split(/[,，]/) })} /></label>
        <label>{t('说明')}<textarea rows={2} maxLength={2000} value={form.description} onChange={event => setForm({ ...form, description: event.target.value })} /></label>
        <label>{t('负责人')}<input value={form.owner} maxLength={255} placeholder={t('留空时使用当前账号')} onChange={event => setForm({ ...form, owner: event.target.value })} /></label>
        <div className="access-field"><span>{t('指标类型')}</span><div className="link-type-switch">{(['mean', 'proportion', 'retention', 'ratio', 'quantile'] as const).map(type => <button key={type} type="button" aria-pressed={d.type === type} onClick={() => type !== d.type && set({ type, value: type === 'proportion' ? { aggregation: 'count', column: null } : d.value, quantile: { ...d.quantile, level: 'unit' }, denominator: type === 'ratio' ? d.denominator || { fact_source_id: d.fact_source_id, column: null, aggregation: 'count', filters: [] } : null })}>{t(typeLabels[type])}</button>)}</div>
          <small>{t({ mean: '每个单元在窗口内的求和 / 计数等，再求各组平均，如人均收入', proportion: '窗口内发生次数达到下限的单元占比，如付费率', retention: '曝光后第 N 天有事件的单元占比，只统计已满观察天数的单元', ratio: '分子总量 / 分母总量，用 Delta 方法计算方差，如 ARPPU、每局时长', quantile: eventLevel ? '每条非空事件取值参与分位数计算。同一单元的事件一起重采样，计算量随事件数增加。' : '每个单元的取值在各组的分位数，如人均付费的中位数、P90 加载时长；对极端值不敏感' }[d.type])}</small></div>
        <label>{t('事实来源')}<select value={d.fact_source_id} onChange={event => set({ fact_source_id: event.target.value, filters: [] })}><option value="">{t('请选择')}</option>{facts.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
          {!facts.length && <small>{t('请先在“数据来源”中新建事实来源')}</small>}</label>
        {d.type === 'quantile' && <div className="access-field">
          <span>{t('分位数统计层级')}</span>
          <div className="link-type-switch" role="group" aria-label={t('分位数统计层级')}>
            <button type="button" aria-pressed={!eventLevel} onClick={() => set({ quantile: { ...d.quantile, level: 'unit' } })}>{t('按单元')}</button>
            <button type="button" aria-pressed={eventLevel} onClick={() => set({ quantile: { ...d.quantile, level: 'event' },
              value: { ...d.value, aggregation: 'sum', column: numeric.some(field => field.name === d.value.column) ? d.value.column : null } })}>{t('按事件')}</button>
          </div>
        </div>}
        {d.type === 'quantile' && <label>{t('分位数（%）')}<input type="number" min={1} max={99} step={1} value={Math.round((d.quantile?.q ?? 0.5) * 100)} onChange={event => set({ quantile: { ...d.quantile, q: Math.min(0.99, Math.max(0.01, Number(event.target.value) / 100)) } })} /></label>}
        {(d.type === 'mean' || d.type === 'ratio' || d.type === 'quantile') && <div className="access-field"><span>{t(d.type === 'ratio' ? '分子' : eventLevel ? '事件取值' : '单元取值')}</span>{partEditor(d.value, value => set({ value }), fields)}</div>}
        {d.type === 'ratio' && d.denominator && <div className="access-field"><span>{t('分母')}</span>
          <label>{t('事实来源')}<select value={d.denominator.fact_source_id || d.fact_source_id} onChange={event => set({ denominator: { ...d.denominator!, fact_source_id: event.target.value, column: null, expression: null, filters: [] } })}>{facts.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
          {partEditor(d.denominator, denominator => set({ denominator }), fieldsOf(d.denominator.fact_source_id || d.fact_source_id))}
          <FiltersEditor label="分母筛选" value={d.denominator.filters ?? []} fields={fieldsOf(d.denominator.fact_source_id || d.fact_source_id)} onChange={filters => set({ denominator: { ...d.denominator!, filters } })} /></div>}
        {counting && partEditor({ ...d.value, aggregation: d.value.aggregation === 'count_distinct' ? 'count_distinct' : 'count', expression: null }, value => set({ value }), fields)}
        {d.type === 'proportion' && <label>{t('最少发生次数')}<input type="number" min={1} value={d.proportion.min_count} onChange={event => set({ proportion: { min_count: Math.max(1, Number(event.target.value) || 1) } })} /></label>}
        {d.type === 'retention' && <div className="exp-inline">
          <label>{t('第几天（起）')}<input type="number" min={0} max={365} value={d.retention.day_from} onChange={event => set({ retention: { ...d.retention, day_from: Number(event.target.value) || 0 } })} /></label>
          <label>{t('第几天（止）')}<input type="number" min={0} max={365} value={d.retention.day_to} onChange={event => set({ retention: { ...d.retention, day_to: Number(event.target.value) || 0 } })} /></label>
        </div>}
        {d.type !== 'retention' && <div className="exp-inline">
          <label>{t('曝光后延迟（小时）')}<input type="number" min={0} value={d.window.delay_hours} onChange={event => set({ window: { ...d.window, delay_hours: Math.max(0, Number(event.target.value) || 0) } })} /></label>
          <label>{t('观察窗口（小时）')}<input type="number" min={1} placeholder={t('不限制（到分析截止）')} value={d.window.length_hours ?? ''} onChange={event => set({ window: { ...d.window, length_hours: event.target.value ? Math.max(1, Number(event.target.value)) : null } })} /></label>
        </div>}
        {d.fact_source_id && <FiltersEditor value={d.filters} fields={fields} onChange={filters => set({ filters })} />}
        <label>{t('方向')}<select value={d.direction} onChange={event => set({ direction: event.target.value as MetricDefinitionSpec['direction'] })}><option value="increase">{t('越高越好')}</option><option value="decrease">{t('越低越好')}</option></select></label>
        {(d.type === 'mean' || d.type === 'ratio') && <div className="exp-inline">
          <label>{t('截尾')}<select value={d.winsorize.mode} onChange={event => set({ winsorize: { ...d.winsorize, mode: event.target.value as MetricDefinitionSpec['winsorize']['mode'], upper: event.target.value === 'percentile' ? 0.999 : null } })}><option value="none">{t('不截尾')}</option><option value="percentile">{t('按百分位')}</option><option value="fixed">{t('固定上限')}</option></select></label>
          {d.winsorize.mode === 'percentile' && <label>{t('百分位（%）')}<input type="number" min={50} max={99.99} step={0.1} value={d.winsorize.upper != null ? +(d.winsorize.upper * 100).toFixed(4) : ''} onChange={event => set({ winsorize: { ...d.winsorize, upper: Number(event.target.value) / 100 } })} /></label>}
          {d.winsorize.mode === 'fixed' && <label>{t('上限')}<input type="number" value={d.winsorize.upper ?? ''} onChange={event => set({ winsorize: { ...d.winsorize, upper: event.target.value === '' ? null : Number(event.target.value) } })} /></label>}
          {d.winsorize.mode !== 'none' && <label className="exp-check"><input type="checkbox" checked={d.winsorize.ignore_zeros} onChange={event => set({ winsorize: { ...d.winsorize, ignore_zeros: event.target.checked } })} />{t('百分位忽略 0 值')}</label>}
        </div>}
        {(d.type === 'mean' || d.type === 'proportion' || d.type === 'ratio') && <div className="exp-inline">
          <label className="exp-check"><input type="checkbox" checked={d.cuped.enabled} onChange={event => set({ cuped: { ...d.cuped, enabled: event.target.checked } })} />{t('CUPED 方差缩减')}</label>
          {d.cuped.enabled && d.type !== 'ratio' && <label>{t('CUPED 协变量')}<select value={d.cuped.metric_id || ''} onChange={event => set({ cuped: { ...d.cuped, metric_id: event.target.value || undefined } })}>
            <option value="">{t('曝光前的同一指标')}</option>
            {items.filter(item => item.id !== form.id && item.definition.type === 'mean' && item.status !== 'deprecated').map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select></label>}
          {d.cuped.enabled && <label>{t('曝光前天数')}<input type="number" min={1} max={90} value={d.cuped.pre_days} onChange={event => set({ cuped: { ...d.cuped, pre_days: Number(event.target.value) || 14 } })} /></label>}
        </div>}
        <div className="exp-inline">
          <label>{t('护栏非劣效边界（%）')}<input type="number" min={0.01} max={100} step={0.1} value={+(d.guardrail_margin * 100).toFixed(4)} onChange={event => set({ guardrail_margin: Math.max(0.0001, Number(event.target.value) / 100) })} /></label>
          <label>{t('显示格式')}<select value={d.format.kind} onChange={event => set({ format: { kind: event.target.value as MetricDefinitionSpec['format']['kind'], decimals: event.target.value === 'integer' ? 0 : Math.max(1, d.format.decimals) } })}><option value="integer">{t('整数')}</option><option value="decimal">{t('小数')}</option><option value="percent">{t('百分比')}</option></select></label>
          {d.format.kind !== 'integer' && <label>{t('小数位')}<input type="number" min={1} max={8} value={d.format.decimals} onChange={event => set({ format: { ...d.format, decimals: Math.min(8, Math.max(1, Number(event.target.value) || 1)) } })} /></label>}
        </div>
        <div className="source-actions"><button type="button" onClick={() => { setForm(null); setError(''); }}>{t('取消')}</button><button type="button" className="primary" disabled={!form.name.trim() || !d.fact_source_id} onClick={() => void save()}>{busy ? t('处理中…') : t('保存')}</button></div>
      </fieldset></div>
      {error && <p role="alert" className="source-error">{error}</p>}
    </section>;
  }
  return <section className="access-section">
    <header className="reports-heading"><h2>{t('指标库')}</h2><button className="primary" onClick={() => { setForm({ name: '', description: '', owner: '', definition: { ...emptyDefinition(), winsorize: { mode: 'percentile', upper: 0.999, ignore_zeros: true }, fact_source_id: facts[0]?.id || '' } }); setError(''); }}>{t('新建')}</button><BatchBar selection={selection} selectable={ids} disabled={busy} onMessage={onMessage} actions={[deleteAction(removeMany, '确定删除所选的 {0} 个指标？')]} /></header>
    <div className="exp-toolbar"><input type="search" aria-label={t('搜索指标')} placeholder={t('搜索指标')} value={search} onChange={event => { setSearch(event.target.value); setPage(0); }} />
      <select aria-label={t('状态')} value={status} onChange={event => { setStatusFilter(event.target.value); setPage(0); }}><option value="">{t('全部状态')}</option>{Object.entries(statusText).map(([value, text]) => <option key={value} value={value}>{t(text)}</option>)}</select>
      {(status || search) && <button onClick={() => { setStatusFilter(''); setSearch(''); setPage(0); }}>{t('清除筛选')}</button>}
    </div>
    <table className="reports-table exp-table exp-metrics-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={rows.map(item => item.id)} disabled={busy} />{t('名称')}</span></th><th>ID</th><th>{t('类型')}</th><th>{t('事实来源')}</th><th>{t('状态')}</th><th>{t('负责人')}</th><th>{t('引用实验')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {filtered.length ? rows.map(item => <tr key={item.id}>
        <td><span className="select-cell"><RowCheckbox selection={selection} id={item.id} label={item.name} disabled={busy} /><button className="report-name" disabled={busy} title={item.description || item.name} onClick={() => edit(item)}>{item.name}</button></span></td>
        <td className="report-id">{item.local_id}</td>
        <td>{t(typeLabels[item.definition.type])}{item.definition.type === 'quantile' && <div className="access-muted">{t(item.definition.quantile?.level === 'event' ? '按事件' : '按单元')} · P{Math.round((item.definition.quantile?.q ?? 0.5) * 100)}</div>}</td>
        <td>{sourceName(item.definition.fact_source_id)}</td>
        <td><span className={`exp-status exp-metric-${item.status}`}>{t(statusText[item.status])}</span></td>
        <td>{item.owner || '—'}</td>
        <td title={item.references.join(', ')}>{item.references.length || '—'}</td>
        <td><div className="report-actions">
          <button disabled={busy || !(item.history_count ?? item.history?.length)} onClick={() => void showHistory(item, 0)} title={t('指标版本历史')} aria-label={t('指标版本历史')}><Icon name="history" /></button>
          <button disabled={busy || item.status === 'certified'} onClick={() => void setStatus(item, 'certified')} title={t('认证')} aria-label={t('认证')}><Icon name="certify" /></button>
          <button disabled={busy || item.status === 'deprecated'} onClick={() => void setStatus(item, 'deprecated')} title={t('废弃')} aria-label={t('废弃')}><Icon name="archive" /></button>
          <button disabled={busy} onClick={() => edit(item)} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button>
          <button className="report-delete" disabled={busy} onClick={() => void remove(item)} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button>
        </div></td>
      </tr>) : <tr><td colSpan={8} className="reports-empty">{t('暂无指标')}</td></tr>}
    </tbody></table>
    {history && <Modal label={t('指标版本历史')} onClose={() => { if (!busy) setHistory(null); }} className="exp-sql">
      <h2>{t('指标版本历史')} · {history.name}</h2>
      <div className="exp-scorecard"><table className="reports-table exp-table">
        <thead><tr><th>{t('版本')}</th><th>{t('名称')}</th><th>{t('类型')}</th><th>{t('事实来源')}</th><th>{t('操作人')}</th><th>{t('时间')}</th><th>{t('操作')}</th></tr></thead>
        <tbody>{history.history.map(entry => <tr key={entry.version}>
          <td>{entry.version}</td><td>{entry.name ?? history.name}</td><td>{t(typeLabels[entry.definition.type])}</td>
          <td>{sourceName(entry.definition.fact_source_id)}</td><td>{entry.actor}</td><td>{localDateTime(entry.changed_at)}</td>
          <td><button type="button" disabled={busy} onClick={() => {
            setForm({ id: history.id, version: history.version, revision: entry.version, name: entry.name ?? history.name,
              description: entry.description ?? history.description, owner: entry.owner ?? history.owner,
              definition: { ...emptyDefinition(), ...entry.definition } });
            setError(''); setHistory(null);
          }}>{t('载入编辑器')}</button></td>
        </tr>)}</tbody>
      </table></div>
      {error && <p role="alert" className="source-error">{error}</p>}
      <Pagination page={historyPage} total={history.history_count ?? 0} disabled={busy} onChange={value => void showHistory(history, value)} />
      <div className="source-actions"><button type="button" disabled={busy} onClick={() => setHistory(null)}>{t('关闭')}</button></div>
    </Modal>}
    <Pagination page={page} total={filtered.length} onChange={setPage} disabled={busy} />
    {error && <p role="alert" className="source-error">{error}</p>}
  </section>;
}
