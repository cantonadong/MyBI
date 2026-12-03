import { formatUpdatedAt } from './dateTime';
import { SavedReport } from './dashboard';
import { t, useLanguage } from './i18n';
import { Icon } from './Icon';
import { useRef, useState } from 'react';
import { Pagination } from './Pagination';
import { BatchBar, PageCheckbox, RowCheckbox, deleteAction, useSelection } from './BatchSelection';

export function ReportsPage({ reports, drafts, busy, onEdit, onPermission, onShare, onPublish, onView, onRestore, onDelete, onCopy, onExport, onExportSql, onImport, onNew, onBatchDelete, onBatchPublish, onBatchUnpublish, onMessage }: { onExport: (id: string) => void; onExportSql: (id: string) => void; onImport: (file: File) => void; reports: SavedReport[]; drafts: string[]; busy: boolean; onEdit: (id: string) => void; onPermission: (id: string) => void; onCopy: (id: string) => void; onShare: (id: string) => void; onPublish: (id: string) => void; onView: (id: string) => void; onRestore: (id: string) => void; onDelete: (report: SavedReport) => void; onNew: () => void; onBatchDelete: (ids: string[]) => Promise<void>; onBatchPublish: (ids: string[]) => Promise<void>; onBatchUnpublish: (ids: string[]) => Promise<void>; onMessage: (text: string) => void }) {
  const { locale } = useLanguage();
  const [requestedPage, setPage] = useState(0);
  const fileInput = useRef<HTMLInputElement>(null);
  const page = Math.min(requestedPage, Math.max(0, Math.ceil(reports.length / 10) - 1));
  const rows = reports.slice(page * 10, (page + 1) * 10);
  const ids = reports.map(report => report.id);
  const selection = useSelection(ids);
  return <main className="reports-page" aria-label={t('报表')}>
    <header className="reports-heading reports-list-heading"><h2>{t('报表')}</h2><button className="report-import" disabled={busy} onClick={() => fileInput.current?.click()}><Icon name="upload" />{t('导入')}</button><input ref={fileInput} type="file" accept=".zip,application/zip" hidden onChange={event => { const file = event.target.files?.[0]; event.target.value = ''; if (file) onImport(file); }} /><button className="primary" disabled={busy} onClick={onNew}>{t('新建报表')}</button>
      <BatchBar selection={selection} selectable={ids} disabled={busy} onMessage={onMessage} actions={[
        { key: 'publish', label: t('发布'), icon: 'publish', confirm: count => t('确定发布所选的 {0} 个报表？', count), run: onBatchPublish },
        { key: 'unpublish', label: t('取消发布'), icon: 'unpublish', confirm: count => t('确定取消发布所选的 {0} 个报表？查看链接和 Portal 中将不再显示。', count), run: onBatchUnpublish },
        deleteAction(onBatchDelete, '确定删除所选的 {0} 个报表？此操作无法撤销。'),
      ]} /></header>
    <table className="reports-table reports-list-table"><thead><tr><th><span className="select-cell"><PageCheckbox selection={selection} pageIds={rows.map(report => report.id)} disabled={busy} />{t('名称')}</span></th><th>ID</th><th>{t('页面')}</th><th>{t('更新时间')}</th><th>{t('Owner')}</th><th>{t('状态')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {reports.length ? rows.map(report => <tr key={report.id}><td><span className="select-cell"><RowCheckbox selection={selection} id={report.id} label={report.name} disabled={busy} /><button className="report-name" disabled={busy} onClick={() => onEdit(report.id)}>{report.name}</button></span></td><td className="report-id">{report.local_id ?? '—'}</td><td>{report.pages ?? 1}</td><td title={formatUpdatedAt(report.updated_at)}>{formatUpdatedAt(report.updated_at, locale)}</td><td>{report.owner || '—'}</td><td>{drafts.includes(report.id) ? <a href={'/reports/' + encodeURIComponent(report.id) + '?draft=1'} onClick={event => { event.preventDefault(); if (!busy) onRestore(report.id); }} aria-disabled={busy}>{t('有未保存内容')}</a> : t(report.published ? '已发布' : '未发布')}</td><td>
        <div className="report-actions"><button disabled={busy || !report.published} onClick={() => onShare(report.id)} title={t('复制链接')} aria-label={t('复制链接')}><Icon name="link" /></button><button disabled={busy} onClick={() => onPublish(report.id)} title={t('发布')} aria-label={t('发布')}><Icon name="publish" /></button><button disabled={busy} onClick={() => onView(report.id)} title={t('查看')} aria-label={t('查看')}><Icon name="view" /></button><button disabled={busy} onClick={() => onEdit(report.id)} title={t('编辑')} aria-label={t('编辑')}><Icon name="edit" /></button><button disabled={busy} onClick={() => onPermission(report.id)} title={t('权限')} aria-label={t('权限')}><Icon name="permissions" /></button><button disabled={busy} onClick={() => onExport(report.id)} title={t('导出')} aria-label={t('导出')}><Icon name="download" /></button><button disabled={busy} onClick={() => onExportSql(report.id)} title={t('导出 SQL')} aria-label={t('导出 SQL')}><Icon name="sql" /></button><button disabled={busy} onClick={() => onCopy(report.id)} title={t('复制')} aria-label={t('复制')}><Icon name="copy" /></button><button className="report-delete" disabled={busy} onClick={() => onDelete(report)} title={t('删除')} aria-label={t('删除')}><Icon name="delete" /></button></div>
      </td></tr>) : <tr><td colSpan={7} className="reports-empty">{t('暂无已保存的报表')}</td></tr>}
    </tbody></table>
    <Pagination page={page} total={reports.length} onChange={setPage} disabled={busy} />
  </main>;
}
