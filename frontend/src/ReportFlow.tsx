import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { api, json, tabTitle, type ReportTab } from './dashboard';
import { getLocale, t } from './i18n';
import { Icon } from './Icon';
import { SearchSelect } from './SearchSelect';
import { TimePicker } from './TimePicker';
import { TimezoneSelect } from './TimezoneSelect';
import { ReportTabs } from './ReportTabs';
import { confirmAction } from './confirmAction';
import { askNotificationPermission } from './RunNotifier';
import { formatUpdatedAt } from './dateTime';
import { queryDuration } from './DynamicSource';
import { RunStatus, type RunStatusState } from './RunStatus';
import './connections-settings.css';

// The report editor's 定时任务 dialog: the report's refresh schedule, and for each dynamic dataset the upstream tasks
// that run before it (each task may have upstream tasks of its own, and one task may feed several nodes). A run starts
// at the most upstream tasks; the tasks feeding one node run in parallel, or one after another when the node is in
// `serial`. The relation area shows one report tab at a time (the published page's tab strip).
//
// Layout: one column per level (datasets on the right, each task one column left of the furthest-left node it feeds),
// each task drawn once, next to the first node using it; each node is top-aligned with its first upstream task, so that
// link is a straight line. A task feeding several nodes in view sits level with the first and links through two rails (in and
// out) spanning those nodes; it looks like every other card.
export type ReportFlowSchedule = { enabled: boolean; time: string; timezone: string; serial?: string[] };
export type FlowDataset = { id: string; name: string; folder?: string; folderId?: string };
// The window's rows (editor and scheduled-tasks list alike): the report's dynamic datasets, tab by tab in tab order
// (each dataset under the first tab listing it), then those in no tab.
export function flowDatasetsOf(tabs: ReportTab[], folders: { id: string; datasetIds: string[] }[] | undefined, sources: { id: string; name: string; dynamic?: unknown }[]): FlowDataset[] {
  const dynamic = sources.filter(source => !!source.dynamic);
  const placed = new Set<string>();
  const rows = tabs.flatMap(tab => (folders?.find(folder => folder.id === tab.id)?.datasetIds || []).flatMap(value => {
    const source = dynamic.find(item => item.id === value);
    if (!source || placed.has(value)) return [];
    placed.add(value);
    return [{ id: source.id, name: source.name, folder: tabTitle(tab.name), folderId: tab.id }];
  }));
  return [...rows, ...dynamic.filter(source => !placed.has(source.id)).map(source => ({ id: source.id, name: source.name }))];
}
type RunState = { last_run_at?: string | null; duration_seconds?: number | null; last_error?: string | null; running?: boolean; started_at?: string | null; waiting?: boolean };
type FlowTask = RunState & { id: string; name: string; connection_id: string; sql: string; targets: string[]; position: number };
// run_nodes: the tasks and datasets the runs in progress cover.
type Flow = { tasks: FlowTask[]; datasets: Record<string, RunState>; running: boolean; run_nodes?: string[] };
// Inline editor, drawn where it acts:
//   create: a new upstream task of `node`, placed in the column left of it; edit: replaces the task's card;
//   upstreams (关联上级): existing tasks linked before `node`; targets (关联下级): the nodes task `id` runs before.
type TaskForm = { kind: 'create' | 'edit' | 'upstreams' | 'targets'; node: string; id?: string; picks: string[]; name: string; connection_id: string; sql: string; search: string; expanded: string[] };
type PickRow = { id: string; name: string; depth: number; dataset: boolean };
type PickGroup = { id: string; name: string; rows: PickRow[] };
// Fixed node sizes (styles.css .flow-card / .flow-form) so the layout is computed, not measured.
const CARD = { w: 236, h: 112 }, EDIT_FORM = { w: 300, h: 300 }, PICK_FORM = { w: 300, h: 340 };
const GAP_X = 52, GAP_Y = 14, ROW_GAP = 22, STUB = 14, CHROME = 54;
const NEW = 'form:new', NO_TAB = '__none__';

// The live 耗时 changes every second, which keeps a native tooltip from ever appearing; hovering it shows the previous
// run's duration in place instead.
export function Duration({ live, last, plain = false }: { live: string; last?: string; plain?: boolean }) {
  const [hover, setHover] = useState(false);
  const Tag = plain ? 'span' : 'b';
  return <Tag className="flow-card-duration" onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}>{hover && last ? last : live}</Tag>;
}

export function ReportFlow({ reportId, schedule, datasets, initialFolder, onChange, onEdit, onRefreshed, onMessage, onClose }: {
  reportId: string;
  schedule: ReportFlowSchedule;
  datasets: FlowDataset[];
  initialFolder?: string;
  onChange: (schedule: ReportFlowSchedule) => void;
  onEdit: (datasetId: string) => void;
  onRefreshed: (datasetIds: string[]) => void;
  onMessage: (message: string) => void;
  onClose: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null), body = useRef<HTMLDivElement>(null);
  const [flow, setFlow] = useState<Flow>({ tasks: [], datasets: {}, running: false });
  const [connections, setConnections] = useState<{ id: string; name: string; redshift: boolean }[]>([]);
  const [form, setForm] = useState<TaskForm | null>(null), [busy, setBusy] = useState(''), [error, setError] = useState('');
  const [now, setNow] = useState(Date.now());
  // Tab progress shows from the first run seen while this window is open until it closes (so a finished run stays).
  const [showProgress, setShowProgress] = useState(false);
  // Nodes of the latest run (kept after it ends): only the tabs holding one of them show progress.
  const [runNodes, setRunNodes] = useState<string[]>([]);
  // Tabs of the relation area: report tabs holding dynamic datasets, then datasets in no tab.
  const folderOf = (source: FlowDataset) => source.folderId || NO_TAB;
  const folders: ReportTab[] = [...new Map(datasets.map(source => [folderOf(source), source.folder || t('未分组')])).entries()].map(([id, name]) => ({ id, name }));
  const [folder, setFolder] = useState(() => folders.some(item => item.id === initialFolder) ? initialFolder! : folders[0]?.id ?? NO_TAB);
  const wasRunning = useRef(false), scrolled = useRef('');
  const serial = new Set(schedule.serial || []);
  const base = `/scheduled-queries/reports/${reportId}`;
  const [loaded, setLoaded] = useState(!reportId);
  const load = () => reportId ? api(`${base}/flow`).then((value: Flow) => setFlow(value)).catch(error => setError(error.message)).finally(() => setLoaded(true)) : Promise.resolve();
  useEffect(() => { dialog.current?.showModal(); void load(); api('/connections').then(setConnections).catch(error => setError(error.message)); }, []);
  const running = flow.running || flow.tasks.some(task => task.running) || Object.values(flow.datasets).some(state => state.running);
  // While anything runs, tick the elapsed time and poll; when the run ends, the editor reloads the refreshed datasets.
  useEffect(() => {
    let polling = false;
    if (running) { wasRunning.current = true; setShowProgress(true); setRunNodes(flow.run_nodes || []); const tick = window.setInterval(() => { if (!document.hidden) setNow(Date.now()); }, 1000), poll = window.setInterval(() => { if (!document.hidden && !polling) { polling = true; void load().finally(() => { polling = false; }); } }, 1500); return () => { window.clearInterval(tick); window.clearInterval(poll); }; }
    if (wasRunning.current) { wasRunning.current = false; onRefreshed(datasets.map(source => source.id)); }
  }, [running]);
  // A rerun started during a run adds its nodes to the run's.
  useEffect(() => { const value = flow.run_nodes; if (value?.length) setRunNodes(previous => [...new Set([...previous, ...value])]); }, [flow]);
  const act = async (key: string, work: () => Promise<void>) => {
    setBusy(key); setError('');
    try { await work(); } catch (error) { setError((error as Error).message); } finally { setBusy(''); }
  };
  const byId = new Map(flow.tasks.map(task => [task.id, task]));
  const kids = (node: string) => flow.tasks.filter(task => task.targets.includes(node)).sort((a, b) => a.position - b.position);
  // Every task that runs before node; linking node before one of these would make a cycle.
  const upstreamOf = (node: string) => { const found = new Set<string>(), stack = kids(node).map(task => task.id); while (stack.length) { const value = stack.pop()!; if (found.has(value)) continue; found.add(value); stack.push(...kids(value).map(task => task.id)); } return found; };
  const nodeName = (node: string) => byId.get(node)?.name ?? datasets.find(source => source.id === node)?.name ?? node;
  const runBody = () => json({ serial: [...serial] });
  const runAll = () => act('run', async () => { askNotificationPermission(); await api(`${base}/run`, runBody()); setNow(Date.now()); await load(); });
  // A task runs with every task and dataset after it, in order; a dataset (nothing runs after it) refreshes alone.
  const runNode = (node: string, task: boolean) => act(node, async () => { askNotificationPermission(); setFlow(await api(`${base}/nodes/${node}/run`, json({ serial: [...serial], scope: task ? 'downstream' : 'single' }))); setNow(Date.now()); });
  const stop = () => act('stop', async () => { if (!await confirmAction(t('确定终止本报表的定时任务？'))) return; await api(`${base}/stop`, json({})); await load(); onMessage(t('已终止')); });
  const submit = () => act('save', async () => {
    const value = form!;
    if (value.kind === 'targets') setFlow(await api(`${base}/tasks/${value.id}/targets`, { ...json({ targets: value.picks }), method: 'PUT' }));
    else if (value.kind === 'upstreams') setFlow(await api(`${base}/nodes/${value.node}/upstreams`, { ...json({ upstreams: value.picks }), method: 'PUT' }));
    else {
      const body = json({ name: value.name, connection_id: value.connection_id, sql: value.sql, feeds: value.node });
      setFlow(await api(value.kind === 'edit' ? `${base}/tasks/${value.id}` : `${base}/tasks`, { ...body, method: value.kind === 'edit' ? 'PUT' : 'POST' }));
    }
    setForm(null); onMessage(t('已保存'));
  });
  const removeTask = (task: FlowTask) => act(task.id, async () => {
    const message = task.targets.length > 1 ? t('确定删除任务“{0}”？它同时用于 {1} 个下游。', task.name, task.targets.length)
      : t(kids(task.id).length ? '确定删除任务“{0}”及其全部上游任务？' : '确定删除任务“{0}”？', task.name);
    if (!await confirmAction(message)) return;
    setFlow(await api(`${base}/tasks/${task.id}`, { method: 'DELETE' }));
  });
  const toggleSerial = (node: string) => onChange({ ...schedule, serial: serial.has(node) ? [...serial].filter(item => item !== node) : [...serial, node] });
  const elapsed = (item: RunState) => item.running && item.started_at ? queryDuration(Math.max(0, (now - new Date(item.started_at).getTime()) / 1000)) : queryDuration(item.duration_seconds);
  // While running, the 耗时 shows the time so far; hovering it shows the previous run's duration.
  const lastDuration = (item: RunState) => item.running && item.duration_seconds != null ? t('上次耗时：{0}', queryDuration(item.duration_seconds)) : undefined;
  const locked = !!busy || running || !!form;
  const open = (value: Pick<TaskForm, 'kind' | 'node'> & Partial<TaskForm>) => { setError(''); setForm({ picks: [], name: '', connection_id: connections[0]?.id || '', sql: '', search: '', expanded: [folder], ...value }); };
  const switchFolder = (value: string) => { setFolder(value); setForm(null); setError(''); };

  // Link pickers list every node as a hierarchy: this tab's datasets first, each followed by its upstream tasks,
  // indented one level per step upstream (each task once, under the first node using it); then the other tabs.
  const hierarchy = (): PickGroup[] => {
    const groups: PickGroup[] = [], seen = new Set<string>();
    const walk = (rows: PickRow[], node: string, depth: number) => {
      for (const task of kids(node)) {
        if (seen.has(task.id)) continue;
        seen.add(task.id);
        rows.push({ id: task.id, name: task.name, depth, dataset: false });
        walk(rows, task.id, depth + 1);
      }
    };
    for (const item of [...folders.filter(value => value.id === folder), ...folders.filter(value => value.id !== folder)]) {
      const rows: PickRow[] = [];
      for (const source of datasets.filter(value => folderOf(value) === item.id)) {
        rows.push({ id: source.id, name: source.name, depth: 0, dataset: true });
        walk(rows, source.id, 1);
      }
      groups.push({ id: item.id, name: item.name, rows });
    }
    const rest = flow.tasks.filter(task => !seen.has(task.id));
    if (rest.length) groups.push({ id: 'other', name: t('其他任务'), rows: rest.map(task => ({ id: task.id, name: task.name, depth: 0, dataset: false })) });
    return groups;
  };

  const action = (icon: string, label: string, onClick: () => void, disabled: boolean, danger = false) =>
    <button className={danger ? 'report-delete' : undefined} title={label} aria-label={label} disabled={disabled} onClick={onClick}><Icon name={icon} /></button>;
  // While a run is in progress, a node it has already finished with a failure may be rerun without waiting for the rest.
  const runAction = (node: string, task: boolean, state: RunState) => {
    const retry = !state.running && !state.waiting && !!state.last_error;
    const label = busy === node ? t('执行中…') : task ? t('运行此任务及后续任务') : t('刷新此数据集');
    return <button title={label} aria-label={label} disabled={!!busy || !!form || !reportId || (running && !retry)} onClick={() => void runNode(node, task)}><Icon name="run" /></button>;
  };
  const modeAction = (node: string) => kids(node).length > 1 && action(serial.has(node) ? 'serial' : 'parallel', serial.has(node) ? t('上游串行执行，点击改为并行') : t('上游并行执行，点击改为串行'), () => toggleSerial(node), locked);
  const card = (title: string, state: RunState, actions: ReactNode, badge?: ReactNode) => <div className={`flow-card${state.running ? ' running' : ''}`}>
    <div className="flow-card-head"><strong title={title}>{title}</strong>{badge}</div>
    <div className="flow-card-line"><span>{t('上次执行')}</span><b title={state.last_run_at ? formatUpdatedAt(state.last_run_at) : undefined}>{state.last_run_at ? formatUpdatedAt(state.last_run_at) : '—'}</b></div>
    <div className="flow-card-line flow-card-split"><span className="flow-card-pair"><span>{t('查询耗时')}</span><Duration live={elapsed(state)} last={lastDuration(state)} /></span><span className="flow-card-pair"><span>{t('状态')}</span><RunStatus state={state} onMessage={onMessage} /></span></div>
    <div className="flow-card-actions">{actions}</div>
  </div>;
  const taskCard = (task: FlowTask, node: string) => card(task.name, task, <>
    {action('edit', t('编辑'), () => open({ kind: 'edit', node, id: task.id, name: task.name, connection_id: task.connection_id, sql: task.sql }), locked)}
    {runAction(task.id, true, task)}
    {action('add-sibling', t('添加同级'), () => open({ kind: 'create', node }), locked)}
    {action('add-upstream', t('添加上级'), () => open({ kind: 'create', node: task.id }), locked)}
    {action('link-upstream', t('关联上级'), () => open({ kind: 'upstreams', node: task.id, picks: kids(task.id).map(item => item.id) }), locked)}
    {action('link-downstream', t('关联下级'), () => open({ kind: 'targets', node, id: task.id, picks: [...task.targets] }), locked)}
    {modeAction(task.id)}
    {action('delete', t('删除'), () => void removeTask(task), locked, true)}
  </>, task.targets.length > 1 ? <span className="dataset-label" title={t('同时用于：{0}', task.targets.map(nodeName).join('、'))}>{t('共用 {0}', task.targets.length)}</span> : undefined);
  const datasetCard = (source: FlowDataset) => card(source.name, flow.datasets[source.id] || {}, <>
    {action('edit', t('编辑'), () => onEdit(source.id), locked)}
    {runAction(source.id, false, flow.datasets[source.id] || {})}
    {action('add-upstream', t('添加上游'), () => open({ kind: 'create', node: source.id }), locked || !reportId)}
    {action('link-upstream', t('关联上级'), () => open({ kind: 'upstreams', node: source.id, picks: kids(source.id).map(item => item.id) }), locked || !reportId)}
    {modeAction(source.id)}
  </>, <span className="dataset-label">{t('动态')}</span>);

  const editor = (value: TaskForm) => {
    const picking = value.kind === 'upstreams' || value.kind === 'targets';
    // 关联上级 of node: tasks that do not already run after it. 关联下级 of a task: nodes that do not run before it.
    const before = value.kind === 'targets' ? upstreamOf(value.id!) : new Set<string>();
    const pickable = (row: PickRow) => value.kind === 'upstreams'
      ? !row.dataset && row.id !== value.node && !upstreamOf(row.id).has(value.node)
      : row.id !== value.id && !before.has(row.id);
    // A task used only here cannot be unlinked from it (it would feed nothing); it is deleted instead.
    const fixed = (id: string) => value.kind === 'upstreams' && byId.get(id)?.targets.length === 1 && byId.get(id)?.targets[0] === value.node;
    const ready = value.kind === 'targets' ? value.picks.length > 0 : value.kind === 'upstreams' ? true : !!(value.connection_id && value.sql.trim());
    const title = { create: t('添加上游任务'), edit: t('编辑上游任务'), upstreams: t('关联上级'), targets: t('关联下级') }[value.kind];
    return <div className={`flow-card flow-form${picking ? ' flow-picker' : ''}`}><fieldset disabled={busy === 'save'}>
      <strong title={nodeName(value.id || value.node)}>{title} · {nodeName(value.id || value.node)}</strong>
      {picking ? (() => {
        // Same look and behaviour as the editor's dataset picker: tab folders that expand (this tab open by default),
        // rows indented one level per step upstream; a click picks or unpicks a row. Over 20 rows, a search field.
        const groups = hierarchy(), total = groups.reduce((sum, group) => sum + group.rows.length + 1, 0);
        const query = total > 20 ? value.search.trim().toLocaleLowerCase() : '';
        const shared = (id: string) => (byId.get(id)?.targets.length ?? 0) > 1;
        const toggle = (id: string) => setForm({ ...value, picks: value.picks.includes(id) ? value.picks.filter(item => item !== id) : [...value.picks, id] });
        return <div className="dataset-options dataset-folder-menu flow-link-menu" role="group" aria-label={title}>
          {total > 20 && <input type="search" aria-label={t('搜索任务和数据集')} placeholder={t('搜索任务和数据集')} value={value.search} onChange={event => setForm({ ...value, search: event.target.value })} />}
          <div className="dataset-folder-list">
            {groups.map(group => {
              const rows = query && !group.name.toLocaleLowerCase().includes(query) ? group.rows.filter(row => row.name.toLocaleLowerCase().includes(query)) : group.rows;
              if (query && !rows.length) return null;
              const expanded = !!query || value.expanded.includes(group.id);
              return <div key={group.id}>
                <button type="button" className="dataset-folder-row" aria-expanded={expanded} title={group.name}
                  onClick={() => setForm({ ...value, expanded: expanded ? value.expanded.filter(item => item !== group.id) : [...value.expanded, group.id] })}>
                  <img src="/import-icons/chevron-down.svg" alt="" /><Icon name="folder" /><span className="dataset-option-name">{group.name}</span>
                </button>
                {expanded && rows.map(row => {
                  const allowed = pickable(row), picked = value.picks.includes(row.id);
                  return <button key={row.id} type="button" className="dataset-folder-member" style={{ paddingLeft: 27 + row.depth * 16 }}
                    aria-pressed={allowed ? picked : undefined} disabled={!allowed || fixed(row.id)}
                    title={fixed(row.id) ? t('只用于这里的上游任务不能取消关联，请删除它') : row.name} onClick={() => toggle(row.id)}>
                    {row.dataset && <span className="dataset-label">{t('动态')}</span>}
                    <span className="dataset-option-caption">{row.depth > 0 && <span className="flow-link-elbow" aria-hidden="true">└</span>}<span className="dataset-option-name">{row.name}</span>
                      {shared(row.id) && <span className="dataset-label">{t('共用 {0}', byId.get(row.id)!.targets.length)}</span>}</span>
                    {picked && <Icon name="check" />}
                  </button>;
                })}
              </div>;
            })}
          </div>
          {value.kind === 'targets' && !value.picks.length && <small className="source-error">{t('至少保留一个下游')}</small>}
        </div>;
      })() : <>
        <label>{t('名称')}<input value={value.name} maxLength={255} placeholder={t('留空则自动命名为“前置任务n”')} onChange={event => setForm({ ...value, name: event.target.value })} /></label>
        <label>{t('连接名称')}<SearchSelect label={t('连接名称')} value={value.connection_id} options={connections.map(item => ({ value: item.id, label: `${item.name} · ${item.redshift ? 'Redshift' : 'PostgreSQL'}` }))} placeholder={t('选择已保存的连接')} onChange={connection_id => setForm({ ...value, connection_id })} /></label>
        <label>SQL<textarea className="source-sql" rows={4} spellCheck={false} placeholder="SELECT ..." value={value.sql} onChange={event => setForm({ ...value, sql: event.target.value })} /></label>
      </>}
      <div className="flow-form-actions"><button onClick={() => { setForm(null); setError(''); }}>{t('取消')}</button><button className="primary" disabled={!ready} onClick={() => void submit()}>{busy === 'save' ? t('处理中…') : t('保存')}</button></div>
    </fieldset></div>;
  };

  // ---- Layout of the current tab ----
  const visibleDatasets = datasets.filter(source => folderOf(source) === folder);
  const replacing = (id: string) => (form?.kind === 'edit' || form?.kind === 'upstreams' || form?.kind === 'targets') && (form.id || form.node) === id;
  const home = new Map<string, string>(), treeKids = new Map<string, string[]>();
  const walk = (node: string) => {
    const list = kids(node).filter(task => !home.has(task.id)).map(task => task.id);
    list.forEach(task => home.set(task, node));
    if (form?.kind === 'create' && form.node === node) list.push(NEW);
    treeKids.set(node, list);
    list.forEach(task => { if (task !== NEW) walk(task); });
  };
  visibleDatasets.forEach(source => walk(source.id));
  const inView = (node: string) => home.has(node) || visibleDatasets.some(source => source.id === node);
  const levels = new Map<string, number>();
  const levelOf = (node: string): number => {
    if (levels.has(node)) return levels.get(node)!;
    const value = node === NEW ? levelOf(form!.node) + 1 : byId.has(node) ? 1 + Math.max(0, ...byId.get(node)!.targets.filter(inView).map(levelOf)) : 0;
    levels.set(node, value);
    return value;
  };
  const size = (node: string) => node === NEW || (replacing(node) && form?.kind === 'edit') ? EDIT_FORM : replacing(node) ? PICK_FORM : CARD;
  const span = new Map<string, number>();
  const spanOf = (node: string): number => {
    if (span.has(node)) return span.get(node)!;
    const list = treeKids.get(node) || [];
    const value = Math.max(size(node).h, list.reduce((sum, kid) => sum + spanOf(kid), 0) + GAP_Y * Math.max(0, list.length - 1));
    span.set(node, value);
    return value;
  };
  // Each node is top-aligned with the block of its upstream tasks (its first upstream task shares its top), so every
  // card of a row starts on the same line and a node's link to its first upstream task is straight.
  const top = new Map<string, number>();
  const place = (node: string, y: number) => {
    top.set(node, y);
    let next = y;
    for (const kid of treeKids.get(node) || []) { place(kid, next); next += spanOf(kid) + GAP_Y; }
  };
  let height = 0;
  for (const source of visibleDatasets) { place(source.id, height); height += spanOf(source.id) + ROW_GAP; }
  height = Math.max(0, height - ROW_GAP);
  const nodes = [...top.keys()];
  const maxLevel = Math.max(0, ...nodes.map(levelOf));
  const columnWidth = Array.from({ length: maxLevel + 1 }, (_, level) => Math.max(CARD.w, ...nodes.filter(node => levelOf(node) === level).map(node => size(node).w)));
  const contentWidth = columnWidth.reduce((sum, value) => sum + value, 0) + GAP_X * maxLevel;
  const rightOf = (node: string) => columnWidth.slice(0, levelOf(node)).reduce((sum, value) => sum + value + GAP_X, 0);
  const leftOf = (node: string) => contentWidth - rightOf(node) - size(node).w;
  const centerOf = (node: string) => top.get(node)! + size(node).h / 2;
  // Shared tasks (several downstream nodes in view) link through two rails (in and out) spanning what they connect.
  const rails = new Map<string, { low: number; high: number }>();
  for (const node of nodes) {
    const task = byId.get(node);
    const targets = task ? task.targets.filter(inView) : [];
    if (!task || targets.length < 2 || replacing(node)) continue;
    const inbound = (treeKids.get(node) || []).concat(kids(node).map(item => item.id).filter(inView)).map(centerOf);
    const centers = [...targets.map(centerOf), ...inbound, centerOf(node)];
    rails.set(node, { low: Math.min(...centers), high: Math.max(...centers) });
  }
  // Links: straight when level, otherwise a bracket turning half-way between the columns.
  const paths: { key: string; d: string; arrow: boolean }[] = [];
  for (const node of nodes) {
    if (node === NEW) {
      const target = form!.node, x1 = leftOf(NEW) + size(NEW).w, y1 = centerOf(NEW), into = rails.has(target);
      const x2 = leftOf(target) - (into ? STUB : 0), y2 = centerOf(target);
      paths.push({ key: NEW, d: Math.abs(y1 - y2) < 0.5 || into ? `M${x1},${y1} H${x2}` : `M${x1},${y1} H${x2 - GAP_X / 2} V${y2} H${x2}`, arrow: !into });
      continue;
    }
    const task = byId.get(node);
    if (!task) continue;
    const x1 = leftOf(node) + size(node).w, y1 = centerOf(node), own = rails.get(node);
    if (own) {
      const rail = x1 + STUB;
      paths.push({ key: node + ':out', d: `M${rail},${own.low} V${own.high}`, arrow: false });
      for (const target of task.targets.filter(inView)) paths.push({ key: node + '>' + target, d: `M${rail},${centerOf(target)} H${leftOf(target) - (rails.has(target) ? STUB : 0)}`, arrow: !rails.has(target) });
      continue;
    }
    for (const target of task.targets.filter(inView)) {
      const into = rails.has(target), x2 = leftOf(target) - (into ? STUB : 0), y2 = centerOf(target);
      paths.push({ key: node + '>' + target, d: Math.abs(y1 - y2) < 0.5 || into ? `M${x1},${y1} H${x2}` : `M${x1},${y1} H${x2 - GAP_X / 2} V${y2} H${x2}`, arrow: !into });
    }
  }
  for (const [node, own] of rails) {
    if (kids(node).some(item => inView(item.id))) paths.push({ key: node + ':in', d: `M${leftOf(node) - STUB},${own.low} V${own.high}`, arrow: false });
  }
  // Dialog width: the datasets plus 2 upstream levels by default, up to 3; more levels scroll sideways.
  const columns = Math.min(Math.max(maxLevel, 2), 3);
  // At least wide enough for the one-row toolbar (schedule on the left, last run and 运行 on the right).
  const width = Math.max(960, CARD.w + columns * (CARD.w + GAP_X) + CHROME + (form ? EDIT_FORM.w - CARD.w : 0));
  // Each tab opens scrolled to the right end and the top, so the datasets and their status are visible first.
  useLayoutEffect(() => { if (scrolled.current !== folder && body.current && loaded) { scrolled.current = folder; body.current.scrollLeft = body.current.scrollWidth; body.current.scrollTop = 0; } }, [folder, loaded]);

  const nodeView = (node: string): ReactNode => {
    const content = node === NEW || replacing(node) ? editor(form!) : byId.has(node) ? taskCard(byId.get(node)!, home.get(node)!) : datasetCard(visibleDatasets.find(source => source.id === node)!);
    const own = rails.has(node);
    return <div key={node} className="flow-place" style={{ right: rightOf(node), top: top.get(node)!, width: size(node).w }}>
      {own && kids(node).some(item => inView(item.id)) && <span className="flow-stub flow-stub-in" aria-hidden="true" />}{content}{own && <span className="flow-stub flow-stub-out" aria-hidden="true" />}
    </div>;
  };
  const localTime = schedule.timezone === 'UTC' ? new Intl.DateTimeFormat(getLocale(), { hour: '2-digit', minute: '2-digit', hourCycle: 'h23', timeZoneName: 'short' }).format(new Date(new Date().toISOString().slice(0, 10) + 'T' + schedule.time + ':00Z')) : '';
  // The latest run: intervals (start = finish - duration; a running item ends now) chained back from the one that
  // finished last, as long as each starts within a minute of the next one's start. Shown beside the 运行 button.
  const lastRun = (() => {
    const states: RunState[] = [...datasets.map(source => flow.datasets[source.id] || {}), ...flow.tasks];
    const spans = states.flatMap(state => {
      if (state.running && state.started_at) return [{ start: new Date(state.started_at).getTime(), end: now }];
      if (!state.last_run_at) return [];
      const end = new Date(state.last_run_at).getTime();
      return [{ start: end - (state.duration_seconds || 0) * 1000, end }];
    }).sort((a, b) => b.end - a.end);
    let start = spans[0]?.start ?? 0;
    for (const span of spans.slice(1)) if (span.end >= start - 60000) start = Math.min(start, span.start);
    const end = spans[0]?.end;
    return { start, finished: running || end == null ? null : new Date(end).toISOString(), duration: end == null ? '—' : queryDuration(Math.max(0, (end - start) / 1000)) };
  })();
  // The last finished run's total, kept while a new run is under way (hover on the running 耗时 shows it); stored per
  // report so it is known when the window opens during a run.
  const totalKey = 'mybi:flow-last-total:' + reportId;
  if (!running && lastRun.finished && reportId) localStorage.setItem(totalKey, lastRun.duration);
  const previousTotal = reportId ? localStorage.getItem(totalKey) || '' : '';
  // Each tab's progress: its datasets and every task upstream of them; done = succeeded (in this run while running).
  const done = (state: RunState) => !state.running && !state.waiting && !state.last_error && !!state.last_run_at && (!running || new Date(state.last_run_at).getTime() >= lastRun.start);
  // A partial run shows progress only on the tabs it touches, counting only its own nodes there.
  const tabProgress = (tab: ReportTab) => {
    const ids = datasets.filter(source => folderOf(source) === tab.id).map(source => source.id);
    const covered = (id: string) => !runNodes.length || runNodes.includes(id);
    const nodeIds = [...ids, ...new Set(ids.flatMap(id => [...upstreamOf(id)]))].filter(covered);
    if (!nodeIds.length) return null;
    const states: RunState[] = nodeIds.map(id => byId.get(id) || flow.datasets[id] || {});
    const finished = states.filter(done).length;
    const failed = states.find(state => !state.running && !state.waiting && state.last_error);
    const summary: RunStatusState = { running: states.some(state => state.running), waiting: states.some(state => state.waiting),
      last_error: failed?.last_error, last_run_at: states.length && finished === states.length ? 'done' : null };
    return <span className="report-flow-tab-progress"><span>{finished}/{states.length}</span><RunStatus state={summary} onMessage={onMessage} /></span>;
  };
  const close = () => { if (busy !== 'save') onClose(); };
  const noop = () => {};
  return <dialog ref={dialog} className="import-dialog" aria-label={t('定时任务')} onCancel={event => { event.preventDefault(); if (form) setForm(null); else close(); }}>
    <section className="modal import-modal report-flow-modal" style={{ width }}>
      <div className="modal-head"><div className="import-heading"><h2>{t('定时任务')}</h2></div><button className="import-close" aria-label={t('关闭')} onClick={close}><Icon name="close" /></button></div>
      <div className="report-flow-toolbar">
        <div className="report-flow-schedule">
          <label><input type="checkbox" checked={schedule.enabled} onChange={event => onChange({ ...schedule, enabled: event.target.checked })} />{t('开启定时')}</label>
          <TimePicker label={t('执行时间')} value={schedule.time} disabled={!schedule.enabled} onChange={time => onChange({ ...schedule, time })} />
          <TimezoneSelect disabled={!schedule.enabled} value={schedule.timezone} onChange={timezone => onChange({ ...schedule, timezone })} />
          {localTime && <small>{t('本地执行时间：{0}', localTime)}</small>}
        </div>
        <div className="report-flow-run">
          <span>{t('上次执行')}<b>{running ? '—' : lastRun.finished ? formatUpdatedAt(lastRun.finished) : '—'}</b></span>
          <span>{t('耗时')}<Duration live={lastRun.duration} last={running && previousTotal ? t('上次耗时：{0}', previousTotal) : undefined} /></span>
          {running
            ? <button className="report-flow-stop" disabled={busy === 'stop' || !reportId} onClick={() => void stop()}><Icon name="stop" />{t('终止')}</button>
            : <button className="primary" disabled={!!busy || !!form || !reportId || !datasets.length} onClick={() => void runAll()}><Icon name="run" />{t('运行')}</button>}
        </div>
      </div>
      {/* The published page's tab strip (one shared component), for switching the relation area between tabs. */}
      <div className="report-flow-tabs"><ReportTabs tabs={folders} activeId={folder} readOnly onSelect={switchFolder} onCreate={noop} onCopy={noop} onRename={noop} onDelete={noop} onReorder={noop} badge={showProgress && folders.length > 1 ? tabProgress : undefined} /></div>
      <div ref={body} className="report-flow-body dynamic-source">
        {!reportId && <p className="source-hint">{t('保存报表后才能添加上游任务和重跑')}</p>}
        {datasets.length ? <div className="report-flow-canvas" style={{ width: contentWidth, height }}>
          <svg className="flow-arrows" width={contentWidth} height={height} aria-hidden="true"><defs><marker id="flow-arrow-head" viewBox="0 0 8 11" refX="8" refY="5.5" markerWidth="8" markerHeight="11" orient="auto"><path d="M0,0 L8,5.5 L0,11 z" /></marker></defs>
            {paths.map(path => <path key={path.key} d={path.d} markerEnd={path.arrow ? 'url(#flow-arrow-head)' : undefined} />)}</svg>
          {nodes.map(nodeView)}
        </div> : <p className="reports-empty">{t('报表中暂无动态数据集')}</p>}
      </div>
      {error && <p role="alert" className="source-error report-flow-error">{error}</p>}
    </section>
  </dialog>;
}
