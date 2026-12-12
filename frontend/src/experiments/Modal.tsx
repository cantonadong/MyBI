import { useEffect, useRef, type ReactNode } from 'react';

// Modal dialog (`<dialog className="modal">`, opened with showModal so Esc and the global Y / N / Enter keys work).
export function Modal({ label, onClose, className = '', children }: { label: string; onClose: () => void; className?: string; children: ReactNode }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { const node = dialog.current; if (node && !node.open) node.showModal(); return () => { if (node?.open) node.close(); }; }, []);
  return <dialog ref={dialog} className={`modal exp-dialog ${className}`} aria-label={label} onCancel={event => { event.preventDefault(); onClose(); }}>{children}</dialog>;
}
