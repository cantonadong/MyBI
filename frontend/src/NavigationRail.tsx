import { useEffect, useRef, useState } from 'react';
import { Icon } from './Icon';
import { t } from './i18n';

export const settingsItems = [
  ['profile', '个人资料'], ['public-access', '报表对外访问'], ['connections', '连接关联'],
  ['theme', '主题配色'], ['formats', '数据格式'], ['display', '报表显示'],
  ['save', '保存'], ['language', '语言'], ['export', '导出'],
];

const groups = [
  { icon: 'datasets', label: '数据集', items: [['/datasets', '数据集']] },
  { icon: 'report', label: '报表', items: [['/reports', '报表']] },
  { icon: 'schedule', label: '定时任务', items: [['/scheduled-queries', '定时任务']] },
  { icon: 'experiment', label: 'MyLab', items: [
    ['/experiments', '实验'], ['/experiments/templates', '模板库'], ['/experiments/insights', '洞察'],
    ['/experiments/metrics', '指标库'], ['/experiments/sources', '数据来源'],
    ['/experiments/allocation', '分流'], ['/experiments/permissions', '权限'],
  ] },
  { icon: 'portal', label: 'Portal', items: [['/portals', 'Portal']] },
  { icon: 'roles', label: '用户与权限', items: [['/users', '用户管理'], ['/roles', '角色管理'], ['/permissions', '权限管理']] },
  { icon: 'settings', label: '设置', items: settingsItems.map(([key, label]) => ['/settings?section=' + key, label]) },
];

export function NavigationRail({ current, navigate }: { current: string; navigate: (path: string) => void }) {
  const [open, setOpen] = useState('');
  // MyLab also pushes detail routes without rerendering the workspace.
  const active = current.startsWith('/experiments') ? window.location.pathname.replace(/\/$/, '') : current;
  const rail = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!open) return;
    const close = () => setOpen('');
    const outside = (e: PointerEvent) => { if (!rail.current?.contains(e.target as Node)) close(); };
    const escape = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      rail.current?.querySelector<HTMLButtonElement>('[aria-expanded=true]')?.focus();
      close();
    };
    document.addEventListener('pointerdown', outside);
    document.addEventListener('keydown', escape);
    window.addEventListener('popstate', close);
    return () => {
      document.removeEventListener('pointerdown', outside);
      document.removeEventListener('keydown', escape);
      window.removeEventListener('popstate', close);
    };
  }, [open]);

  return <aside ref={rail} className="rail">
    {groups.map(({ icon, label, items }) => {
      const expanded = open === icon;
      const multiple = items.length > 1;
      const selected = items.find(([path]) => path === active) ||
        (icon === 'experiment' && active.startsWith('/experiments/') ? items[0] : undefined);
      return <div key={icon} className={'rail-group' + (icon === 'settings' ? ' rail-settings' : '')}
        onPointerEnter={e => { if (e.pointerType === 'mouse') setOpen(icon); }}
        onPointerLeave={e => { if (e.pointerType === 'mouse') setOpen(''); }}
        onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget) && expanded) setOpen(''); }}>
        <button className={selected ? 'rail-active' : ''} aria-label={t(label)}
          aria-expanded={multiple ? expanded : undefined}
          onKeyDown={e => {
            if (e.key === 'ArrowRight' || e.key === 'ArrowDown') {
              e.preventDefault();
              const group = e.currentTarget.parentElement;
              setOpen(icon);
              requestAnimationFrame(() => group?.querySelector('a')?.focus());
            }
          }}
          onClick={e => {
            if (!multiple) { setOpen(''); navigate(items[0][0]); }
            else setOpen(expanded && (!e.detail || !window.matchMedia('(hover:hover)').matches) ? '' : icon);
          }}>
          <Icon name={icon} />
        </button>
        {expanded && <nav className="rail-flyout" aria-label={t(label)}>
          {multiple && <strong>{t(label)}</strong>}
          {items.map(item => <a key={item[0]} href={item[0]} aria-current={item === selected ? 'page' : undefined}
            onClick={e => {
              if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
              e.preventDefault();
              setOpen('');
              navigate(item[0]);
            }}>{t(item[1])}</a>)}
        </nav>}
      </div>;
    })}
  </aside>;
}
