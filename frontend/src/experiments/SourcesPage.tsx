// 数据来源: datasets mapped for experiments. Assignment sources log exposures (unit, time, experiment key, variant);
// fact sources hold the events metrics are computed from.
import { useEffect, useState } from 'react';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { Pagination } from '../Pagination';
import { confirmAction } from '../confirmAction';
import { BatchBar, PageCheckbox, RowCheckbox, deleteAction, runEach, useSelection } from '../BatchSelection';
import { type DatasetOption, type SourceItem, pageOf, request, send } from './common';
import { Modal } from './Modal';

export type { Discovered };

type Entity = { id: string; name: string; description: string; version: number };
type Preview = { count: number; first: string | null; last: string | null; invalid: number };
type Form = { id?: string; version?: number; name: string; kind: 'assignment' | 'fact'; dataset_id: string; mapping: Record<string, string>; description: string };
type Discovered = { key: string; variants: { key: string; units: number }[]; first_seen: string | null; last_seen: string | null };

const mappingFields = { assignment: [['unit', '单元字段'], ['timestamp', '曝光时间字段'], ['experiment_key', '实验 key 字段'], ['variant', '变体字段']], fact: [['unit', '单元字段'], ['timestamp', '事件时间字段']] } as const;

export function SourcesPage({ onMessage, onUseExperiment, imported, onConnect }: { imported: string; onConnect: () => void; onMessage: (text: string) => void; onUseExperiment?: (sourceId: string, item: Discovered) => void }) {
  useLanguage();
  const [items, setItems] = useState<SourceItem[]>([]), [datasets, setDatasets] = useState<DatasetOption[]>([]), [error, setError] = useState('');
  const [form, setForm] = useState<Form | null>(null), [busy, setBusy] = useState(false), [requestedPage, setPage] = useState(0);
  const [discovered, setDiscovered] = useState<{ source: SourceItem; items: Discovered[]; engine: string } | null>(null);
  const [entities, setEntities] = useState<Entity[]>([]), [manage, setManage] = useState(false);
  const [preview, setPreview] = useState<{ name: string; data: Preview } | null>(null);
  const reload = () => request<SourceItem[]>('/experiment-sources').then(setItems).catch(e => setError(e.message));
  useEffect(() => { void reload(); request<Entity[]>('/experiment-sources/entities').then(setEntities).catch(e => setError(e.message)); }, []);
  useEffect(() => {
    let live = true;
    request<DatasetOption[]>('/experiment-sources/datasets').then(options => {
      if (!live) return;
      setDatasets(options);
      if (imported && options.some(item => item.id === imported)) setForm(current => current && { ...current, dataset_id: imported, mapping: {} });
    }).catch(e => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [imported]);
  const [search, setSearch] = useState(''), [kind, setKind] = useState('');
  const query = search.trim().toLowerCase();
  const filtered = items.filter(item => (!kind || item.kind === kind) && (!query || [item.name, item.dataset_name, item.description].some(text => text?.toLowerCase().includes(query))));
  const page = pageOf(requestedPage, filtered.length), rows = filtered.slice(page * 10, page * 10 + 10), ids = filtered.map(item => item.id), selection = useSelection(ids);
  const run = async (work: () => Promise<void>) => { setBusy(true); setError(''); try { await work(); } catch (e) { setError((e as Error).message); } finally { setBusy(false); } };
  const dataset = datasets.find(item => item.id === form?.dataset_id);
  const reserved = new Set(mappingFields.assignment.map(([role]) => form?.mapping[role]));
  const dimensions = (dataset?.fields || []).filter(field => ['string', 'date'].includes(field.type) && !reserved.has(field.name));
  const selected = dimensions.filter(field => form?.mapping.dimensions === 'explicit' ? form.mapping['dim:' + field.name] === field.name : !!form?.id);
  const save = () => run(async () => {
    const mapping = form!.kind === 'fact' ? form!.mapping : {
      ...Object.fromEntries(Object.entries(form!.mapping).filter(([key]) => !key.startsWith('dim:'))),
      dimensions: 'explicit', ...Object.fromEntries(selected.map(field => ['dim:' + field.name, field.name])),
    };
    const saved = await send(form!.id ? `/experiment-sources/${form!.id}` : '/experiment-sources', { name: form!.name, kind: form!.kind, dataset_id: form!.dataset_id, mapping, description: form!.description, version: form!.version }, form!.id ? 'PUT' : 'POST') as SourceItem;
    setItems(previous => previous.some(item => item.id === saved.id) ? previous.map(item => item.id === saved.id ? saved : item) : [...previous, saved]);
    setForm(null); onMessage(t('已保存'));
  });
  const remove = async (item: SourceItem) => { if (await confirmAction(t('确定删除数据来源“{0}”？', item.name))) await run(async () => { await request(`/experiment-sources/${item.id}`, { method: 'DELETE' }); setItems(previous => previous.filter(value => value.id !== item.id)); }); };
  const removeMany = (values: string[]) => runEach(values, async value => { await request(`/experiment-sources/${value}`, { method: 'DELETE' }); setItems(previous => previous.filter(item => item.id !== value)); }).then(() => undefined);
  const discover = (item: SourceItem) => run(async () => { const result = await send(`/experiment-sources/${item.id}/discover`, {}) as { engine: string; experiments: Discovered[] }; setDiscovered({ source: item, items: result.experiments, engine: result.engine }); });
  const edit = (item: SourceItem) => { setForm({ id: item.id, version: item.version, name: item.name, kind: item.kind, dataset_id: item.dataset_id, mapping: { ...item.mapping }, description: item.description }); setError(''); };
  const fieldChoices = (role: string) => (dataset?.fields || []).filter(field => role === 'unit' ? ['string', 'integer'].includes(field.type) : role !== 'timestamp' || field.type === 'date' || field.type === 'string');
  const entity = form?.mapping.entity || 'user';
  if (manage) return <Entities items={entities} onChange={setEntities} onClose={() => setManage(false)} onMessage={onMessage} />;
  if (form) return <section className="access-section">
    <header className="reports-heading"><h2>{form.id ? t('编辑数据来源') : t('新建数据来源')}</h2></header>
    <div className="settings-card access-form exp-form"><fieldset disabled={busy}>
      <label>{t('名称')}<input value={form.name} maxLength={255} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
      <div className="access-field"><span>{t('类型')}</span><div className="link-type-switch">{(['assignment', 'fact'] as const).map(kind => <button key={kind} type="button" aria-pressed={form.kind === kind} onClick={() => setForm({ ...form, kind, mapping: { entity } })}>{t(kind === 'assignment' ? '分流来源' : '事实来源')}</button>)}</div>
        <small>{t(form.kind === 'assignment' ? '记录每个单元何时进入哪个实验的哪个变体（曝光表）' : '付费、对局、登录等事件或明细，用于计算指标')}</small></div>
      <div className="exp-inline"><label>{t('实体')}<select value={entity} onChange={event => {
        const mapping: Record<string, string> = { ...form.mapping, entity: event.target.value };
        delete mapping['unit:' + event.target.value];
        setForm({ ...form, mapping });
      }}>{entities.map(value => <option key={value.id} value={value.id}>{value.name}</option>)}</select></label>
      <button type="button" onClick={() => setManage(true)}>{t('管理实体')}</button>
      <button type="button" onClick={onConnect}>{t('接入数据')}</button></div>
      <label>{t('数据集')}<select value={form.dataset_id} onChange={event => setForm({ ...form, dataset_id: event.target.value, mapping: {} })}><option value="">{t('请选择')}</option>{datasets.map(item => <option key={item.id} value={item.id}>{item.name}{item.dynamic ? ` · ${t('动态')}` : ` · ${t('静态')}`}</option>)}</select>
        <small>{t('动态数据集在同一数据库时，计算下推到数据库执行；否则使用本地快照计算')}</small></label>
      {dataset && mappingFields[form.kind].map(([role, label]) => <label key={role}>{t(label)}<select value={form.mapping[role] || ''} onChange={event => setForm({ ...form, mapping: { ...form.mapping, [role]: event.target.value } })}><option value="">{t('请选择')}</option>{fieldChoices(role).map(field => <option key={field.name} value={field.name}>{field.display_name || field.name}</option>)}</select></label>)}
      {dataset && form.kind === 'assignment' && dimensions.length > 0 && <div className="access-field">
        <span>{t('曝光前已确定的分流维度')}</span>
        <small className="access-muted">{t('仅勾选曝光前已确定的字段，用于目标人群和切片。不要选择曝光后的付费、留存等结果。')}</small>
        <div className="exp-chips">{dimensions.map(field => <label className="exp-check" key={field.name}>
          <input type="checkbox" checked={selected.includes(field)} onChange={event => {
            const mapping: Record<string, string> = { ...form.mapping, dimensions: 'explicit' };
            selected.forEach(value => { mapping['dim:' + value.name] = value.name; });
            if (event.target.checked) mapping['dim:' + field.name] = field.name;
            else delete mapping['dim:' + field.name];
            setForm({ ...form, mapping });
          }} />{field.display_name || field.name}
        </label>)}</div>
      </div>}
      {dataset && form.kind === 'fact' && entities.filter(value => value.id !== entity).map(value => <label key={value.id}>{t('附加单元字段（{0}）', value.name)}
        <select value={form.mapping['unit:' + value.id] || ''} onChange={event => setForm({ ...form, mapping: { ...form.mapping, ['unit:' + value.id]: event.target.value } })}>
          <option value="">{t('无')}</option>{fieldChoices('unit').map(field => <option key={field.name} value={field.name}>{field.display_name || field.name}</option>)}
        </select></label>)}
      <label>{t('说明')}<textarea rows={2} maxLength={2000} value={form.description} onChange={event => setForm({ ...form, description: event.target.value })} /></label>
      <div className="source-actions"><button type="button" onClick={() => { setForm(null); setError(''); }}>{t('取消')}</button><button type="button" className="primary" disabled={!form.name.trim() || !form.dataset_id} onClick={() => void save()}>{busy ? t('处理中…') : t('保存')}</button></div>
    </fieldset></div>
    {error && <p role="alert" className="source-error">{error}</p>}
  </section>;
  return <section className="access-section">
    <header className="reports-heading"><h2>{t('数据来源')}</h2><button className="primary" onClick={() => { setForm({ name: '', kind: 'assignment', dataset_id: '', mapping: {}, description: '' }); setError(''); }}>{t('新建')}</button><button onClick={() => setManage(true)}>{t('管理实体')}</button><BatchBar selection={selection} selectable={ids} disabled={busy} onMessage={onMessage} actions={[deleteAction(removeMany, '确定删除所选的 {0} 个数据来源？')]} /></header>
    <p className="source-hint">{t('先建分流来源（曝光表）和事实来源（事件表），再在指标库中定义指标。')}</p>
    <div className="exp-toolbar">
      <input type="search" value={search} aria-label={t('搜索数据来源')} placeholder={t('搜索数据来源')} onChange={event => { setSearch(event.target.value); setPage(0); }} />
      <select aria-label={t('类型')} value={kind} onChange={event => { setKind(event.target.value); setPage(0); }}><option value="">{t('全部类型')}</option><option value="assignment">{t('分流来源')}</option><option value="fact">{t('事实来源')}</option></select>
      {(kind || search) && <button onClick={() => { setSearch(''); setKind(''); setPage(0); }}>{t('清除筛选')}</button>}
    </div>
    <div className="exp-scorecard"><table className="reports-table exp-table exp-sources-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={rows.map(item => item.id)} disabled={busy} />{t('名称')}</span></th><th>ID</th><th>{t('类型')}</th><th>{t('实体')}</th><th>{t('数据集')}</th><th>{t('字段映射')}</th><th>{t('引用')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {filtered.length ? rows.map(item => <tr key={item.id}>
        <td><span className="select-cell"><RowCheckbox selection={selection} id={item.id} label={item.name} disabled={busy} /><button className="report-name" disabled={busy} onClick={() => edit(item)}>{item.name}</button></span></td>
        <td className="report-id">{item.local_id}</td>
        <td>{t(item.kind === 'assignment' ? '分流来源' : '事实来源')}</td>
        <td>{entities.find(value => value.id === (item.mapping.entity || 'user'))?.name ?? '—'}</td>
        <td title={item.dataset_name || ''}>{item.dataset_name || t('数据集不存在')}{item.dataset_name && <span className="access-tag">{t(item.dynamic ? '动态' : '静态')}</span>}</td>
        <td>{Object.keys(item.mapping).filter(key => key !== 'entity' && key !== 'dimensions').map(key => item.mapping[key]).join(', ')}</td>
        <td title={[...item.references.metrics, ...item.references.experiments].join(', ')}>{item.references.metrics.length + item.references.experiments.length || '—'}</td>
        <td><div className="report-actions">
          <button disabled={busy} title={t('预览')} aria-label={t('预览')} onClick={() => void run(async () => setPreview({ name: item.name, data: await request<Preview>(`/experiment-sources/${item.id}/preview`) }))}><Icon name="view" /></button>
          <button disabled={busy || item.kind !== 'assignment'} onClick={() => void discover(item)} title={t('发现实验')} aria-label={t('发现实验')}><Icon name="search" /></button>
          <button disabled={busy} onClick={() => edit(item)} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button>
          <button className="report-delete" disabled={busy} onClick={() => void remove(item)} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button>
        </div></td>
      </tr>) : <tr><td colSpan={8} className="reports-empty">{t('暂无数据来源')}</td></tr>}
    </tbody></table></div>
    <Pagination page={page} total={filtered.length} onChange={setPage} disabled={busy} />
    {busy && <p className="source-hint" role="status"><span className="busy-spinner" />{t('处理中…')}</p>}
    {preview && <Modal label={t('预览')} onClose={() => setPreview(null)}>
      <h2>{preview.name}</h2><p>{t('共 {0} 行，无效时间 {1} 行', preview.data.count.toLocaleString(), preview.data.invalid.toLocaleString())}</p>
      <p>{preview.data.first?.replace('T', ' ') || '—'} – {preview.data.last?.replace('T', ' ') || '—'}</p>
      <div className="modal-actions"><button onClick={() => setPreview(null)}>{t('关闭')}</button></div>
    </Modal>}
    {discovered && <DiscoverDialog data={discovered} onClose={() => setDiscovered(null)} onUse={onUseExperiment ? item => { onUseExperiment(discovered.source.id, item); setDiscovered(null); } : undefined} />}
    {error && <p role="alert" className="source-error">{error}</p>}
  </section>;
}

function Entities({ items, onChange, onClose, onMessage }: { items: Entity[]; onChange: (items: Entity[]) => void; onClose: () => void; onMessage: (text: string) => void }) {
  const [draft, setDraft] = useState<Entity | null>(null), [busy, setBusy] = useState(false), [error, setError] = useState('');
  const [requested, setPage] = useState(0), page = pageOf(requested, items.length);
  const update = async (item: Entity, remove = false) => {
    if (remove && !await confirmAction(t('确定删除实体“{0}”？', item.name))) return;
    const url = '/experiment-sources/entities' + (item.id ? '/' + item.id : '');
    setBusy(true); setError('');
    try {
      if (remove) {
        await request(url, { method: 'DELETE' });
        onChange(items.filter(value => value.id !== item.id));
      } else {
        const saved = await send(url, item, item.id ? 'PUT' : 'POST') as Entity;
        onChange(item.id ? items.map(value => value.id === saved.id ? saved : value) : [...items, saved]);
        if (!item.id) setPage(Math.floor(items.length / 10));
        setDraft(null); onMessage(t('已保存'));
      }
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return <section className="access-section">
    <header className="reports-heading"><h2>{t('管理实体')}</h2>
      {!draft && <><button className="primary" disabled={busy} onClick={() => setDraft({ id: '', name: '', description: '', version: 1 })}>{t('新建')}</button><button disabled={busy} onClick={onClose}>{t('返回')}</button></>}
    </header>
    {draft ? <div className="settings-card access-form exp-form"><fieldset disabled={busy}>
      <label>{t('名称')}<input autoFocus maxLength={255} value={draft.name} onChange={event => setDraft({ ...draft, name: event.target.value })} /></label>
      <label>{t('说明')}<textarea rows={3} maxLength={2000} value={draft.description} onChange={event => setDraft({ ...draft, description: event.target.value })} /></label>
      <div className="source-actions"><button onClick={() => { setDraft(null); setError(''); }}>{t('取消')}</button><button className="primary" disabled={!draft.name.trim()} onClick={() => void update(draft)}>{t('保存')}</button></div>
    </fieldset></div> : <>
      <table className="reports-table exp-table"><thead><tr><th>{t('名称')}</th><th>{t('说明')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead>
      <tbody>{items.slice(page * 10, page * 10 + 10).map(item => <tr key={item.id}><td>{item.name}</td><td className="exp-wrap">{item.description || '—'}</td>
        <td><div className="report-actions">
          <button disabled={busy || item.id === 'user'} title={t('编辑')} aria-label={t('编辑')} onClick={() => { setDraft(item); setError(''); }}><Icon name="edit" /></button>
          <button className="report-delete" disabled={busy || item.id === 'user'} title={t('删除')} aria-label={t('删除')} onClick={() => void update(item, true)}><Icon name="delete" /></button>
        </div></td></tr>)}</tbody></table>
      <Pagination page={page} total={items.length} onChange={setPage} disabled={busy} />
    </>}
    {error && <p role="alert" className="source-error">{error}</p>}
  </section>;
}

export function DiscoverDialog({ data, onClose, onUse }: { data: { source: SourceItem; items: Discovered[]; engine: string }; onClose: () => void; onUse?: (item: Discovered) => void }) {
  const [requestedPage, setPage] = useState(0);
  const page = pageOf(requestedPage, data.items.length), rows = data.items.slice(page * 10, page * 10 + 10);
  return <Modal label={t('发现实验')} onClose={onClose}>
    <h2>{t('发现实验')} · {data.source.name} · {t('最近 30 天')}</h2>
    <p className="source-hint">{t(data.engine === 'duckdb' ? '使用本地快照统计' : '在数据库中统计')}</p>
    <table className="reports-table exp-table"><thead><tr><th>{t('实验 key')}</th><th>{t('变体（单元数）')}</th><th>{t('最早曝光')}</th><th>{t('最近曝光')}</th>{onUse && <th><span className="report-actions-heading">{t('操作')}</span></th>}</tr></thead><tbody>
      {data.items.length ? rows.map(item => <tr key={item.key}><td className="allow-select">{item.key}</td><td>{item.variants.map(variant => `${variant.key} (${variant.units.toLocaleString()})`).join(', ')}</td><td>{item.first_seen?.slice(0, 16) || '—'}</td><td>{item.last_seen?.slice(0, 16) || '—'}</td>
        {onUse && <td><div className="report-actions"><button onClick={() => onUse(item)} title={t('使用')} aria-label={t('使用')}><Icon name="add" /></button></div></td>}</tr>) : <tr><td colSpan={onUse ? 5 : 4} className="reports-empty">{t('没有找到实验')}</td></tr>}
    </tbody></table>
    <Pagination page={page} total={data.items.length} onChange={setPage} />
    <div className="modal-actions"><button onClick={onClose}>{t('关闭')}</button></div>
  </Modal>;
}
