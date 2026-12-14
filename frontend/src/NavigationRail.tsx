import { useEffect, useRef, useState } from 'react';
import { Icon } from './Icon';
import { t } from './i18n';

// [section key, label, icon]
export const settingsItems = [
  ['profile', '个人资料', 'profile'], ['public-access', '报表对外访问', 'public-access'], ['connections', '连接关联', 'connections'],
  ['theme', '主题配色', 'palette'], ['formats', '数据格式', 'formats'], ['display', '报表显示', 'display'],
  ['save', '保存', 'save'], ['language', '语言', 'language'], ['export', '导出', 'export'],
];

// items: [path, label, icon]
const groups = [
  { icon: 'datasets', label: '数据集', items: [['/datasets', '数据集', 'datasets']] },
  { icon: 'report', label: '报表', items: [['/reports', '报表', 'report']] },
  { icon: 'schedule', label: '定时任务', items: [['/scheduled-queries', '定时任务', 'schedule']] },
  { icon: 'experiment', label: 'MyLab', items: [
    ['/experiments', '实验', 'experiment'], ['/experiments/templates', '模板库', 'templates'], ['/experiments/insights', '洞察', 'insight'],
    ['/experiments/metrics', '指标库', 'metric-library'], ['/experiments/sources', '数据来源', 'data-source'],
    ['/experiments/allocation', '分流', 'allocation'], ['/experiments/permissions', '权限', 'permissions'],
  ] },
  { icon: 'portal', label: 'Portal', items: [['/portals', 'Portal', 'portal']] },
  { icon: 'roles', label: '用户与权限', items: [['/users', '用户管理', 'user'], ['/roles', '角色管理', 'role'], ['/permissions', '权限管理', 'permissions']] },
  { icon: 'settings', label: '设置', items: settingsItems.map(([key, label, icon]) => ['/settings?section=' + key, label, icon]) },
];

// Chinese names wrap at 3 characters per line, except 4 characters which split 2 + 2; other scripts wrap by words in CSS.
export function railLines(label: string): string[] {
  const chars = [...label];
  if (!/^[㐀-鿿]+$/.test(label) || chars.length <= 3) return [label];
  const size = chars.length === 4 ? 2 : 3;
  return Array.from({ length: Math.ceil(chars.length / size) }, (_, i) => chars.slice(i * size, i * size + size).join(''));
}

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
        onPointerEnter={e => { if (e.pointerType === 'mouse' && multiple) setOpen(icon); }}
        onPointerLeave={e => { if (e.pointerType === 'mouse') setOpen(''); }}
        onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget) && expanded) setOpen(''); }}>
        <button className={selected ? 'rail-active' : ''} aria-label={t(label)}
          aria-expanded={multiple ? expanded : undefined}
          onKeyDown={e => {
            if (multiple && (e.key === 'ArrowRight' || e.key === 'ArrowDown')) {
              e.preventDefault();
              const group = e.currentTarget.parentElement;
              setOpen(icon);
              requestAnimationFrame(() => group?.querySelector('a')?.focus());
            }
          }}
          onClick={() => {
            // Opens the first sub-page; without hover (touch) the flyout stays open so the other sub-pages remain reachable.
            setOpen(multiple && !window.matchMedia('(hover:hover)').matches ? icon : '');
            navigate(items[0][0]);
          }}>
          <Icon name={multiple && selected ? selected[2] : icon} />
          <span className="rail-label" aria-hidden="true">{railLines(t(multiple && selected ? selected[1] : label)).map(line => <span key={line}>{line}</span>)}</span>
        </button>
        {expanded && multiple && <nav className="rail-flyout" aria-label={t(label)}>
          <strong>{t(label)}</strong>
          {items.map(item => <a key={item[0]} href={item[0]} aria-current={item === selected ? 'page' : undefined}
            onClick={e => {
              if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
              e.preventDefault();
              setOpen('');
              navigate(item[0]);
            }}><Icon name={item[2]} size={16} />{t(item[1])}</a>)}
        </nav>}
      </div>;
    })}
  </aside>;
}
