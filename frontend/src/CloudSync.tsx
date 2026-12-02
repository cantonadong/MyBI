import { useEffect, useState } from 'react';
import { api, json } from './dashboard';
import { formatUpdatedAt } from './dateTime';
import { t } from './i18n';

type SyncState = { available: boolean; url: string; username: string; has_password: boolean; enabled: boolean; running: boolean; last_sync_at?: string | null; last_error?: string | null; last_result?: { merged: Record<string, number>; uploaded: boolean; machines: number } | null };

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
      onMessage(t(kind === 'save' ? '同步设置已保存' : '同步完成'));
    } catch (error) {
      onMessage((error as Error).message);
      api('/settings/cloud-sync').then(load).catch(() => {});
    } finally { setBusy(''); }
  };
  if (!state?.available) return null;  // company server: MYBI_CLOUD_SYNC=false
  const result = state?.last_result;
  const merged = result ? Object.values(result.merged).reduce((sum, value) => sum + value, 0) : 0;
  return <>
    <h3>{t('云同步')}</h3>
    <p>{t('多台电脑通过同一个 WebDAV 目录同步：合并其他电脑的最新内容（新增项目加入，两边都有的取版本更高的一方，本机设置不变），再上传本机的全部内容（不含密码），云端保留本机最近 48 份。删除不会同步。')}</p>
    <label><span>{t('WebDAV 地址')}</span><input value={form.url} placeholder="https://…/dav/" onChange={event => setForm({ ...form, url: event.target.value })} /></label>
    <label><span>{t('账号')}</span><input value={form.username} autoComplete="off" onChange={event => setForm({ ...form, username: event.target.value })} /></label>
    <label><span>{t('密码')}</span><input type="password" value={form.password} autoComplete="new-password" placeholder={state?.has_password ? t('已保存，留空则不修改') : ''} onChange={event => setForm({ ...form, password: event.target.value })} /></label>
    <label><span>{t('每 30 分钟自动同步')}</span><input type="checkbox" checked={form.enabled} onChange={event => setForm({ ...form, enabled: event.target.checked })} /></label>
    <div className="cloud-sync-actions">
      <button disabled={!!busy} onClick={() => void act('save')}>{busy === 'save' ? t('正在保存…') : t('保存')}</button>
      <button disabled={!!busy || !state?.has_password || state.running} onClick={() => void act('run')}>{busy === 'run' || state?.running ? t('正在同步…') : t('立即同步')}</button>
    </div>
    {state?.last_sync_at && <p>{t('上次同步')} {formatUpdatedAt(state.last_sync_at)} · {t('合并 {0} 项', merged)} · {t(result?.uploaded ? '已上传' : '内容无变化，未上传')}</p>}
    {state?.last_error && <p role="alert" className="source-error">{t(state.last_error)}</p>}
  </>;
}
