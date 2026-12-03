import { t } from './i18n';
import { Icon } from './Icon';
import { executionError } from './DynamicSource';

export type RunStatusState = { running?: boolean; waiting?: boolean; last_error?: string | null; last_run_at?: string | null };

// Run status of a scheduled task / dataset as one Lucide icon (执行中 / 等待中 / 失败 / 成功 / 未执行), its name as the
// tooltip. A failure shows its full message on hover; clicking it copies the message (normal states copy nothing).
export function RunStatus({ state, onMessage }: { state: RunStatusState; onMessage?: (message: string) => void }) {
  const error = !state.running && !state.waiting && state.last_error ? executionError(state.last_error) : '';
  const [kind, icon, label] = state.running ? ['running', 'status-running', t('执行中…')]
    : state.waiting ? ['waiting', 'status-waiting', t('等待中')]
    : error ? ['failed', 'status-failed', `${t('失败')} · ${error}`]
    : state.last_run_at ? ['success', 'status-success', t('成功')]
    : ['idle', 'status-idle', t('未执行')];
  const copy = () => {
    if (!error || !navigator.clipboard?.writeText) return;
    navigator.clipboard.writeText(error).then(() => onMessage?.(t('错误信息已复制')), () => {});
  };
  return <span className={`run-status run-status-${kind}`} role={error ? 'button' : 'img'} tabIndex={error ? 0 : undefined} aria-label={label} title={label} onClick={error ? event => { event.stopPropagation(); copy(); } : undefined} onKeyDown={error ? event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); copy(); } } : undefined}><Icon name={icon} size={16} /></span>;
}
