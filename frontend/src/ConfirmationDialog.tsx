import { useEffect, useRef } from 'react';
import './confirmation-dialog.css';

type Props = {
  title: string;
  message: string;
  confirmLabel: string;
  busy: boolean;
  error?: string;
  danger?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
};

export default function ConfirmationDialog({ title, message, confirmLabel, busy, error, danger, onConfirm, onCancel }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);

  useEffect(() => {
    const modal = dialog.current;
    const opener = document.activeElement;
    modal?.showModal();
    cancel.current?.focus();
    return () => {
      modal?.close();
      if (opener instanceof HTMLElement && opener.isConnected) opener.focus();
    };
  }, []);

  return <dialog ref={dialog} className="confirmation-dialog" aria-labelledby="confirmation-title"
    aria-describedby="confirmation-message" aria-busy={busy}
    onClick={event => {
      if (busy || event.target !== event.currentTarget) return;
      const bounds = event.currentTarget.getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) onCancel();
    }}
    onCancel={event => { event.preventDefault(); if (!busy) onCancel(); }}>
    <h2 id="confirmation-title">{title}</h2>
    <p id="confirmation-message">{message}</p>
    {error && <div role="alert" className="workspace-notice workspace-notice-error">{error}</div>}
    <div className="confirmation-actions">
      <button ref={cancel} type="button" className="button light" disabled={busy} onClick={onCancel}>Отмена</button>
      <button type="button" className={`button ${danger ? 'danger' : 'orange'}`} disabled={busy} onClick={onConfirm}>
        {busy ? 'Сохраняем…' : confirmLabel}
      </button>
    </div>
  </dialog>;
}
