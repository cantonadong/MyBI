import { useState } from 'react';
import { api, json, type Dataset } from './dashboard';
import { Modal } from './experiments/Modal';
import { t } from './i18n';

type Input = { id: string; field: string; dimensions: string[]; aggregation: string };
export type Derived = { a: Input; b: Input; metric: string; formula: string; versions?: Record<string, number>; snapshots?: Record<string, string> };
const empty = { id: '', field: '', dimensions: [''], aggregation: 'sum' };

export function DerivedMetric({ datasets, target, close, saved }: {
  datasets: Dataset[]; target?: Dataset; close: () => void; saved: (value: Dataset) => void;
}) {
  const [name, setName] = useState(target?.name || '');
  const [spec, setSpec] = useState<Derived>(target?.derived || { a: empty, b: empty, metric: '', formula: '[A] / [B]' });
  const [preview, setPreview] = useState<{ headers: string[]; rows: (string | number | null)[][] }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const sources = datasets.filter(d => !d.derived && !d.baseline_values && !Object.keys(d.annotation_fields || {}).length);
  const schema = (id: string) => sources.find(d => d.id === id)?.schema || [];
  const dimensions = (id: string) => schema(id).filter(f => ['string', 'date'].includes(f.type));
  const fields = (id: string) => schema(id).filter(f => ['number', 'integer'].includes(f.type));
  function change(patch: Partial<Derived>) {
    setPreview(undefined); setError(''); setSpec({ ...spec, ...patch });
  }
  function selectSource(side: 'a' | 'b', id: string) {
    const other = spec[side === 'a' ? 'b' : 'a'];
    const dims = dimensions(id);
    const mapped = other.dimensions.map((key, i) => dims.find(f => f.name === key)?.name || (i === 0 ? dims[0]?.name : '') || '');
    change({ [side]: { ...empty, id, dimensions: mapped, field: fields(id)[0]?.name || '' } });
  }
  function mapDimensions(transform: (keys: string[]) => string[]) {
    change({ a: { ...spec.a, dimensions: transform(spec.a.dimensions) }, b: { ...spec.b, dimensions: transform(spec.b.dimensions) } });
  }
  const valid = spec.metric.trim() && spec.formula.trim() && [spec.a, spec.b].every(input =>
    fields(input.id).some(f => f.name === input.field) && input.dimensions.every(key => dimensions(input.id).some(f => f.name === key)));
  async function calculate(sample: boolean) {
    setBusy(true); setError('');
    try {
      const result = await api('/imports/derived' + (sample ? '?preview=true' : ''), json({
        ...spec, name: name.trim() || spec.metric.trim(), metric: spec.metric.trim(), dataset_id: target?.id, version: target?.version,
      }));
      if (sample) setPreview(result);
      else saved(result);
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(false); }
  }
  return <Modal label={t('衍生指标')} className="derived-dialog" onClose={() => { if (!busy) close(); }}>
    <h2>{t('衍生指标')}</h2>
    <p className="source-hint">{t('使用两个数据集的最新已保存结果。按维度分别汇总后计算，保留双方维度，缺失值或除数为零时留空。')}</p>
    <fieldset className="derived-fields" disabled={busy}>
      <div className="derived-pair">
        <label>{t('指标名称')}<input value={spec.metric} maxLength={255} placeholder="ARPDAU" onChange={e => change({ metric: e.target.value })} /></label>
        <label>{t('数据集名称')}<input value={name} maxLength={255} placeholder={spec.metric || 'ARPDAU'} onChange={e => setName(e.target.value)} /></label>
      </div>
      <div className="derived-pair">{(['a', 'b'] as const).map(side => {
        const input = spec[side];
        const update = (patch: Partial<Input>) => change({ [side]: { ...input, ...patch } });
        return <div key={side} className="settings-card">
          <label>{t('数据集')} {side.toUpperCase()}<select value={input.id} onChange={e => selectSource(side, e.target.value)}>
            <option value="">{t('请选择数据集')}</option>
            {sources.map(d => <option key={d.id} value={d.id}>{d.name} · {d.local_id ?? d.id.slice(0, 8)}</option>)}
          </select></label>
          <label>{t('数值字段')}<select value={input.field} onChange={e => update({ field: e.target.value })}>
            <option value="">{t('请选择数值字段')}</option>
            {fields(input.id).map(f => <option key={f.name} value={f.name}>{f.display_name || f.name}</option>)}
          </select></label>
          <label>{t('聚合方式')}<select value={input.aggregation} onChange={e => update({ aggregation: e.target.value })}>
            {Object.entries({ sum: '求和', avg: '平均值', max: '最大值', min: '最小值' }).map(([k, v]) => <option key={k} value={k}>{t(v)}</option>)}
          </select></label>
        </div>;
      })}</div>
      {spec.a.dimensions.map((_, index) => <div className="derived-match" key={index}>
        {(['a', 'b'] as const).map(side => {
          const input = spec[side];
          return <label key={side}>{t('匹配维度')} {index + 1} · {side.toUpperCase()}
            <select value={input.dimensions[index]} onChange={e => change({ [side]: { ...input, dimensions: input.dimensions.map((key, i) => i === index ? e.target.value : key) } })}>
              <option value="">{t('请选择维度')}</option>
              {dimensions(input.id).map(f => <option key={f.name} value={f.name} disabled={input.dimensions.some((key, i) => i !== index && key === f.name)}>{f.display_name || f.name} · {t(f.type === 'date' ? '日期' : '文本')}</option>)}
            </select></label>;
        })}
        <button disabled={spec.a.dimensions.length === 1} onClick={() => mapDimensions(keys => keys.filter((_, i) => i !== index))}>{t('移除')}</button>
      </div>)}
      <button disabled={spec.a.dimensions.length >= Math.min(16, dimensions(spec.a.id).length, dimensions(spec.b.id).length)} onClick={() => mapDimensions(keys => [...keys, ''])}>{t('添加维度')}</button>
      <label>{t('公式仅支持 [A]、[B]、数字、括号和四则运算')}<input maxLength={512} value={spec.formula} onChange={e => change({ formula: e.target.value })} /></label>
    </fieldset>
    {preview && <div className="source-result-scroll"><table><thead><tr>{preview.headers.map(h => <th key={h}>{h}</th>)}</tr></thead>
      <tbody>{preview.rows.map((row, i) => <tr key={i}>{row.map((v, j) => <td key={j}>{v ?? '—'}</td>)}</tr>)}</tbody></table>{!preview.rows.length && t('暂无数据')}</div>}
    {error && <p role="alert" className="source-error">{error}</p>}
    <div className="modal-actions">
      <button disabled={busy} onClick={close}>{t('取消')}</button>
      <button disabled={busy || !valid} onClick={() => calculate(true)}>{t('预览前 10 行')}</button>
      <button className="primary" disabled={busy || !valid} onClick={() => calculate(false)}>{t(target ? '保存并重算' : '保存')}</button>
    </div>
  </Modal>;
}
