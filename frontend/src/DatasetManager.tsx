import { DerivedMetric } from './DerivedMetric';
import { formatUpdatedAt } from './dateTime';
import { useEffect, useRef, useState } from 'react';
import { api, Dataset } from './dashboard';
import { t, useLanguage } from './i18n';
import { executionError, queryDuration } from './DynamicSource';
import { Pagination } from './Pagination';
import { Icon } from './Icon';
import { BatchBar, PageCheckbox, RowCheckbox, deleteAction, runEach, useSelection } from './BatchSelection';

type ManagedFile = { name: string; bytes: number; date?: string; duration_seconds?: number };

function DatasetDetails({ dataset, onClose }: { dataset: Dataset; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [files, setFiles] = useState<ManagedFile[]>([]), [error, setError] = useState(''), [busy, setBusy] = useState(false);
  const [filePage, setFilePage] = useState(0);
  const [pendingFile, setPendingFile] = useState<ManagedFile | null>(null);
  const page = Math.min(filePage, Math.max(0, Math.ceil(files.length / 10) - 1));
  const reload = () => api(`/datasets/${dataset.id}/files`).then(value => setFiles(value.files)).catch(error => setError(error.message));
  useEffect(() => { dialog.current?.showModal(); void reload(); }, [dataset.id]);
  const removeCache = async (file: ManagedFile) => {
    setBusy(true); setError('');
    try { await api(`/datasets/${dataset.id}/cache/${file.date}`, { method: 'DELETE' }); setPendingFile(null); await reload(); }
    catch (error) { setError((error as Error).message); }
    finally { setBusy(false); }
  };
  return <dialog ref={dialog} className="dataset-details" aria-label={t('数据集管理')} onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}><div className="modal-head"><h2>{dataset.name}</h2><button disabled={busy} onClick={onClose}>{t('关闭')}</button></div><div className="dataset-details-body">
    <h3>{t('物理文件')}</h3><p className="source-hint">{`datasets/${dataset.id}/`}</p>
    {error && <p role="alert" className="source-error">{error}</p>}
    <div className="source-result-scroll"><table className="managed-files"><thead><tr><th>{t('文件名')}</th><th>{t('大小')}</th><th>{t('查询耗时')}</th><th>{t('操作')}</th></tr></thead><tbody>{files.slice(page * 10, (page + 1) * 10).map(file => <tr key={file.name}><td>{file.name}</td><td>{(file.bytes / 1024).toFixed(1)} KB</td><td>{queryDuration(file.duration_seconds)}</td><td>{file.date && file.name.endsWith('.parquet') && <button disabled={busy} onClick={() => setPendingFile(file)}>{t('删除缓存')}</button>}</td></tr>)}</tbody></table></div><Pagination page={page} total={files.length} onChange={setFilePage} disabled={busy} />
    {pendingFile && <div className="cache-confirmation"><p>{t('确定删除缓存文件“{0}”？历史快照和报表不受影响。', pendingFile.name)}</p><div className="modal-actions"><button disabled={busy} onClick={() => setPendingFile(null)}>{t('取消')}</button><button className="primary" disabled={busy} onClick={() => void removeCache(pendingFile)}>{t('确认')}</button></div></div>}
  </div></dialog>;
}

type Reference = { kind?: 'derived'; report_id: string; report_name: string; chart_id?: string; chart_title: string };

function DatasetReferences({ dataset, deleting, onDeleted, onClose }: { dataset: Dataset; deleting: boolean; onDeleted: (id: string) => void; onClose: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [references, setReferences] = useState<Reference[]>([]), [page, setPage] = useState(0), [loading, setLoading] = useState(true), [busy, setBusy] = useState(false), [error, setError] = useState('');
  useEffect(() => {
    dialog.current?.showModal();
    let active = true;
    api(`/datasets/${dataset.id}/references`).then(value => { if (active) setReferences(value); }).catch(error => { if (active) setError(error.message); }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [dataset.id]);
  const linked = references.some(ref => ref.kind === 'derived');
  const remove = async () => {
    setBusy(true); setError('');
    try { await api(`/datasets/${dataset.id}?confirm_references=true`, { method: 'DELETE' }); onDeleted(dataset.id); onClose(); }
    catch (error) { setError((error as Error).message); }
    finally { setBusy(false); }
  };
  return <dialog ref={dialog} className="dataset-details report-confirmation" aria-label={t(deleting ? '删除数据集' : '查看引用')} onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <div className="modal-head"><h2>{t(deleting ? '删除数据集' : '查看引用')} · {dataset.name}</h2><button disabled={busy} onClick={onClose}>{t('关闭')}</button></div>
    <div className="dataset-details-body">{deleting && <p>{t('确定删除数据集“{0}”及其物理文件？此操作无法撤销。', dataset.name)}</p>}
      {loading ? <p>{t('加载中…')}</p> : <>{references.length > 0 ? <>{linked ? <p className="source-error">{t('数据集正在被衍生指标使用，请先解除引用')}</p> : deleting && <p>{t('以下报表仍在引用此数据集，删除后相关图表可能无法加载数据。')}</p>}<div className="source-result-scroll"><table><thead><tr><th>{t(linked ? '名称' : '报表')}</th><th>{t(linked ? '类型' : '图表标题')}</th></tr></thead><tbody>{references.slice(page * 10, (page + 1) * 10).map((value, index) => <tr key={`${value.report_id}-${value.chart_id}-${index}`}><td>{value.report_name}</td><td>{linked ? t(value.kind === 'derived' ? '衍生指标' : '报表') + ' · ' : ''}{value.chart_title || '—'}</td></tr>)}</tbody></table></div><Pagination page={page} total={references.length} onChange={setPage} disabled={busy} /></> : !error && <p>{t('暂无引用')}</p>}</>}
      {error && <p role="alert" className="source-error">{error}</p>}
      {deleting && <div className="modal-actions"><button disabled={busy} onClick={onClose}>{t('取消')}</button><button className="primary" disabled={loading || busy || linked || !!error} onClick={() => void remove()}>{t(busy ? '处理中…' : '确认')}</button></div>}
    </div>
  </dialog>;
}

export function DatasetManager({ datasets, onSaved, onDeleted, onConnect, onView, onEdit, onMessage }: { onSaved: (value: Dataset) => void; onEdit: (value: Dataset) => void; onMessage: (text: string) => void; onView: (value: Dataset) => void; datasets: Dataset[]; onDeleted: (id: string) => void; onConnect: () => void }) {
  useLanguage();
  const [derived, setDerived] = useState<Dataset | 'new'>();
  const byId = new Map(datasets.map(d => [d.id, d]));
  const stale = ({ derived }: Dataset) => derived && [derived.a.id, derived.b.id].some(id => {
    const source = byId.get(id);
    return !source || source.version !== derived.versions?.[id] || !derived.snapshots || source.snapshot_id !== derived.snapshots[id];
  });
  const [selected, setSelected] = useState('');
  const [requestedPage, setPage] = useState(0), [action, setAction] = useState<{ dataset: Dataset; deleting: boolean } | null>(null);
  const ordered = [...datasets].sort((a, b) => new Date(b.updated_at || b.data_as_of || 0).getTime() - new Date(a.updated_at || a.data_as_of || 0).getTime());
  const page = Math.min(requestedPage, Math.max(0, Math.ceil(datasets.length / 10) - 1));
  const dataset = datasets.find(value => value.id === selected);
  const rows = ordered.slice(page * 10, (page + 1) * 10), ids = ordered.map(value => value.id);
  const selection = useSelection(ids);
  const removeMany = (values: string[]) => runEach(values, async value => { await api(`/datasets/${value}?confirm_references=true`, { method: 'DELETE' }); onDeleted(value); }).then(() => undefined);
  const copyId = async (id: string) => {
    try { await navigator.clipboard.writeText(id); onMessage(t('ID 已复制')); }
    catch { onMessage(t('复制 ID 失败')); }
  };
  return <main className="reports-page dataset-management"><header className="reports-heading"><h2>{t('数据集')}</h2><button className="primary" onClick={onConnect}>{t("接入数据")}</button>
      <button onClick={() => setDerived('new')}>{t('衍生指标')}</button>
      <BatchBar selection={selection} selectable={ids} onMessage={onMessage} actions={[deleteAction(removeMany, '确定删除所选的 {0} 个数据集及其物理文件？仍在引用它们的报表图表可能无法加载数据，此操作无法撤销。')]} /></header>
    <table className="reports-table datasets-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={rows.map(value => value.id)} />{t('名称')}</span></th><th>ID</th><th>{t('类型')}</th><th>{t('更新时间')}</th><th>{t('Owner')}</th><th>{t('状态')}</th><th><span className="report-actions-heading">{t('\u64cd\u4f5c')}</span></th></tr></thead><tbody>{datasets.length ? rows.map(value => <tr key={value.id}><td><span className="select-cell"><RowCheckbox selection={selection} id={value.id} label={value.name} /><button className="report-name" onClick={() => onView(value)}>{value.name}</button></span></td><td className="report-id">{value.local_id ?? '—'}</td><td>{t(value.derived ? '衍生指标' : value.baseline_values ? '静态基准' : value.dynamic ? '动态' : '静态')}</td><td title={formatUpdatedAt(value.updated_at)}>{formatUpdatedAt(value.updated_at)}</td><td>{value.owner || '—'}</td><td title={value.dynamic?.last_error ? executionError(value.dynamic.last_error) : undefined} className={value.dynamic?.last_error ? 'source-error' : undefined}>{t(stale(value) ? '待重算' : value.dynamic?.refreshing ? '刷新中…' : value.dynamic?.last_error ? '失败' : '正常')}</td><td><div className="report-actions"><button onClick={() => void copyId(String(value.local_id ?? value.id))} title={t('\u590d\u5236 ID')} aria-label={t('\u590d\u5236 ID')}><Icon name="copy" /></button><button onClick={() => onView(value)} title={t('查看')} aria-label={t('查看')}><Icon name="view" /></button><button onClick={() => value.derived ? setDerived(value) : onEdit(value)} title={t('管理')} aria-label={t('管理')}><Icon name="edit" /></button><button onClick={() => setSelected(value.id)} title={t('物理文件')} aria-label={t('物理文件')}><Icon name="folder" /></button><button onClick={() => setAction({ dataset: value, deleting: false })} title={t('查看引用')} aria-label={t('查看引用')}><Icon name="view" /></button><button className="report-delete" onClick={() => setAction({ dataset: value, deleting: true })} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button></div></td></tr>) : <tr><td colSpan={7} className="reports-empty">{t('暂无数据集')}</td></tr>}</tbody></table><Pagination page={page} total={datasets.length} onChange={setPage} />

    {derived && <DerivedMetric datasets={datasets} target={derived === 'new' ? undefined : derived} close={() => setDerived(undefined)}
      saved={value => { onSaved(value); setPage(0); setDerived(undefined); onMessage(t('衍生指标已保存')); }} />}
    {dataset && <DatasetDetails dataset={dataset} onClose={() => setSelected('')} />}
    {action && <DatasetReferences dataset={action.dataset} deleting={action.deleting} onDeleted={onDeleted} onClose={() => setAction(null)} />}
  </main>;
}
