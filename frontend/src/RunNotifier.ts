// Run-finished notices: when a scheduled task or a report refresh finishes (success or failure, started by hand or by
// its schedule), the browser shows a notification, or the app's toast where notifications are unavailable or denied
// (e.g. pages served over plain http on the LAN).
import { useEffect, useRef } from 'react';
import { api } from './dashboard';
import { t } from './i18n';
import { executionError } from './DynamicSource';

type Run = { id: string; name: string; running?: boolean; last_run_at?: string | null; last_error?: string | null };

// Ask once, from a user action (the browser only shows the prompt after a click).
export function askNotificationPermission() {
  if (typeof Notification !== 'undefined' && Notification.permission === 'default') void Notification.requestPermission().catch(() => undefined);
}

function notify(text: string, onMessage: (text: string) => void, tag: string) {
  if (typeof Notification !== 'undefined' && Notification.permission === 'granted') {
    try { new Notification('MyBI', { body: text, tag }); return; } catch { /* fall back to the toast */ }
  }
  onMessage(text);
}

export function useRunNotifications(enabled: boolean, onMessage: (text: string) => void) {
  const message = useRef(onMessage); message.current = onMessage;
  useEffect(() => {
    if (!enabled) return;
    let active = true, timer = 0, known: Map<string, Run> | null = null;
    const poll = async () => {
      let busy = false;
      try {
        const [tasks, reports]: [Run[], Run[]] = await Promise.all([api('/scheduled-queries'), api('/scheduled-queries/reports')]);
        if (!active) return;
        const runs = [...tasks.map(run => ({ ...run, id: 'task:' + run.id })), ...reports.map(run => ({ ...run, id: 'report:' + run.id, name: t('报表“{0}”定时刷新', run.name) }))];
        busy = runs.some(run => run.running);
        // The first poll only records the current state; later polls report runs that finished since.
        if (known) for (const run of runs) {
          const before = known.get(run.id);
          if (!run.running && run.last_run_at && before && (before.running || before.last_run_at !== run.last_run_at)) {
            notify(run.last_error ? t('{0} 执行失败：{1}', run.name, executionError(run.last_error)) : t('{0} 执行成功', run.name), message.current, run.id);
          }
        }
        known = new Map(runs.map(run => [run.id, run]));
      } catch { /* try again next time */ }
      if (active) timer = window.setTimeout(() => void poll(), busy ? 3000 : 15000);
    };
    void poll();
    return () => { active = false; window.clearTimeout(timer); };
  }, [enabled]);
}
