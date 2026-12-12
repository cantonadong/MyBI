// 洞察: programme-level learning across experiments — outcome rates, the decision knowledge base and metric sensitivity.
import { useEffect, useState } from 'react';
import { t, useLanguage } from '../i18n';
import { Icon } from '../Icon';
import { Pagination } from '../Pagination';
import { decisionLabels, pageOf, percent, plain, request } from './common';

type DecisionComparison = { metric: string; metric_id: string; role: string; arm: string; lift: number | null; ci: [number, number] | null; outcome: string | null };
type DecisionRow = { comparisons: DecisionComparison[]; id: string; name: string; key: string; owner: string; team: string; eligible: boolean; tags: string[]; type: string; variant: string | null; reason: string; learnings: string; next_steps: string;
  decided_at: string | null; hypothesis: string; lift: number | null; ci: [number, number] | null; outcome: string | null; metric: string | null };
type MetricMove = { holdout: { name: string; id: string; lift: number; ci: number[] | null } | null; metric: string; name: string; experiments: number; good: number; bad: number; neutral: number; variance: number | null; mde: number | null; cumulative: number | null; median_lift: number | null };
type Data = { average_days: number | null; total: number; statuses: Record<string, number>; decided: number; shipped: number; ship_rate: number | null; significant_rate: number | null; median_shipped_lift: number | null;
  aa: number; aa_false_positives: number; decisions: DecisionRow[]; metrics: MetricMove[] };

export function Insights({ onOpen }: { onOpen: (id: string) => void }) {
  useLanguage();
  const saved = window.history.state?.experimentInsights;
  const [data, setData] = useState<Data | null>(null), [error, setError] = useState('');
  const [search, setSearch] = useState<string>(saved?.search ?? ''), [type, setType] = useState<string>(saved?.type ?? '');
  const [group, setGroup] = useState<string>(saved?.group ?? 'team'), [groupPage, setGroupPage] = useState<number>(saved?.groupPage ?? 0);
  const [metric, setMetric] = useState<string>(saved?.metric ?? ''), [outcome, setOutcome] = useState<string>(saved?.outcome ?? ''), [tag, setTag] = useState<string>(saved?.tag ?? '');
  const [decisionPage, setDecisionPage] = useState<number>(saved?.decisionPage ?? 0), [metricPage, setMetricPage] = useState<number>(saved?.metricPage ?? 0);
  useEffect(() => {
    const experimentInsights = { search, type, group, groupPage, metric, outcome, tag, decisionPage, metricPage };
    window.history.replaceState({ ...window.history.state, experimentInsights }, '');
  }, [search, type, group, groupPage, metric, outcome, tag, decisionPage, metricPage]);
  useEffect(() => { request<Data>('/experiments/insights').then(setData).catch(e => setError(e.message)); }, []);
  if (!data) return <section className="access-section">{error ? <p role="alert" className="source-error">{error}</p> : <p className="source-hint">{t('加载中…')}</p>}</section>;
  const query = search.trim().toLowerCase();
  const options = new Map<string, string>();
  const decisions = data.decisions.flatMap(row => {
    for (const c of row.comparisons) options.set(c.metric_id, c.metric);
    if ((type && row.type !== type) || (tag && !row.tags.includes(tag))) return [];
    const matchName = query && ![row.name, row.key, row.owner, row.reason, row.learnings, row.next_steps, row.hypothesis, ...row.tags].some(value => value.toLowerCase().includes(query));
    const matches = row.comparisons.filter(c => (!metric || c.metric_id === metric) && (!outcome || c.outcome === outcome) && (!matchName || c.metric.toLowerCase().includes(query)));
    if (!matches.length && (metric || outcome || matchName)) return [];
    const selected = matches.find(c => c.role === 'primary' && c.lift != null) || matches[0];
    return [{ ...row, ...selected, arm: selected?.arm }];
  });
  const dPage = pageOf(decisionPage, decisions.length), mPage = pageOf(metricPage, data.metrics.length);
  const eligible = data.decisions.filter(row => row.eligible && row.outcome);
  const groups = new Map<string, { total: number; good: number; bad: number }>();
  for (const row of eligible) {
    const keys = group === 'team' ? [row.team || '—'] : group === 'owner' ? [row.owner || '—'] : row.tags.length ? row.tags : ['—'];
    for (const key of new Set(keys)) {
      const counts = groups.get(key) ?? { total: 0, good: 0, bad: 0 };
      counts.total++;
      if (row.outcome === 'good') counts.good++;
      if (row.outcome === 'bad') counts.bad++;
      groups.set(key, counts);
    }
  }
  const distribution = Array.from(groups).sort((a, b) => b[1].total - a[1].total);
  const gPage = pageOf(groupPage, distribution.length);
  const cards: [string, string, string?][] = [
    ['实验总数', String(data.total), t('运行中 {0}', data.statuses.running || 0)],
    ['平均运行天数', data.average_days == null ? '—' : plain(data.average_days, 1), t('仅统计有起止时间的已结束实验')],
    ['实验胜率', eligible.length ? percent(eligible.filter(row => row.outcome === 'good').length / eligible.length, 1, false) : '—', t('按决策快照的首个主指标统计，排除 A/A 和严重异常')],
    ['已决策', String(data.decided), t('上线 {0}', data.shipped)],
    ['上线率', percent(data.ship_rate, 0, false), t('已决策实验中决定上线的比例')],
    ['显著率', percent(data.significant_rate, 0, false), t('按决策快照的首个主指标统计，排除 A/A 和严重异常')],
    ['上线实验主指标提升（中位数）', percent(data.median_shipped_lift), t('衡量实验带来的典型收益')],
    ['A/A 测试假阳性', data.aa ? `${data.aa_false_positives} / ${data.aa}` : '—', t('A/A 测试中主指标显著的次数，长期应接近 α')],
  ];
  return <section className="access-section">
    <header className="reports-heading"><h2>{t('洞察')}</h2></header>
    <div className="exp-insight-cards">{cards.map(([label, value, hint]) => <div key={label} className="settings-card"><span className="access-muted">{t(label)}</span><strong>{value}</strong>{hint && <small className="access-muted">{hint}</small>}</div>)}</div>
    <div className="exp-toolbar"><strong>{t('决策效果分布')}</strong><div className="link-type-switch">{Object.entries({ team: '团队', owner: '负责人', tag: '标签' }).map(([id, label]) => <button key={id} aria-pressed={group === id} onClick={() => { setGroup(id); setGroupPage(0); }}>{t(label)}</button>)}</div></div>
    <div className="exp-scorecard"><table className="reports-table exp-table"><thead><tr><th>{t(group === 'team' ? '团队' : group === 'owner' ? '负责人' : '标签')}</th><th>{t('实验数')}</th><th>{t('显著变好')}</th><th>{t('不显著')}</th><th>{t('显著变差')}</th><th>{t('实验胜率')}</th></tr></thead>
      <tbody>{distribution.length ? distribution.slice(gPage * 10, gPage * 10 + 10).map(([name, row]) => <tr key={name}>
        <td>{name}</td><td>{row.total}</td><td className="exp-good">{row.good}</td><td>{row.total - row.good - row.bad}</td><td className="exp-bad">{row.bad}</td>
        <td>{percent(row.good / row.total, 1, false)}<div className="exp-progress"><span style={{ width: 100 * row.good / row.total + '%' }} /></div></td>
      </tr>) : <tr><td colSpan={6} className="reports-empty">{t('暂无结果')}</td></tr>}</tbody></table></div>
    <Pagination page={gPage} total={distribution.length} onChange={setGroupPage} />
    <h3 className="exp-subheading">{t('决策知识库')}</h3>
    <div className="exp-toolbar">
      <input type="search" aria-label={t('搜索决策')} placeholder={t('搜索名称、假设、理由、学到了什么或标签')} value={search} onChange={event => { setSearch(event.target.value); setDecisionPage(0); }} />
      <select aria-label={t('决策')} value={type} onChange={event => { setType(event.target.value); setDecisionPage(0); }}><option value="">{t('全部决策')}</option>{Object.entries(decisionLabels).map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}</select>
      <select aria-label={t('指标')} value={metric} onChange={event => { setMetric(event.target.value); setDecisionPage(0); }}><option value="">{t('全部指标')}</option>{Array.from(options).sort((a, b) => a[1].localeCompare(b[1])).map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select>
      <select aria-label={t('标签')} value={tag} onChange={event => { setTag(event.target.value); setDecisionPage(0); }}><option value="">{t('全部标签')}</option>{Array.from(new Set(data.decisions.flatMap(row => row.tags))).sort().map(name => <option key={name}>{name}</option>)}</select>
      <select aria-label={t('结论方向')} value={outcome} onChange={event => { setOutcome(event.target.value); setDecisionPage(0); }}><option value="">{t('全部方向')}</option><option value="good">{t('显著变好')}</option><option value="neutral">{t('不显著')}</option><option value="bad">{t('显著变差')}</option></select>
      {(search || type || metric || tag || outcome) && <button onClick={() => { setSearch(''); setType(''); setMetric(''); setTag(''); setOutcome(''); setDecisionPage(0); }}>{t('清除筛选')}</button>}
    </div>
    <div className="exp-scorecard"><table className="reports-table exp-table"><thead><tr><th>{t('实验')}</th><th>{t('决策')}</th><th>{t('指标')} · {t('变体')}</th><th>{t('相对提升')}</th><th>{t('理由')}</th><th>{t('学到了什么')}</th><th>{t('决策时间')}</th><th><span className="report-actions-heading">{t('操作')}</span></th></tr></thead><tbody>
      {decisions.length ? decisions.slice(dPage * 10, dPage * 10 + 10).map(row => <tr key={row.id}>
        <td title={`${row.key}${row.hypothesis ? ' · ' + row.hypothesis : ''}`}><button className="report-name" onClick={() => onOpen(row.id)}>{row.name}</button>{row.tags.map(tag => <span key={tag} className="access-tag">{tag}</span>)}</td>
        <td>{t(decisionLabels[row.type] || row.type)}{row.type === 'ship' && row.variant ? ` · ${row.variant}` : ''}</td>
        <td title={row.metric || ''}>{row.metric || '—'}{row.arm && ` · ${row.arm}`}</td>
        <td className={`exp-lift exp-${row.outcome || 'neutral'}`} title={row.ci ? `[${percent(row.ci[0])}, ${percent(row.ci[1])}]` : ''}>{percent(row.lift)}</td>
        <td className="exp-wrap exp-clamp" title={row.reason}>{row.reason || '—'}</td>
        <td className="exp-wrap exp-clamp" title={row.learnings}>{row.learnings || '—'}</td>
        <td>{row.decided_at ? row.decided_at.slice(0, 10) : '—'}</td>
        <td><div className="report-actions"><button onClick={() => onOpen(row.id)} title={t('查看')} aria-label={t('查看')}><Icon name="view" /></button></div></td>
      </tr>) : <tr><td colSpan={8} className="reports-empty">{t(data.decisions.length ? '没有符合条件的决策' : '暂无决策：实验停止后在详情页“记录决策”，会沉淀到这里')}</td></tr>}
    </tbody></table></div>
    <Pagination page={dPage} total={decisions.length} onChange={setDecisionPage} />
    <h3 className="exp-subheading">{t('指标敏感度')}</h3>
    <p className="source-hint">{t('按各实验的最新结果统计每个指标被显著改变的次数；从不变化的指标可能不够灵敏，不适合作为主指标。不含 A/A 测试。')}</p>
    <div className="exp-scorecard"><table className="reports-table exp-table"><thead><tr><th>{t('指标')}</th><th>{t('实验数')}</th><th>{t('显著变好')}</th><th>{t('显著变差')}</th><th>{t('不显著')}</th><th>{t('提升中位数')}</th><th>{t('提升方差中位数')}</th><th>MDE</th><th>{t('累计上线提升')}</th><th>{t('全局保留组对照')}</th></tr></thead><tbody>
      {data.metrics.length ? data.metrics.slice(mPage * 10, mPage * 10 + 10).map(row => <tr key={row.metric}><td>{row.name}</td><td>{row.experiments}</td><td className="exp-good">{row.good}</td><td className="exp-bad">{row.bad}</td><td>{row.neutral}</td><td>{percent(row.median_lift)}</td><td>{row.variance?.toPrecision(3) ?? '—'}</td><td>{percent(row.mde, 2, false)}</td><td>{percent(row.cumulative)}</td><td>{row.holdout ? <button className="report-name" onClick={() => onOpen(row.holdout!.id)} title={row.holdout.name}>{percent(row.holdout.lift)} {row.holdout.ci && '[' + row.holdout.ci.map(value => percent(value)).join(', ') + ']'}</button> : '—'}</td></tr>)
        : <tr><td colSpan={10} className="reports-empty">{t('暂无结果')}</td></tr>}
    </tbody></table></div>
    <p className="source-hint">{t('排除严重异常快照。MDE 按历史相对提升方差中位数估算（双侧固定样本，α 5%，功效 80%）。累计提升为上线决策首个主指标提升之和，可能因实验重叠和选择偏差而高估。')}</p>
    <Pagination page={mPage} total={data.metrics.length} onChange={setMetricPage} />
    {error && <p role="alert" className="source-error">{error}</p>}
  </section>;
}
