import { useEffect, useId, useLayoutEffect, useRef, useState, type CSSProperties } from 'react';
import { t } from './i18n';
import './search-select.css';

// display: shorter text shown in the closed field (the list still shows label).
export type SearchOption = { value: string; label: string; display?: string; search?: string };

// fitContent: the open list is as wide as its longest option (one line each, never narrower than the field) and is
// positioned against the viewport, right-aligned to the field, so a narrow sidebar neither clips nor wraps it.
export function SearchSelect({ value, options, onChange, label, placeholder, disabled, loading, onSearch, fitContent }: {
  value: string; options: SearchOption[]; onChange: (value: string) => void; label: string;
  placeholder?: string; disabled?: boolean; loading?: boolean; onSearch?: (text: string) => void; fitContent?: boolean;
}) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const [active, setActive] = useState(-1);
  const list = useRef<HTMLDivElement>(null), field = useRef<HTMLInputElement>(null);
  const [place, setPlace] = useState<CSSProperties>();
  useLayoutEffect(() => {
    if (!open || !fitContent || !field.current) { setPlace(undefined); return; }
    const rect = field.current.getBoundingClientRect(), below = window.innerHeight - rect.bottom - 8;
    setPlace({ position: 'fixed', left: 'auto', right: window.innerWidth - rect.right, minWidth: rect.width, width: 'max-content', maxWidth: Math.max(rect.width, rect.right - 8),
      ...(below >= 200 || below >= rect.top - 8 ? { top: rect.bottom + 3, bottom: 'auto', maxHeight: Math.min(240, below) } : { top: 'auto', bottom: window.innerHeight - rect.top + 3, maxHeight: Math.min(240, rect.top - 8) }) });
    // The fixed list would drift if an ancestor scrolled; close it instead.
    const close = (event: Event) => { if (!list.current?.contains(event.target as Node)) { setOpen(false); setQuery(''); } };
    window.addEventListener('scroll', close, true); window.addEventListener('resize', close);
    return () => { window.removeEventListener('scroll', close, true); window.removeEventListener('resize', close); };
  }, [open, fitContent]);
  // Only keyboard moves scroll the active option into view; hovering a half-visible edge option must not scroll.
  const keyboardMove = useRef(false);
  const selected = options.find(option => option.value === value);
  const visible = onSearch ? options : options.filter(option => `${option.label} ${option.search || ''}`.toLocaleLowerCase().includes(query.toLocaleLowerCase()));
  useEffect(() => {
    if (!keyboardMove.current) return;
    keyboardMove.current = false;
    list.current?.querySelector('[data-active="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [active]);
  useEffect(() => {
    if (open && !query) list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest' });
  }, [open, query]);
  function choose(option: SearchOption) { onChange(option.value); setOpen(false); setQuery(''); }
  return <div className="search-select">
    <input ref={field} role="combobox" aria-label={label} aria-autocomplete="list" aria-expanded={open} aria-controls={id}
      aria-activedescendant={open && visible[active] ? `${id}-${active}` : undefined}
      autoComplete="off" disabled={disabled} placeholder={placeholder} value={open ? query : selected?.display ?? selected?.label ?? value}
      onFocus={() => { setOpen(true); setQuery(''); setActive(-1); onSearch?.(''); }}
      onClick={() => { if (!open) { setQuery(''); setActive(-1); onSearch?.(''); } setOpen(true); }}
      onBlur={() => { setOpen(false); setQuery(''); }}
      onChange={event => { setQuery(event.target.value); setOpen(true); setActive(-1); onSearch?.(event.target.value); }}
      onKeyDown={event => {
        if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
          event.preventDefault(); setOpen(true); keyboardMove.current = true;
          setActive(index => visible.length ? event.key === 'ArrowDown' ? Math.min(index + 1, visible.length - 1) : index < 0 ? visible.length - 1 : Math.max(0, index - 1) : -1);
        } else if (event.key === 'Enter' && open) {
          event.preventDefault(); if (visible[active]) choose(visible[active]);
        } else if (event.key === 'Escape' && open) { event.preventDefault(); event.stopPropagation(); setOpen(false); setQuery(''); }
      }} />
    {open && <div id={id} className={fitContent ? 'search-select-options search-select-fit' : 'search-select-options'} style={place} role="listbox" aria-label={label} aria-busy={loading} ref={list}>
      {visible.map((option, index) => <div id={`${id}-${index}`} key={option.value} role="option" aria-selected={option.value === value}
        className="search-select-option" data-active={index === active} onMouseEnter={() => setActive(index)}
        onMouseDown={event => event.preventDefault()} onClick={event => { event.preventDefault(); event.stopPropagation(); choose(option); }}>{option.label}</div>)}
      {(loading || !visible.length) && <div className="search-select-status" role="status">{loading ? t('加载中…') : t('没有匹配选项')}</div>}
    </div>}
  </div>;
}
