import { useEffect, useState } from 'react';
import { api, json } from './dashboard';
import { formatUpdatedAt } from './dateTime';
import { t } from './i18n';

type SyncState = { available: boolean; url: string; username: string; has_password: boolean; enabled: boolean; running: boolean; last_sync_at?: string | null; last_error?: string | null; last_result?: { pulled?: Record<string, number> | null; uploaded: boolean; machines: number; skipped?: string | null } | null };

// Settings → cloud sync (WebDAV): every 30 minutes when enabled, or on demand.
export function CloudSync({ onMessage }: { onMessage: (message: string) => void }) {
  const [state, setState] = useState<SyncState | null>(null);
  const [form, setForm] = useState({ url: '', username: '', password: '', enabled: false });
  const [busy, setBusy] = useState<'' | 'save' | 'run'>('');
  const load = (value: SyncState) => { setState(value); setForm({ url: value.url, username: value.username, password: '', enabled: value.enabled }); };
  useEffect(() => { api('/settings/cloud-sync').then(load).catch(error => onMessage(error.message)); }, []);
  const act = async (kind: 'save' | 'run') => {
    setBusy(kind);
    try {
      const value: SyncState = kind === 'save' ? await api('/settings/cloud-sync', { ...json({ ...form, password: form.password || null }), method: 'PUT' }) : await api('/settings/cloud-sync/run', { method: 'POST' });
      load(value);
      // Changes from the cloud were merged here: reload so every page shows them.
      if (kind === 'run' && value.last_result?.pulled) { onMessage(t('已合并云端的更新，正在刷新')); window.setTimeout(() => window.location.reload(), 1200); return; }
      onMessage(t(kind === 'save' ? '同步设置已保存' : '同步完成'));
    } catch (error) {
      onMessage((error as Error).message);
      api('/settings/cloud-sync').then(load).catch(() => {});
    } finally { setBusy(''); }
  };
  if (!state?.available) return null;  // company server: MYBI_CLOUD_SYNC=false
  const result = state?.last_result;
  const outcome = result?.pulled ? (result.uploaded ? '已合并云端的更新并上传本机的更新' : '已合并云端的更新') : result?.uploaded ? '已上传' : '内容无变化，未上传';
  return <>
    <h3>{t('云同步')}</h3>
    <p>{t('多台电脑通过同一个 WebDAV 目录双向同步：任意一台的新增、修改和删除都会同步到其他电脑，逐条覆盖对应内容；同一条在两边都改过时，以版本更高的为准，版本相同则保留本机的修改。密码、本机账号、个人资料和本机设置不变，合并前在本机保留最近 5 份备份；本机有云端没有的更新时上传本机的全部内容（不含密码），云端保留本机最近 48 份。')}</p>
    <label><span>{t('WebDAV 地址')}</span><input value={form.url} placeholder="https://…/dav/" onChange={event => setForm({ ...form, url: event.target.value })} /></label>
    <label><span>{t('账号')}</span><input value={form.username} autoComplete="off" onChange={event => setForm({ ...form, username: event.target.value })} /></label>
    <label><span>{t('密码')}</span><input type="password" value={form.password} autoComplete="new-password" placeholder={state?.has_password ? t('已保存，留空则不修改') : ''} onChange={event => setForm({ ...form, password: event.target.value })} /></label>
    <label><span>{t('每 30 分钟自动同步')}</span><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })} /></label>
    <div className="cloud-sync-actions">
      <button disabled={!!busy} onClick={() => void act('save')}>{busy === 'save' ? t('正在保存…') : t('保存')}</button>
      <button disabled={!!busy || !state?.has_password || state.running} onClick={() => void act('run')}>{busy === 'run' || state?.running ? t('正在同步…') : t('立即同步')}</button>
    </div>
    {state?.last_sync_at && <p>{t('上次同步')} {formatUpdatedAt(state.last_sync_at)} · {t(outcome)}</p>}
    {result?.skipped && <p role="alert" className="source-error">{t('已跳过电脑 {0} 的上传：它的 MyBI 版本较旧，合并会覆盖本机较新的内容。请先把那台电脑升级到新版。', result.skipped)}</p>}
    {state?.last_error && <p role="alert" className="source-error">{t(state.last_error)}</p>}
  </>;
}
