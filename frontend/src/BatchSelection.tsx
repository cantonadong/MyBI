// Shared batch selection for list pages: row checkboxes in the name column, a page checkbox in its header, and the
// batch actions shown in the page header right after the title. The selection is kept across pages, and
// "选择全部" selects every row of the list, not only the current page.
import { useEffect, useRef, useState } from 'react';
import { t } from './i18n';
import { Icon } from './Icon';
import { confirmAction } from './confirmAction';

export type Selection = { chosen: string[]; has: (id: string) => boolean; toggle: (id: string) => void; setMany: (ids: string[], checked: boolean) => void; clear: () => void };

// selectable: ids that can be chosen (the whole list, every page); ids no longer listed drop out of the selection.
export function useSelection(selectable: string[]): Selection {
  const [selected, setSelected] = useState<string[]>([]);
  const allowed = new Set(selectable);
  const chosen = selected.filter(id => allowed.has(id));
  return {
    chosen,
    has: id => chosen.includes(id),
    toggle: id => setSelected(previous => previous.includes(id) ? previous.filter(value => value !== id) : [...previous, id]),
    setMany: (ids, checked) => setSelected(previous => checked ? [...previous, ...ids.filter(id => !previous.includes(id))] : previous.filter(id => !ids.includes(id))),
    clear: () => setSelected([]),
  };
}

// Header checkbox: selects or clears the selectable rows of the current page.
export function PageCheckbox({ selection, pageIds, disabled }: { selection: Selection; pageIds: string[]; disabled?: boolean }) {
  const box = useRef<HTMLInputElement>(null);
  const count = pageIds.filter(selection.has).length;
  useEffect(() => { if (box.current) box.current.indeterminate = count > 0 && count < pageIds.length; }, [count, pageIds.length]);
  return <input ref={box} type="checkbox" className="row-select" aria-label={t('选择本页')} title={t('选择本页')} disabled={disabled || !pageIds.length}
    checked={pageIds.length > 0 && count === pageIds.length} onChange={event => selection.setMany(pageIds, event.target.checked)} />;
}

export function RowCheckbox({ selection, id, label, disabled }: { selection: Selection; id: string; label: string; disabled?: boolean }) {
  return <input type="checkbox" className="row-select" aria-label={t('选择 {0}', label)} disabled={disabled} checked={selection.has(id)} onChange={() => selection.toggle(id)} />;
}

export type BatchAction = { key: string; label: string; icon: string; danger?: boolean; confirm?: (count: number) => string; run: (ids: string[]) => Promise<void> };

// Runs one request per selected row; rows that fail stay selected and the first error is reported.
export async function runEach(ids: string[], work: (id: string) => Promise<void>): Promise<string[]> {
  const failed: string[] = [];
  let first: unknown;
  for (const id of ids) {
    try { await work(id); } catch (error) { failed.push(id); first ??= error; }
  }
  if (failed.length) throw Object.assign(new Error(t('{0} 项操作失败：{1}', failed.length, (first as Error).message)), { failed });
  return ids;
}

// Header part: shows nothing until a row is selected, then the count, select-all-pages, clear and the batch actions.
export function BatchBar({ selection, selectable, actions, disabled, onMessage }: { selection: Selection; selectable: string[]; actions: BatchAction[]; disabled?: boolean; onMessage: (text: string) => void }) {
  const [busy, setBusy] = useState('');
  const count = selection.chosen.length;
  if (!count) return null;
  const perform = async (action: BatchAction) => {
    if (action.confirm && !await confirmAction(action.confirm(count))) return;
    const ids = selection.chosen;
    setBusy(action.key);
    try { await action.run(ids); selection.setMany(ids, false); onMessage(t('已完成 {0} 项', ids.length)); }
    catch (error) {
      const failed: string[] = (error as { failed?: string[] }).failed ?? ids;
      selection.setMany(ids.filter(id => !failed.includes(id)), false);
      onMessage((error as Error).message);
    } finally { setBusy(''); }
  };
  return <div className="batch-bar" role="toolbar" aria-label={t('批量操作')}>
    <span>{t('已选 {0} 项', count)}</span>
    {count < selectable.length && <button className="batch-link" disabled={disabled || !!busy} onClick={() => selection.setMany(selectable, true)}>{t('选择全部 {0} 项', selectable.length)}</button>}
    <button className="batch-link" disabled={!!busy} onClick={selection.clear}>{t('清除选择')}</button>
    {actions.map(action => <button key={action.key} className={action.danger ? 'report-delete' : undefined} disabled={disabled || !!busy} onClick={() => void perform(action)}>
      {busy === action.key ? <span className="busy-spinner" /> : <Icon name={action.icon} />}{busy === action.key ? t('处理中…') : action.label}
    </button>)}
  </div>;
}

export const deleteAction = (run: (ids: string[]) => Promise<void>, message = '确定删除所选的 {0} 项？此操作无法撤销。'): BatchAction =>
  ({ key: 'delete', label: t('删除'), icon: 'delete', danger: true, confirm: count => t(message, count), run });
