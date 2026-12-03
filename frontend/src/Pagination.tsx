import { t } from './i18n';

// Pages loop: 上一页 on the first page goes to the last page, 下一页 on the last page goes back to the first.
export function Pagination({ page, total, onChange, disabled = false }: { page: number; total: number; onChange: (page: number) => void; disabled?: boolean }) {
  const pages = Math.max(1, Math.ceil(total / 10));
  return <div className="table-pagination"><button disabled={disabled || pages < 2} onClick={() => onChange(page > 0 ? page - 1 : pages - 1)}>{t('上一页')}</button><span>{t('第 {0} / {1} 页', page + 1, pages)}</span><button disabled={disabled || pages < 2} onClick={() => onChange(page + 1 < pages ? page + 1 : 0)}>{t('下一页')}</button></div>;
}
