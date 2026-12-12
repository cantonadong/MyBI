import { useEffect, useState } from 'react';
import { t, useLanguage } from '../i18n';
import { Pagination } from '../Pagination';
import { confirmAction } from '../confirmAction';
import { type ExperimentItem, pageOf, request, send, statusLabels } from './common';

type Rule = { id: string; key: string; start: number; end: number; targeting: Record<string, string[]>; active: boolean };
type Spec = { layers: { name: string; rules: Rule[] }[]; holdout: number; public: boolean; version: number; revision: string };
const endpoint = '/experiments/assignment-spec';

export function AssignmentPage({ onMessage }: { onMessage: (s: string) => void }) {
  useLanguage();
  const [query, setQuery] = useState(''), [active, setActive] = useState(''), [layerFilter, setLayerFilter] = useState('');
  const [spec, setSpec] = useState<Spec>();
  const [items, setItems] = useState<ExperimentItem[]>([]);
  const [id, setId] = useState(''), [layer, setLayer] = useState(''), [unit, setUnit] = useState('');
  const [start, setStart] = useState(0), [end, setEnd] = useState(10000), [holdout, setHoldout] = useState(0);
  const [filters, setFilters] = useState(''), [attrs, setAttrs] = useState(''), [result, setResult] = useState('');
  const [error, setError] = useState(''), [busy, setBusy] = useState(false), [page, setPage] = useState(0);
  useEffect(() => {
    Promise.all([request<Spec>(endpoint), request<ExperimentItem[]>('/experiments')]).then(([data, experiments]) => {
      setSpec(data); setItems(experiments); setHoldout(data.holdout / 100); setLayer(data.layers[0]?.name || '');
    }).catch(e => setError(e.message));
  }, []);
  if (!spec) return <p role="status">{error || t('加载中…')}</p>;
  const rules = spec.layers.flatMap(l => l.rules.map(r => ({ ...r, layer: l.name })));
  const current = rules.find(r => r.id === id);
  const byId = new Map(items.map(item => [item.id, item]));
  const search = query.trim().toLowerCase();
  const matches = rules.filter(rule => (!active || rule.active === (active === 'yes')) && (!layerFilter || layerFilter === rule.layer)
    && (!search || [rule.key, byId.get(rule.id)?.name || '', rule.layer].some(text => text.toLowerCase().includes(search))));
  const index = pageOf(page, matches.length);
  const collision = rules.find(rule => rule.layer === layer.trim() && start < rule.end && end > rule.start);
  const validRange = Number.isInteger(start) && Number.isInteger(end) && start >= 0 && start < end && end <= 10000;
  const validHoldout = holdout >= 0 && holdout <= 100 && Math.abs(holdout * 100 - Math.round(holdout * 100)) < 1e-8;
  const select = (value: string) => {
    const rule = rules.find(r => r.id === value);
    setId(value); setLayer(rule?.layer || layer); setStart(rule?.end ?? 0); setEnd(10000);
    setFilters(rule ? Object.entries(rule.targeting).map(([k,v]) => k + '=' + v.join(',')).join('\n') : '');
    setResult('');
  };
  const save = async (allocate: boolean, publish?: boolean) => {
    setError('');
    const targeting: Record<string, string[]> = Object.create(null);
    if (allocate) {
      for (const line of filters.split('\n').filter(s => s.trim())) {
        const [key, values, extra] = line.split('=');
        if (!key.trim() || !values?.trim() || extra !== undefined || targeting[key.trim()]) return setError(t('请检查定向属性和值'));
        targeting[key.trim()] = values.split(',').map(v => v.trim());
      }
      if (!await confirmAction(t('保存后只能连续放量，全局保留组和已分配的桶将锁定。确定保存？'))) return;
    }
    setBusy(true);
    try {
      const data = await send(endpoint, { version: spec.version, ...(publish == null ? { holdout: Math.round(holdout * 100) } : { public: publish }),
        ...(allocate ? { experiment_id: id, layer, start, end, targeting } : {}) }) as Spec;
      setSpec(data); setResult(''); if (allocate) { select(''); setPage(0); setQuery(''); setLayerFilter(layer.trim()); setActive(''); }
      onMessage(t('已保存'));
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  const preview = async () => {
    setBusy(true); setResult(''); setError('');
    try {
      const args = new URLSearchParams({ layer, unit, attrs: attrs.trim() || '{}' });
      const match = await request<{ experiment: string; variant: string }>('/experiments/assign?' + args);
      setResult(match.variant ? match.experiment + ' · ' + match.variant : t('未命中运行中的实验'));
    } catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  };
  return <section className="access-section exp-allocation">
    <header className="reports-heading"><h2>{t('分流')}</h2><span className="access-muted">v{spec.version}</span>
      <a className="report-name" href={'/api' + endpoint} download="MyBI-assignment.json">{t('导出分流规范')}</a></header>
    {error && <p role="alert" className="source-error">{error}</p>}
    <div className="exp-toolbar">
      <input type="search" value={query} aria-label={t('搜索实验或互斥层')} placeholder={t('搜索实验或互斥层')} onChange={event => { setQuery(event.target.value); setPage(0); }} />
      <select aria-label={t('互斥层')} value={layerFilter} onChange={event => { setLayerFilter(event.target.value); setPage(0); }}>
        <option value="">{t('全部互斥层')}</option>{spec.layers.map(entry => <option key={entry.name}>{entry.name}</option>)}
      </select>
      <select aria-label={t('状态')} value={active} onChange={event => { setActive(event.target.value); setPage(0); }}>
        <option value="">{t('全部状态')}</option><option value="yes">{t('分流中')}</option><option value="no">{t('未分流')}</option>
      </select>
      {(active || layerFilter || query) && <button onClick={() => { setActive(''); setLayerFilter(''); setQuery(''); setPage(0); }}>{t('清除筛选')}</button>}
    </div>
    <div className="exp-scorecard"><table className="reports-table exp-table exp-sources-table"><thead><tr>{['互斥层','实验','桶段','定向','状态','操作'].map(k => <th key={k}>{t(k)}</th>)}</tr></thead>
      <tbody>{matches.length ? matches.slice(index * 10, index * 10 + 10).map(rule => {
        const item = byId.get(rule.id);
        return <tr key={rule.id}><td>{rule.layer}</td><td>{item?.name || rule.key}</td><td>[{rule.start}, {rule.end})</td>
          <td className="exp-wrap">{Object.entries(rule.targeting).map(([k,v]) => k + '=' + v.join(',')).join(' · ') || '—'}</td>
          <td>{rule.active ? t('分流中') : item ? t(statusLabels[item.status]) : '—'}</td>
          <td><div className="report-actions"><button disabled={busy || !item || !['draft','running'].includes(item.status) || rule.end === 10000} onClick={() => select(rule.id)}>{t('放量')}</button></div></td></tr>;
      }) : <tr><td colSpan={6} className="reports-empty">{t(rules.length ? '没有符合条件的分流规则' : '暂无分流规则。仅分析已有曝光数据时，无需配置。')}</td></tr>}</tbody></table></div>
    <Pagination page={index} total={matches.length} onChange={setPage} disabled={busy} />
    <fieldset className="exp-cards" disabled={busy}>
      <div className="settings-card access-form exp-form"><h3>{t('全局设置')}</h3><div className="exp-inline">
        <label>{t('全局保留组 (%)')}<input type="number" min={0} max={100} step={0.01} disabled={!!rules.length} value={holdout} onChange={e => setHoldout(+e.target.value)} /></label>
        <button disabled={!validHoldout || !!rules.length || holdout === spec.holdout / 100} onClick={() => void save(false)}>{t('保存')}</button>
        <label className="exp-check"><input type="checkbox" checked={spec.public} onChange={e => void save(false, e.target.checked)} />{t('在只读服务开放 /assign')}</label>
      </div></div>
      <div className="settings-card access-form exp-form"><h3>{t('分流规则')}</h3>
        <div className="exp-inline"><label>{t('实验')}<select value={id} onChange={e => select(e.target.value)}><option value="">—</option>
          {items.filter(i => ['running','draft'].includes(i.status)).map(i => <option key={i.id} value={i.id}>{i.name} · {i.key}</option>)}</select></label>
          <label>{t('互斥层')}<input list="layers" value={layer} disabled={!!current} onChange={e => {setLayer(e.target.value);setResult('');}} /></label>
          <datalist id="layers">{spec.layers.map(l => <option key={l.name} value={l.name} />)}</datalist>
          <label>{t('起始桶（含）')}<input type="number" min={0} max={9999} disabled={!!current} value={start} onChange={e => setStart(+e.target.value)} /></label>
          <label>{t('结束桶（不含）')}<input type="number" min={1} max={10000} value={end} onChange={e => setEnd(+e.target.value)} /></label></div>
        <label>{t('定向（可选，每行一个曝光字段）')}<textarea disabled={!!current} rows={2} value={filters} onChange={e => setFilters(e.target.value)} placeholder={'country=NZ,AU\nplatform=iOS'} /></label>
        {id && layer.trim() && validRange && (collision
          ? <p role="alert" className="source-error">{t('桶段与“{0}”重叠，已占用 [{1}, {2})。', byId.get(collision.id)?.name || collision.key, collision.start, collision.end)}</p>
          : <p className="source-hint">{t('本次新增 {0} 个桶，占该层流量的 {1}%。', end - start, (end - start) / 100)}</p>)}
        <div className="source-actions"><button className="primary" disabled={!id || !layer.trim() || !validRange || !!collision || !validHoldout} onClick={() => void save(true)}>{t(current ? '放量' : '保存分流规则')}</button></div>
      </div>
      <div className="settings-card access-form exp-form"><h3>{t('查询分流')}</h3><div className="exp-inline">
        <label>{t('互斥层')}<select value={layer} onChange={e => {select('');setLayer(e.target.value);}}><option value="">—</option>{spec.layers.map(l => <option key={l.name}>{l.name}</option>)}</select></label>
        <label>{t('单元 ID')}<input value={unit} onChange={e => {setUnit(e.target.value);setResult('');}} /></label>
        <label>{t('属性（JSON）')}<input value={attrs} placeholder='{"country":"NZ"}' onChange={e => {setAttrs(e.target.value);setResult('');}} /></label>
        <button disabled={!unit || !layer} onClick={() => void preview()}>{t('查询')}</button></div>
        {result && <output>{result}</output>}
      </div>
    </fieldset>
  </section>;
}
