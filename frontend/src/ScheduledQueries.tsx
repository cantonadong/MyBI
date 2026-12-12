import { useEffect, useRef, useState } from 'react';
import { api, json, type Dataset, type ReportTab } from './dashboard';
import { getLocale, t, useLanguage } from './i18n';
import { SearchSelect } from './SearchSelect';
import { TimezoneSelect } from './TimezoneSelect';
import { TimePicker } from './TimePicker';
import { Pagination } from './Pagination';
import { Icon } from './Icon';
import { confirmAction } from './confirmAction';
import { BatchBar, PageCheckbox, RowCheckbox, runEach, useSelection, type BatchAction } from './BatchSelection';
import { askNotificationPermission } from './RunNotifier';
import { defaultScheduleTime, formatUpdatedAt, localTimeZone } from './dateTime';
import { queryDuration } from './DynamicSource';
import { RunStatus } from './RunStatus';
import { ReportFlow, flowDatasetsOf, type FlowDataset, type ReportFlowSchedule, Duration } from './ReportFlow';
import './connections-settings.css';

type Schedule = { enabled: boolean; time: string; timezone: string };
type RunState = { last_run_at?: string | null; started_at?: string | null; duration_seconds?: number | null; last_error?: string | null; running?: boolean };
type Links = { depends_on: string[]; downstream?: string[] };
type Task = RunState & Links & { id?: string; local_id?: number; name: string; connection_id: string; mode: 'sql'; sql: string; schedule: Schedule };
// A report's daily refresh ("每日定时查询"), listed alongside standalone tasks with the report as its owner.
type ReportSchedule = RunState & Links & { id: string; local_id: number; name: string; schedule: Schedule };
type Row = { kind: 'task'; task: Task } | { kind: 'report'; report: ReportSchedule };
// Upstream/downstream graph node: a scheduled task or a report refresh schedule.
type LinkNode = Links & { id: string; local_id?: number; name: string; kind: 'task' | 'report' | 'experiment' };
const initial = (): Task => ({ name: '', connection_id: '', mode: 'sql', sql: '', schedule: { enabled: true, time: defaultScheduleTime(), timezone: localTimeZone() }, depends_on: [], downstream: [] });
const body = (task: Task, links = false) => ({ name: task.name, connection_id: task.connection_id, mode: 'sql', sql: task.sql, schedule: task.schedule, depends_on: task.depends_on ?? [], ...(links ? { downstream: task.downstream ?? [] } : {}) });
const nodeLabel = (node: LinkNode) => `${node.local_id ?? '—'} ${node.name}`;

// Enable/disable switch shown in the actions column.
function EnableSwitch({ checked, disabled, label, onChange }: { checked: boolean; disabled: boolean; label: string; onChange: () => void }) {
  return <label className="toggle-switch" title={t(checked ? '已启用' : '已停用')}><input type="checkbox" role="switch" aria-label={label} checked={checked} disabled={disabled} onChange={onChange} /><span aria-hidden="true" /></label>;
}

// Upstream or downstream list: add tasks or reports by ID or name, remove them, and open an item's own upstream.
type KindFilter = 'all' | LinkNode['kind'];

function LinkList({ title, hint, value, onChange, nodes, exclude, kindFilter }: { title: string; hint: string; value: string[]; onChange: (value: string[]) => void; nodes: LinkNode[]; exclude: string[]; kindFilter: KindFilter }) {
  const [inspect, setInspect] = useState('');
  const byId = new Map(nodes.map(node => [node.id, node]));
  const kind = (node: LinkNode) => t(node.kind === 'task' ? '定时任务' : node.kind === 'experiment' ? '实验' : '报表');
  const options = nodes.filter(node => !value.includes(node.id) && !exclude.includes(node.id) && (kindFilter === 'all' || node.kind === kindFilter))
    .map(node => ({ value: node.id, label: `${nodeLabel(node)} · ${kind(node)}`, search: String(node.local_id ?? '') }));
  return <div className="scheduled-depends link-list">
    <span>{title}<small>{hint}</small></span>
    {value.length > 0 && <ul>{value.map(id => {
      const node = byId.get(id);
      if (!node) return null;
      const upstream = node.depends_on.map(value => byId.get(value)).filter(Boolean) as LinkNode[];
      return <li key={id}>
        <div className="link-item">
          <span className="link-kind">{node.kind === 'experiment' && <Icon name="experiment" size={14} />}{kind(node)}</span>
          <span className="link-name" title={nodeLabel(node)}>{nodeLabel(node)}</span>
          {upstream.length > 0 && <button type="button" className="access-tag link-upstream" aria-expanded={inspect === id} onClick={() => setInspect(inspect === id ? '' : id)}>{t('上游')}</button>}
          <button type="button" className="link-remove" aria-label={t('移除 {0}', node.name)} title={t('移除 {0}', node.name)} onClick={() => onChange(value.filter(item => item !== id))}><Icon name="close" /></button>
        </div>
        {inspect === id && <div className="link-inspect">{t('“{0}”的上游配置', node.name)}<ul>{upstream.map(item => <li key={item.id}><span className="link-kind">{kind(item)}</span>{nodeLabel(item)}</li>)}</ul></div>}
      </li>;
    })}</ul>}
    <SearchSelect label={t('添加{0}', title)} value="" options={options} placeholder={t('输入 ID 或名称搜索报表、定时任务')} onChange={id => { if (id) onChange([...value, id]); }} />
  </div>;
}

function LinksEditor({ links, onChange, nodes, self }: { links: Links; onChange: (links: Links) => void; nodes: LinkNode[]; self?: string }) {
  const skip = self ? [self] : [];
  // Type switch above both lists: narrows their drop-down choices and search results (全部 by default).
  const [kindFilter, setKindFilter] = useState<KindFilter>('all');
  return <>
    <div className="link-type-switch" role="group" aria-label={t('类型')}>{(['all', 'report', 'task', 'experiment'] as const).map(kind => <button key={kind} type="button" aria-pressed={kindFilter === kind} onClick={() => setKindFilter(kind)}>{t(kind === 'all' ? '全部' : kind === 'report' ? '报表' : kind === 'experiment' ? '实验' : '定时任务')}</button>)}</div>
    <LinkList title={t('上游')} hint={t('到执行时间后，等上游全部成功完成再自动运行')} value={links.depends_on ?? []} exclude={[...skip, ...links.downstream ?? []]} nodes={nodes} kindFilter={kindFilter} onChange={depends_on => onChange({ ...links, depends_on })} />
    <LinkList title={t('下游')} hint={t('本任务成功完成后，下游到执行时间才会运行')} value={links.downstream ?? []} exclude={[...skip, ...links.depends_on ?? []]} nodes={nodes} kindFilter={kindFilter} onChange={downstream => onChange({ ...links, downstream })} />
  </>;
}

// List cell for 上游 / 下游: one item shows its name, several show their count; a click opens the list in a popover.
function LinkCell({ ids, nodes, title }: { ids: string[]; nodes: LinkNode[]; title: string }) {
  const [place, setPlace] = useState<{ left: number; top: number } | null>(null);
  const button = useRef<HTMLButtonElement>(null), panel = useRef<HTMLDivElement>(null);
  const items = ids.map(id => nodes.find(node => node.id === id)).filter(Boolean) as LinkNode[];
  useEffect(() => {
    if (!place) return;
    const close = (event: Event) => { const target = event.target as Node; if (!panel.current?.contains(target) && !button.current?.contains(target)) setPlace(null); };
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') setPlace(null); };
    document.addEventListener('pointerdown', close, true); window.addEventListener('scroll', close, true); window.addEventListener('resize', close); document.addEventListener('keydown', escape);
    return () => { document.removeEventListener('pointerdown', close, true); window.removeEventListener('scroll', close, true); window.removeEventListener('resize', close); document.removeEventListener('keydown', escape); };
  }, [place]);
  if (!items.length) return <>—</>;
  const open = () => { if (place) { setPlace(null); return; } const rect = button.current!.getBoundingClientRect(); setPlace({ left: Math.max(8, Math.min(rect.left, window.innerWidth - 288)), top: rect.bottom + 4 }); };
  return <>
    <button ref={button} type="button" className="link-cell" aria-expanded={!!place} title={items.map(item => item.name).join(', ')} onClick={open}>{items.length === 1 ? items[0].name : t('{0} 个', items.length)}</button>
    {place && <div ref={panel} className="link-popover" role="dialog" aria-label={title} style={{ left: place.left, top: place.top }}><strong>{title}</strong><ul>{items.map(item => <li key={item.id}><span className="link-kind">{item.kind === 'experiment' && <Icon name="experiment" size={14} />}{t(item.kind === 'task' ? '定时任务' : item.kind === 'experiment' ? '实验' : '报表')}</span><span className="link-name">{item.name}</span></li>)}</ul></div>}
  </>;
}

export function ScheduledQueries({ onMessage, onOpenReport }: { onMessage: (text: string) => void; onOpenReport: (reportId: string) => void }) {
  useLanguage();
  const [experiments, setExperiments] = useState<LinkNode[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]), [reports, setReports] = useState<ReportSchedule[]>([]), [connections, setConnections] = useState<{ id: string; name: string; redshift: boolean }[]>([]);
  const [form, setForm] = useState<Task | null>(null), [busy, setBusy] = useState(''), [error, setError] = useState(''), [requestedPage, setPage] = useState(0);
  const [now, setNow] = useState(Date.now());
  // A report's 编辑 opens its 定时任务 window right here (the same window as in the report editor).
  const [flowReport, setFlowReport] = useState<{ id: string; schedule: ReportFlowSchedule; datasets: FlowDataset[] } | null>(null);
  const rows: Row[] = [...tasks.map(task => ({ kind: 'task' as const, task })), ...reports.map(report => ({ kind: 'report' as const, report }))];
  const page = Math.min(requestedPage, Math.max(0, Math.ceil(rows.length / 10) - 1));
  const pageRows = rows.slice(page * 10, (page + 1) * 10);
  const reload = () => Promise.all([api('/scheduled-queries').then(setTasks), api('/scheduled-queries/reports').then(setReports), api('/scheduled-queries/experiments').then(setExperiments)]).catch(error => setError(error.message));
  useEffect(() => { void reload(); api('/connections').then(setConnections).catch(error => setError(error.message)); }, []);
  // Runs execute on the server in the background; while any is running, tick the elapsed time and poll for the result.
  const running = tasks.some(task => task.running) || reports.some(report => report.running);
  useEffect(() => {
    if (!running) return;
    let polling = false;
    const tick = window.setInterval(() => { if (!document.hidden) setNow(Date.now()); }, 1000);
    const poll = window.setInterval(() => { if (!document.hidden && !polling) { polling = true; void reload().finally(() => { polling = false; }); } }, 2000);
    return () => { window.clearInterval(tick); window.clearInterval(poll); };
  }, [running]);
  const replace = (task: Task) => setTasks(previous => previous.some(item => item.id === task.id) ? previous.map(item => item.id === task.id ? task : item) : [...previous, task]);
  const replaceReport = (report: ReportSchedule | null) => { if (report) setReports(previous => previous.map(item => item.id === report.id ? report : item)); };
  const act = async (key: string, work: () => Promise<void>) => {
    setBusy(key); setError('');
    try { await work(); } catch (error) { setError((error as Error).message); } finally { setBusy(''); }
  };
  // Saving links can change other tasks' and reports' upstream lists, so the whole list reloads.
  const save = () => act('save', async () => { replace(await api(form!.id ? `/scheduled-queries/${form!.id}` : '/scheduled-queries', { ...json(body(form!, true)), method: form!.id ? 'PUT' : 'POST' })); await reload(); setForm(null); onMessage(t('已保存')); });
  const nodes: LinkNode[] = [...tasks.filter(task => task.id).map(task => ({ ...task, id: task.id!, kind: 'task' as const })), ...reports.map(report => ({ ...report, kind: 'report' as const })), ...experiments];
  // Batch selection covers tasks and report schedules (ids do not overlap): 执行 / 终止 apply to both, 删除 to tasks.
  const rowIds = [...tasks.flatMap(task => task.id ? [task.id] : []), ...reports.map(report => report.id)];
  const selection = useSelection(rowIds);
  const reportOf = (id: string) => reports.find(report => report.id === id), taskOf = (id: string) => tasks.find(task => task.id === id);
  const isRunning = (id: string) => !!(reportOf(id) ?? taskOf(id))?.running;
  const deletable = (ids: string[]) => ids.filter(id => taskOf(id) && !isRunning(id));
  const removeMany = (ids: string[]) => runEach(deletable(ids), async value => { await api(`/scheduled-queries/${value}`, { method: 'DELETE' }); setTasks(previous => previous.filter(item => item.id !== value)); }).then(() => reload()).then(() => undefined);
  const runMany = (ids: string[]) => {
    askNotificationPermission();
    return runEach(ids.filter(id => !isRunning(id)), async value => {
      if (reportOf(value)) replaceReport(await api(`/scheduled-queries/reports/${value}/run`, json({}))); else replace(await api(`/scheduled-queries/${value}/run`, json({})));
    }).then(() => { setNow(Date.now()); return reload(); }).then(() => undefined);
  };
  const stopMany = (ids: string[]) => runEach(ids.filter(isRunning), async value => {
    if (reportOf(value)) replaceReport(await api(`/scheduled-queries/reports/${value}/stop`, json({}))); else replace(await api(`/scheduled-queries/${value}/stop`, json({})));
  }).then(() => reload()).then(() => undefined);
  const batchActions: BatchAction[] = [
    { key: 'run', label: t('执行'), icon: 'run', run: runMany },
    { key: 'stop', label: t('终止'), icon: 'stop', confirm: count => t('确定终止所选的 {0} 个定时任务？', count), run: stopMany },
    { key: 'delete', label: t('删除'), icon: 'delete', danger: true, confirm: () => t('确定删除所选的 {0} 个定时任务？', deletable(selection.chosen).length), run: removeMany },
  ];
  const toggle = (task: Task) => act(task.id!, async () => replace(await api(`/scheduled-queries/${task.id}`, { ...json(body({ ...task, schedule: { ...task.schedule, enabled: !task.schedule.enabled } })), method: 'PUT' })));
  const toggleReport = (report: ReportSchedule) => act(report.id, async () => replaceReport(await api(`/scheduled-queries/reports/${report.id}/enabled`, { ...json({ enabled: !report.schedule.enabled }), method: 'PUT' })));
  const run = (task: Task) => act(task.id!, async () => {
    askNotificationPermission(); replace(await api(`/scheduled-queries/${task.id}/run`, json({}))); setNow(Date.now()); });
  const runReport = (report: ReportSchedule) => act(report.id, async () => {
    askNotificationPermission(); replaceReport(await api(`/scheduled-queries/reports/${report.id}/run`, json({}))); setNow(Date.now()); });
  const stop = (task: Task) => act(task.id!, async () => {
    if (!await confirmAction(t('确定终止定时任务“{0}”？', task.name))) return;
    replace(await api(`/scheduled-queries/${task.id}/stop`, json({}))); onMessage(t('已终止')); });
  const stopReport = (report: ReportSchedule) => act(report.id, async () => {
    if (!await confirmAction(t('确定终止报表“{0}”的定时刷新？', report.name))) return;
    replaceReport(await api(`/scheduled-queries/reports/${report.id}/stop`, json({}))); await reload(); onMessage(t('已终止')); });
  // While a run is in progress its Run button becomes Stop, so the row keeps the same actions and widths.
  const runButton = (item: RunState, start: () => void, end: () => void) => item.running
    ? <button className="report-delete" disabled={!!busy} onClick={end} title={t('终止')} aria-label={t('终止')}><Icon name="stop" /></button>
    : <button disabled={!!busy} onClick={start} title={t('执行')} aria-label={t('执行')}><Icon name="run" /></button>;
  const remove = async (task: Task) => { if (await confirmAction(t('确定删除定时任务“{0}”？', task.name))) await act(task.id!, async () => { await api(`/scheduled-queries/${task.id}`, { method: 'DELETE' }); setTasks(previous => previous.filter(item => item.id !== task.id)); await reload(); }); };
  const elapsed = (item: RunState) => item.running && item.started_at ? queryDuration(Math.max(0, (now - new Date(item.started_at).getTime()) / 1000)) : queryDuration(item.duration_seconds);
  // While running, the 查询耗时 shows the time so far; hovering it shows the previous run's duration.
  const lastDuration = (item: RunState) => item.running && item.duration_seconds != null ? t('上次耗时：{0}', queryDuration(item.duration_seconds)) : undefined;
  const openFlow = (reportId: string) => act('flow:' + reportId, async () => {
    const item = await api(`/dashboards/${reportId}?include_datasets=true`);
    const document = item.document || {};
    const tabs: ReportTab[] = document.tabs?.length ? document.tabs : [{ id: 'main', name: t('标签页 {0}', 1) }];
    const loaded = new Map<string, Dataset>((item.datasets || []).map((source: Dataset) => [source.id, source]));
    const sources = (document.datasets || []).flatMap((source: { id: string }) => loaded.has(source.id) ? [loaded.get(source.id)!] : []);
    setFlowReport({ id: reportId, schedule: document.refreshSchedule || { enabled: false, time: defaultScheduleTime(), timezone: localTimeZone() },
      datasets: flowDatasetsOf(tabs, document.datasetFolders, sources.map((source: Dataset) => ({ id: source.id, name: source.name, dynamic: source.dynamic }))) });
  });
  const saveFlowSchedule = (schedule: ReportFlowSchedule) => {
    const target = flowReport!.id;
    setFlowReport(current => current && { ...current, schedule });
    api(`/scheduled-queries/reports/${target}/schedule`, { ...json({ enabled: schedule.enabled, time: schedule.time, timezone: schedule.timezone, serial: schedule.serial ?? [] }), method: 'PUT' })
      .then(replaceReport).catch(error => setError(error.message));
  };
  const localTime = (schedule: Schedule) => schedule.timezone === 'UTC' ? new Intl.DateTimeFormat(getLocale(), { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short' }).format(new Date(new Date().toISOString().slice(0, 10) + 'T' + schedule.time + ':00Z')) : '';
  const ready = !!(form && form.name.trim() && form.connection_id && form.sql.trim() && form.schedule.time);
  const cells = (schedule: Schedule, item: RunState & Links) => <>
    <td>{schedule.time} · {schedule.timezone}</td>
    <td><LinkCell ids={item.depends_on ?? []} nodes={nodes} title={t('上游')} /></td>
    <td><LinkCell ids={item.downstream ?? []} nodes={nodes} title={t('下游')} /></td>
    <td title={item.last_run_at ? formatUpdatedAt(item.last_run_at) : undefined}>{item.last_run_at ? formatUpdatedAt(item.last_run_at) : '—'}</td>
    <td><Duration plain live={elapsed(item)} last={lastDuration(item)} /></td>
    <td><RunStatus state={item} onMessage={onMessage} /></td>
  </>;
  return <section className="scheduled-queries dynamic-source">
    <header className="reports-heading"><h2>{t('定时任务')}</h2>{!form && <button className="primary" onClick={() => { setForm(initial()); setError(''); }}>{t('新建')}</button>}{!form && <BatchBar selection={selection} selectable={rowIds} disabled={!!busy} onMessage={onMessage} actions={batchActions} />}</header>
    {form ? <div className="settings-card scheduled-form"><fieldset disabled={!!busy}>
      <div className="connection-grid">
        <label>{t('名称')}<input value={form.name} maxLength={255} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
        <label>{t('连接名称')}<SearchSelect label={t('连接名称')} value={form.connection_id} options={connections.map(value => ({ value: value.id, label: `${value.name} · ${value.redshift ? 'Redshift' : 'PostgreSQL'}` }))} placeholder={t('选择已保存的连接')} onChange={connection_id => setForm({ ...form, connection_id })} /></label>
      </div>
      <label>SQL<textarea className="source-sql" rows={6} spellCheck={false} placeholder="SELECT ..." value={form.sql} onChange={event => setForm({ ...form, sql: event.target.value })} /></label>
      <div className="scheduled-time">
        <label><input type="checkbox" checked={form.schedule.enabled} onChange={event => setForm({ ...form, schedule: { ...form.schedule, enabled: event.target.checked } })} />{t('启用')}</label>
        <label>{t('执行时间')}<TimePicker label={t('执行时间')} value={form.schedule.time} onChange={time => setForm({ ...form, schedule: { ...form.schedule, time } })} /></label>
        <TimezoneSelect value={form.schedule.timezone} onChange={timezone => setForm({ ...form, schedule: { ...form.schedule, timezone } })} />
      </div>
      {localTime(form.schedule) && <small>{t('本地执行时间：{0}', localTime(form.schedule))}</small>}
      <LinksEditor links={form} nodes={nodes} self={form.id} onChange={links => setForm({ ...form, ...links })} />
      <div className="source-actions"><button onClick={() => { setForm(null); setError(''); }}>{t('取消')}</button><button className="primary" disabled={!ready} onClick={() => void save()}>{busy === 'save' ? t('处理中…') : t('保存')}</button></div>
    </fieldset></div> : <>
      <table className="reports-table scheduled-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={pageRows.flatMap(row => row.kind === 'task' ? row.task.id ? [row.task.id] : [] : [row.report.id])} disabled={!!busy} />{t('名称')}</span></th><th>ID</th><th>{t('执行时间')}</th><th>{t('上游')}</th><th>{t('下游')}</th><th>{t('上次执行')}</th><th>{t('查询耗时')}</th><th>{t('状态')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
        {rows.length ? pageRows.map(row => row.kind === 'task' ? <tr key={'task-' + row.task.id}>
          <td><span className="select-cell"><RowCheckbox selection={selection} id={row.task.id!} label={row.task.name} disabled={!!busy} /><button className="report-name" title={row.task.sql} disabled={!!busy} onClick={() => { setForm(row.task); setError(''); }}>{row.task.name}</button></span></td>
          <td className="report-id">{row.task.local_id ?? '—'}</td>
          {cells(row.task.schedule, row.task)}
          <td><div className="report-actions"><EnableSwitch label={t('启用 {0}', row.task.name)} checked={row.task.schedule.enabled} disabled={!!busy} onChange={() => void toggle(row.task)} />{runButton(row.task, () => void run(row.task), () => void stop(row.task))}<button disabled={!!busy} onClick={() => { setForm(row.task); setError(''); }} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button><button className="report-delete" disabled={!!busy || row.task.running} onClick={() => void remove(row.task)} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button></div></td>
        </tr> : <tr key={'report-' + row.report.id}>
          <td><span className="select-cell"><RowCheckbox selection={selection} id={row.report.id} label={row.report.name} disabled={!!busy} /><button className="report-name" title={row.report.name} disabled={!!busy} onClick={() => void openFlow(row.report.id)}>{row.report.name}</button></span></td>
          <td className="report-id">{row.report.local_id}</td>
          {cells(row.report.schedule, row.report)}
          <td><div className="report-actions"><EnableSwitch label={t('启用 {0}', row.report.name)} checked={row.report.schedule.enabled} disabled={!!busy} onChange={() => void toggleReport(row.report)} />{runButton(row.report, () => void runReport(row.report), () => void stopReport(row.report))}<button disabled={!!busy} onClick={() => void openFlow(row.report.id)} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button><button className="report-delete" disabled title={t('请在报表的“每日定时查询”中关闭')}><Icon name="delete" /></button></div></td>
        </tr>) : <tr><td colSpan={9} className="reports-empty">{t('暂无定时任务')}</td></tr>}
      </tbody></table>
      <Pagination page={page} total={rows.length} onChange={setPage} disabled={!!busy} />
    </>}
    {error && <p role="alert" className="source-error">{error}</p>}
    {flowReport && <ReportFlow key={flowReport.id} reportId={flowReport.id} schedule={flowReport.schedule} datasets={flowReport.datasets} onChange={saveFlowSchedule} onMessage={onMessage}
      onEdit={() => { const target = flowReport.id; setFlowReport(null); onOpenReport(target); }} onRefreshed={() => void reload()} onClose={() => { setFlowReport(null); void reload(); }} />}
  </section>;
}
