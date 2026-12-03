// List pages: action buttons are right-aligned, and the 操作 heading starts at the left edge of the widest button
// group in its table. The width is measured from the rendered rows and kept in --actions-width on the table.
function align() {
  document.querySelectorAll<HTMLTableElement>('table.reports-table').forEach(table => {
    let width = 0;
    table.querySelectorAll<HTMLElement>('tbody .report-actions').forEach(group => {
      const first = group.firstElementChild, last = group.lastElementChild;
      if (first && last) width = Math.max(width, last.getBoundingClientRect().right - first.getBoundingClientRect().left);
    });
    const value = width > 0 ? `${Math.ceil(width)}px` : '';
    if (table.style.getPropertyValue('--actions-width') !== value) table.style.setProperty('--actions-width', value);
  });
}

let pending = 0;
const schedule = () => { if (!pending) pending = requestAnimationFrame(() => { pending = 0; align(); }); };
new MutationObserver(schedule).observe(document.documentElement, { childList: true, subtree: true });
addEventListener('resize', schedule);
