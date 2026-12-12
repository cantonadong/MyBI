// 实验 module: experiment list / detail / editor, metric library and data sources, routed under /experiments.
import { useEffect, useRef, useState } from 'react';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { Pagination } from '../Pagination';
import { RunStatus } from '../RunStatus';
import { confirmAction } from '../confirmAction';
import { formatUpdatedAt } from '../dateTime';
import { BatchBar, PageCheckbox, RowCheckbox, deleteAction, runEach, useSelection } from '../BatchSelection';
import { type ExperimentItem, type StatsSettings, type Status, localDateTime, pageOf, percent, plain, recommendationText, request, send, statusLabels } from './common';
import { ExperimentDetail, type PublishExperiment } from './ExperimentDetail';
import { ExperimentEditor } from './ExperimentEditor';
import { MetricLibrary } from './MetricLibrary';
import { Insights } from './Insights';
import { SourcesPage, type Discovered } from './SourcesPage';
import { PowerCalculator } from './PowerCalculator';
import { PermissionsPage } from '../AccessPages';
import { AssignmentPage } from './AssignmentPage';
import './experiments.css';

type View = { kind: 'permissions' } | { kind: 'allocation' } | { kind: 'templates' } | { kind: 'list' } | { kind: 'metrics' } | { kind: 'sources' } | { kind: 'insights' } | { kind: 'new'; source?: string; discovered?: Discovered } | { kind: 'detail'; id: string; alerts?: boolean } | { kind: 'edit'; id: string };

function parse(path: string): View {
  if (path === '/experiments/permissions') return { kind: 'permissions' };
  if (path === '/experiments/allocation') return { kind: 'allocation' };
  if (path === '/experiments/templates') return { kind: 'templates' };
  if (path === '/experiments/metrics') return { kind: 'metrics' };
  if (path === '/experiments/sources') return { kind: 'sources' };
  if (path === '/experiments/insights') return { kind: 'insights' };
  if (path === '/experiments/new') return { kind: 'new' };
  const alerts = path.match(/^\/experiments\/([^/]+)\/alerts$/);
  if (alerts) return { kind: 'detail', id: decodeURIComponent(alerts[1]), alerts: true };
  const edit = path.match(/^\/experiments\/([^/]+)\/edit$/);
  if (edit) return { kind: 'edit', id: decodeURIComponent(edit[1]) };
  const detail = path.match(/^\/experiments\/([^/]+)$/);
  if (detail) return { kind: 'detail', id: decodeURIComponent(detail[1]) };
  return { kind: 'list' };
}
function pathOf(view: View): string {
  return view.kind === 'permissions' ? '/experiments/permissions' : view.kind === 'allocation' ? '/experiments/allocation' : view.kind === 'templates' ? '/experiments/templates' : view.kind === 'list' ? '/experiments' : view.kind === 'metrics' ? '/experiments/metrics' : view.kind === 'sources' ? '/experiments/sources' : view.kind === 'insights' ? '/experiments/insights' : view.kind === 'new' ? '/experiments/new'
    : `/experiments/${encodeURIComponent(view.id)}${view.kind === 'edit' ? '/edit' : view.alerts ? '/alerts' : ''}`;
}

export function ExperimentsPage({ onMessage, imported, onConnect, onPublish }: { onPublish: PublishExperiment; imported: string; onConnect: () => void; onMessage: (text: string) => void }) {
  useLanguage();
  const [view, setView] = useState<View>(() => parse(window.location.pathname.replace(/\/$/, '')));
  useEffect(() => {
    const restore = () => { if (window.location.pathname.startsWith('/experiments')) setView(parse(window.location.pathname.replace(/\/$/, ''))); };
    window.addEventListener('popstate', restore);
    return () => window.removeEventListener('popstate', restore);
  }, []);
  const go = (next: View, replace = false) => {
    const path = pathOf(next);
    if (window.location.pathname !== path) {
      const origin = view.kind === 'list' || view.kind === 'templates' || view.kind === 'insights'
        ? { path: pathOf(view), state: window.history.state } : window.history.state?.origin;
      const state = origin?.path === path ? origin.state : ['detail', 'edit', 'new'].includes(next.kind) ? { origin } : null;
      window.history[replace ? 'replaceState' : 'pushState'](state, '', path);
    }
    setView(next);
  };
  useEffect(() => { document.querySelector('.exp-page')?.scrollTo(0, 0); }, [view.kind]);
  return <div className="exp-module">
    {view.kind === 'permissions' ? <PermissionsPage experiments onMessage={onMessage} />
      : view.kind === 'allocation' ? <AssignmentPage onMessage={onMessage} />
      : view.kind === 'insights' ? <Insights onOpen={id => go({ kind: 'detail', id })} />
      : view.kind === 'metrics' ? <MetricLibrary onMessage={onMessage} />
      : view.kind === 'sources' ? <SourcesPage imported={imported} onConnect={onConnect} onUseExperiment={(source, discovered) => go({ kind: 'new', source, discovered })} onMessage={onMessage} />
      : view.kind === 'new' ? <ExperimentEditor experiment={null} sourceId={view.source} discoveredItem={view.discovered} onMessage={onMessage} onCancel={() => go({ kind: 'list' })} onSaved={item => go({ kind: 'detail', id: item.id }, true)} />
      : view.kind === 'edit' ? <EditLoader id={view.id} onMessage={onMessage} onDone={id => go({ kind: 'detail', id }, true)} />
      : view.kind === 'detail' ? <ExperimentDetail initialAlerts={view.alerts} onPublish={onPublish} key={pathOf(view)} id={view.id} onMessage={onMessage} onBack={template => go(window.history.state?.origin?.path ? parse(window.history.state.origin.path) : { kind: template ? 'templates' : 'list' })} onEdit={item => go({ kind: 'edit', id: item.id })} onCopied={item => go({ kind: 'edit', id: item.id })} />
      : <ExperimentList key={view.kind} templates={view.kind === 'templates'} onTemplates={() => go({ kind: 'templates' })} onMessage={onMessage} onOpen={(id, alerts) => go({ kind: 'detail', id, alerts })} onEdit={id => go({ kind: 'edit', id })} onNew={() => go({ kind: 'new' })} />}
  </div>;
}

function EditLoader({ id, onMessage, onDone }: { id: string; onMessage: (text: string) => void; onDone: (id: string) => void }) {
  const [item, setItem] = useState<ExperimentItem | null>(null), [error, setError] = useState('');
  useEffect(() => { request<ExperimentItem>(`/experiments/${id}`).then(setItem).catch(e => setError(e.message)); }, [id]);
  if (!item) return error ? <p role="alert" className="source-error">{error}</p> : <p className="source-hint">{t('加载中…')}</p>;
  return <ExperimentEditor experiment={item} onMessage={onMessage} onCancel={() => onDone(id)} onSaved={saved => onDone(saved.id)} />;
}

function ExperimentList({ templates, onTemplates, onMessage, onOpen, onEdit, onNew }: { templates: boolean; onTemplates: () => void; onMessage: (text: string) => void; onOpen: (id: string, alerts?: boolean) => void; onEdit: (id: string) => void; onNew: () => void }) {
  const [items, setItems] = useState<ExperimentItem[]>([]), [metrics, setMetrics] = useState<Record<string, string>>({}), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const filters = window.history.state?.myLabFilters;
  const [requestedPage, setPage] = useState<number>(filters?.page ?? 0), [status, setStatus] = useState<'' | Status>(filters?.status ?? ''), [search, setSearch] = useState<string>(filters?.search ?? ''), [power, setPower] = useState<StatsSettings | null>(null);
  const openPower = async () => {
    setBusy(true);
    try { setPower(await request<StatsSettings>('/experiments/stats-defaults')); }
    catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  };
  const [computeState, setComputeState] = useState<string>(filters?.computeState ?? '');
  const [owner, setOwner] = useState<string>(filters?.owner ?? ''), [tag, setTag] = useState<string>(filters?.tag ?? ''), [health, setHealth] = useState<string>(filters?.health ?? '');
  useEffect(() => {
    window.history.replaceState({ ...window.history.state, myLabFilters: { page: requestedPage, status, search, owner, tag, health, computeState } }, '');
  }, [requestedPage, status, search, owner, tag, health, computeState]);
  const [loading, setLoading] = useState(true);
  const counts = useRef<Map<string, number>>();
  const pending = useRef<AbortController>();
  const reload = () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    return request<ExperimentItem[]>('/experiments', { signal: controller.signal }).then(next => {
      if (controller.signal.aborted) return;
      const changed = next.filter(item => (item.alerts ?? 0) > (counts.current?.get(item.id) ?? item.alerts ?? 0));
      if (changed.length) onMessage(t('实验有新提醒，请查看日志：{0}', changed.map(item => item.name).join(', ')));
      counts.current = new Map(next.map(item => [item.id, item.alerts ?? 0]));
      setItems(next);
    }).catch(e => { if (!controller.signal.aborted) setError(e.message); })
      .finally(() => { if (!controller.signal.aborted) { pending.current = undefined; setLoading(false); } });
  };
  useEffect(() => { void reload(); request<Record<string, string>>('/experiment-metrics/names').then(setMetrics).catch(e => setError(e.message)); return () => pending.current?.abort(); }, []);
  const running = items.some(item => item.running);
  useEffect(() => {
    if (templates || busy) return;
    const refresh = () => { if (!document.hidden && !pending.current) void reload(); };
    const timer = window.setInterval(refresh, running ? 3000 : 60000);
    document.addEventListener('visibilitychange', refresh);
    return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', refresh); };
  }, [running, templates, busy]);
  const query = search.trim().toLowerCase();
  const scope = items.filter(item => (item.status === 'template') === templates);
  const filtered = scope.filter(item => (!status || item.status === status) && (!owner || item.owner === owner)
    && (!tag || item.tags.includes(tag)) && (!health || (health === 'abnormal'
      ? item.latest?.health === 'warn' || item.latest?.health === 'critical'
      : (item.latest?.health ?? 'none') === health))
    && (!computeState || (item.running ? 'running' : item.last_error ? 'failed' : item.latest ? 'success' : 'none') === computeState)
    && (!query || [item.name, item.key, item.owner, ...item.tags, ...Object.values(item.hypothesis ?? {})].some(value => value.toLowerCase().includes(query))));
  const page = pageOf(requestedPage, filtered.length), rows = filtered.slice(page * 10, page * 10 + 10);
  const deletable = filtered.filter(item => !item.running).map(item => item.id), selection = useSelection(deletable);
  const metricName = (id: string) => metrics[id] || '';
  const act = async (work: () => Promise<void>) => { setBusy(true); setError(''); try { await work(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const remove = async (item: ExperimentItem) => { if (await confirmAction(t('确定删除实验“{0}”？结果、评论和日志会一并删除，无法恢复。', item.name))) await act(async () => { await request(`/experiments/${item.id}`, { method: 'DELETE' }); setItems(previous => previous.filter(value => value.id !== item.id)); }); };
  const removeMany = (ids: string[]) => runEach(ids, async value => { await request(`/experiments/${value}`, { method: 'DELETE' }); setItems(previous => previous.filter(item => item.id !== value)); }).then(() => undefined);
  const runNow = (item: ExperimentItem) => act(async () => { const state = await send(`/experiments/${item.id}/run`, {}) as { cached?: boolean }; onMessage(t(state.cached ? '数据与设置未变化，已使用今日结果' : '已开始计算')); await reload(); });
  const copy = (item: ExperimentItem) => act(async () => { const saved = await send(`/experiments/${item.id}/copy`, {}) as ExperimentItem; onMessage(t(item.status === 'template' ? '已用模板新建实验' : '已复制')); onEdit(saved.id); });
  return <section className="access-section">
    <header className="reports-heading"><h2>{t(templates ? '模板库' : '实验')}</h2>
      {!templates && <><button className="primary" onClick={onNew}>{t('新建')}</button><button onClick={onTemplates}><Icon name="new" size={16} />{t('从模板新建')}</button><button disabled={busy} onClick={() => void openPower()}><Icon name="calculator" size={16} />{t('样本量计算')}</button></>}
      <BatchBar selection={selection} selectable={deletable} disabled={busy} onMessage={onMessage} actions={[deleteAction(removeMany, '确定删除所选的 {0} 个实验？结果、评论和日志会一并删除。')]} /></header>
    <div className="exp-toolbar">
      <input type="search" aria-label={t('搜索实验')} placeholder={t('搜索名称、key、负责人、标签或假设')} value={search} onChange={event => { setSearch(event.target.value); setPage(0); }} />
      {!templates && <select aria-label={t('状态')} value={status} onChange={event => { setStatus(event.target.value as '' | Status); setPage(0); }}><option value="">{t('全部状态')}</option>{(Object.keys(statusLabels) as Status[]).filter(value => value !== 'template').map(value => <option key={value} value={value}>{t(statusLabels[value])}</option>)}</select>}
      <select aria-label={t('负责人')} value={owner} onChange={event => { setOwner(event.target.value); setPage(0); }}><option value="">{t('全部负责人')}</option>{Array.from(new Set(scope.map(item => item.owner).filter(Boolean))).sort().map(name => <option key={name}>{name}</option>)}</select>
      <select aria-label={t('标签')} value={tag} onChange={event => { setTag(event.target.value); setPage(0); }}><option value="">{t('全部标签')}</option>{Array.from(new Set(scope.flatMap(item => item.tags))).sort().map(name => <option key={name}>{name}</option>)}</select>
      {!templates && <select aria-label={t('健康')} value={health} onChange={event => { setHealth(event.target.value); setPage(0); }}><option value="">{t('全部健康状态')}</option><option value="abnormal">{t('健康异常')}</option><option value="critical">{t('严重')}</option><option value="warn">{t('警告')}</option><option value="ok">{t('正常')}</option><option value="none">{t('暂无结果')}</option></select>}
      {!templates && <select aria-label={t('计算状态')} value={computeState} onChange={event => { setComputeState(event.target.value); setPage(0); }}>
        <option value="">{t('全部计算状态')}</option>
        <option value="running">{t('计算中')}</option>
        <option value="failed">{t('计算失败')}</option>
        <option value="success">{t('计算成功')}</option>
        <option value="none">{t('暂无结果')}</option>
      </select>}
      {!loading && <span className="access-muted" role="status">{t('符合条件的实验：{0}', filtered.length)}</span>}
      {(search || status || owner || tag || health || computeState) && <button onClick={() => { setSearch(''); setStatus(''); setOwner(''); setTag(''); setHealth(''); setComputeState(''); setPage(0); }}>{t('清除筛选')}</button>}
    </div>
    <div className="exp-scorecard" aria-busy={loading}><table className="reports-table exp-table exp-list-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={rows.filter(item => !item.running).map(item => item.id)} disabled={busy} />{t('名称')}</span></th><th>ID</th><th>{t('状态')}</th><th>{t('主指标')}</th><th>{t('负责人')}</th>{!templates && <><th>{t('相对提升')}</th><th>{t('建议')}</th><th>{t('健康')}</th><th>{t('单元数')}</th><th>{t('时间')}</th><th>{t('最近计算')}</th></>}<th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {filtered.length ? rows.map(item => {
        const primary = item.latest?.primary[0];
        return <tr key={item.id}>
          <td><span className="select-cell"><RowCheckbox selection={selection} id={item.id} label={item.name} disabled={busy || item.running} /><button className="report-name" disabled={busy} title={`${item.name} · ${item.key}`} onClick={() => onOpen(item.id)}>{item.name}</button>{!!item.alerts && <button type="button" disabled={busy} className="exp-badge" aria-label={t('查看 {0} 的全部提醒（{1}）', item.name, item.alerts)} title={t('查看 {0} 的全部提醒（{1}）', item.name, item.alerts)} onClick={() => onOpen(item.id, true)}>{item.alerts}</button>}</span></td>
          <td className="report-id">{item.local_id}</td>
          <td><span className={`exp-status exp-status-${item.status}`}>{t(statusLabels[item.status])}</span></td>
          <td title={item.primary_metrics.map(metricName).join(', ')}>{item.primary_metrics.map(metricName).join(', ') || '—'}</td>
          <td title={item.owner}>{item.owner || '—'}</td>
          {!templates && <><td className={`exp-lift exp-${item.latest?.health === 'critical' || primary?.flags?.includes('underpowered') ? 'neutral' : primary?.outcome || 'neutral'}`} title={primary?.ci ? `[${percent(primary.ci[0])}, ${percent(primary.ci[1])}] · ${primary.variant}` : ''}>{primary ? percent(primary.lift) : '—'}</td>
          <td>{item.latest ? recommendationText(item.latest.summary) : '—'}</td>
          <td className={`exp-severity exp-severity-${item.latest?.health || 'none'}`}>{item.latest ? <span role="img" aria-label={t(item.latest.health === 'ok' ? '正常' : item.latest.health === 'warn' ? '警告' : '严重')} title={t(item.latest.health === 'ok' ? '正常' : item.latest.health === 'warn' ? '警告' : '严重')}><Icon name={item.latest.health === 'ok' ? 'health-ok' : 'health-alert'} size={16} /></span> : '—'}</td>
          <td>{item.latest ? plain(item.latest.total_units, 0) : '—'}</td>
          <td>{item.start ? localDateTime(item.start).slice(0, 10) : '—'}{item.end ? ' – ' + localDateTime(item.end).slice(0, 10) : item.status === 'running' ? ' – ' + t('进行中') : ''}</td>
          <td><span className="exp-run"><RunStatus state={item} onMessage={onMessage} />{item.last_run_at ? formatUpdatedAt(item.last_run_at) : '—'}</span></td></>}
          <td><div className="report-actions">
            <button disabled={busy} onClick={() => onOpen(item.id)} title={t('查看')} aria-label={t('查看')}><Icon name="view" /></button>
            {!templates && <button disabled={busy || item.running || !item.start || ['aborted', 'archived'].includes(item.status)} onClick={() => void runNow(item)} title={t('立即计算')} aria-label={t('立即计算')}><Icon name="run" /></button>}
            <button disabled={busy || item.running || ['decided', 'archived', 'aborted'].includes(item.status)} onClick={() => onEdit(item.id)} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button>
            <button disabled={busy} onClick={() => void copy(item)} title={t(item.status === 'template' ? '用此模板新建' : '复制')} aria-label={t(item.status === 'template' ? '用此模板新建' : '复制')}><Icon name={item.status === 'template' ? 'new' : 'copy'} /></button>
            <button className="report-delete" disabled={busy || item.running} onClick={() => void remove(item)} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button>
          </div></td>
        </tr>;
      }) : <tr><td colSpan={templates ? 6 : 12} className="reports-empty">{t(loading ? '加载中…' : templates && !query && !owner && !tag ? '暂无模板：在实验详情页点“存为模板”' : scope.length ? '没有符合条件的实验' : '暂无实验：先在“数据来源”中接入曝光表和事件表，在“指标库”中定义指标，再新建实验')}</td></tr>}
    </tbody></table></div>
    <Pagination page={page} total={filtered.length} onChange={setPage} disabled={busy} />
    {error && <p role="alert" className="source-error">{error}</p>}
    {power && <PowerCalculator defaults={{ cuped: power.cuped, alpha: power.alpha, power: power.power, sequential: power.test === 'sequential' }} onClose={() => setPower(null)} />}
  </section>;
}
