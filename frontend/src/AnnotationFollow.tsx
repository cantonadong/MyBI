import { useEffect, useState } from 'react';
import { api, json } from './dashboard';
import type { AnnotationLink, Dataset } from './dashboard';
import { t } from './i18n';

// A canvas filter field on the current tab that an annotation dataset can follow.
export type FollowTarget = { filterId: string; field: string; label: string; dataset: Dataset };

// Value lists shared by every follow picker on the same dataset field (one query for many annotation labels).
const valueLists = new Map<string, Promise<string[]>>();
function fieldValues(dataset: Dataset, field: string) {
  const key = [dataset.id, dataset.snapshot_id, field].join('\n');
  if (!valueLists.has(key)) {
    valueLists.set(key, api(`/datasets/${dataset.id}/view-query`, json({ snapshot_id: dataset.snapshot_id, fields: [field], filters: [], distinct: true, chart_type: 'filter', limit: 10000 }))
      .then(result => result.rows.map((row: Record<string, unknown>) => String(row[field] ?? 'NULL')))
      .catch(error => { valueLists.delete(key); throw error; }));
  }
  return valueLists.get(key)!;
}

// Annotation follows canvas filter values: shown while the filter selects any of the linked values (or selects nothing).
export function AnnotationFollow({ targets, value, onChange }: { targets: FollowTarget[]; value?: AnnotationLink; onChange: (value?: AnnotationLink) => void }) {
  const target = value && targets.find(item => item.filterId === value.filterId && item.field === value.field);
  const [options, setOptions] = useState<string[]>([]), [error, setError] = useState('');
  useEffect(() => {
    setOptions([]); setError('');
    if (!target) return;
    let active = true;
    fieldValues(target.dataset, target.field)
      .then(values => { if (active) setOptions(values); })
      .catch(error => { if (active) setError(error.message); });
    return () => { active = false; };
  }, [target?.dataset.id, target?.dataset.snapshot_id, target?.field]);
  if (!targets.length) return null;
  const values = value?.values ?? [];
  return <div className="annotation-follow">
    <label>{t('跟随筛选器')}<select value={target ? `${target.filterId}\n${target.field}` : ''} onChange={event => { const [filterId, field] = event.target.value.split('\n'); onChange(filterId ? { filterId, field, values: [] } : undefined); }}>
      <option value="">{t('不跟随')}</option>
      {targets.map(item => <option key={`${item.filterId}\n${item.field}`} value={`${item.filterId}\n${item.field}`}>{item.label}</option>)}
    </select></label>
    {target && <div className="annotation-follow-values">{options.map(option => <label key={option}><input type="checkbox" checked={values.includes(option)} onChange={event => onChange({ ...value!, values: event.target.checked ? [...values, option] : values.filter(item => item !== option) })} />{option}</label>)}</div>}
    {error && <small className="source-error">{error}</small>}
  </div>;
}
