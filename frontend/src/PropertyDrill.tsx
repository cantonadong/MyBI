import { useEffect, useRef, useState, type ReactNode } from 'react';
import { Icon } from './Icon';
import { t } from './i18n';

// Properties sidebar (属性栏) drill-in: a secondary group shows as one row — name on the left, its current value and a
// chevron on the right. Clicking the row opens the group as a sub-page over the sidebar, with a back button; Esc or the
// back button returns. The sub-page is reset when the selection changes (the sidebar body remounts).
export function PropertyDrill({ label, value, children }: { label: string; value?: ReactNode; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const row = useRef<HTMLButtonElement>(null), back = useRef<HTMLButtonElement>(null);
  useEffect(() => { if (open) back.current?.focus(); }, [open]);
  const close = () => { setOpen(false); requestAnimationFrame(() => row.current?.focus()); };
  return <>
    <button ref={row} type="button" className="property-drill" aria-expanded={open} onClick={() => setOpen(true)}>
      <span className="property-drill-label">{label}</span>
      {value !== undefined && value !== '' && <span className="property-drill-value">{value}</span>}
      <Icon name="chevron-right" size={15} />
    </button>
    {open && <section className="property-subpage" role="region" aria-label={label} onKeyDown={event => { if (event.key === 'Escape') { event.stopPropagation(); close(); } }}>
      <header><button ref={back} type="button" className="property-back" title={t('返回')} aria-label={t('返回')} onClick={close}><Icon name="chevron-left" size={16} /></button><h3>{label}</h3></header>
      <div className="property-subpage-body">{children}</div>
    </section>}
  </>;
}
