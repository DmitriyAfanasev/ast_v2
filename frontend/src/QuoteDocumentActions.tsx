import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, request } from './api';
import Icon from './WorkspaceIcon';

type QuoteEquipment = { equipment: string[]; version: string };

type EquipmentDialogProps = {
  quoteId: string;
  vehicle: string | null;
  onClose: () => void;
  onSaved: (count: number) => void;
  onSessionExpired: (expired: true) => void;
};

function EquipmentDialog({ quoteId, vehicle, onClose, onSaved, onSessionExpired }: EquipmentDialogProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const title = useRef<HTMLHeadingElement>(null);
  const [version, setVersion] = useState('');
  const [text, setText] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const path = `/api/quotes/${quoteId}/equipment`;

  useEffect(() => {
    const modal = dialog.current;
    modal?.showModal();
    title.current?.focus();
    return () => modal?.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    request<QuoteEquipment>(path, { signal: controller.signal }).then(result => {
      if (controller.signal.aborted) return;
      setVersion(result.version);
      setText(result.equipment.join('\n'));
    }).catch((failure: unknown) => {
      if (controller.signal.aborted) return;
      if (failure instanceof ApiError && failure.status === 401) onSessionExpired(true);
      setError(failure instanceof Error ? failure.message : 'Не удалось загрузить оснащение.');
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [path, onSessionExpired]);

  function close() {
    dialog.current?.close();
    onClose();
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!version || saving) return;
    const equipment = text.split(/\r?\n/).map(item => item.trim()).filter(Boolean);
    if (equipment.length > 16 || equipment.some(item => [...item].length > 200)) {
      setError('Укажите не более 16 опций, до 200 символов в каждой.');
      return;
    }
    setSaving(true);
    setError('');
    try {
      const result = await request<QuoteEquipment>(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ equipment, version }),
      });
      onSaved(result.equipment.length);
      close();
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 401) onSessionExpired(true);
      setError(failure instanceof Error ? failure.message : 'Не удалось сохранить оснащение.');
    } finally { setSaving(false); }
  }

  return (
    <dialog
      ref={dialog}
      className="quote-equipment-editor"
      aria-labelledby="edit-quote-title"
      onCancel={event => {
        event.preventDefault();
        if (!saving) close();
      }}
    >
      <form onSubmit={save} aria-busy={loading || saving}>
        <h2 ref={title} id="edit-quote-title" tabIndex={-1}>Редактировать оснащение</h2>
        {vehicle && <p className="quote-editor-vehicle">{vehicle}</p>}
        {loading && <p role="status">Загружаем оснащение…</p>}
        {version && <>
          <label htmlFor="edit-quote-equipment">Опции автомобиля</label>
          <p id="edit-quote-help">Укажите каждую опцию с новой строки.</p>
          <textarea
            id="edit-quote-equipment"
            aria-describedby="edit-quote-help"
            rows={7}
            value={text}
            disabled={saving}
            placeholder={'Панорамная крыша\nКамера кругового обзора'}
            onChange={event => setText(event.target.value)}
          />
        </>}
        {error && <p className="workspace-form-error" role="alert">{error}</p>}
        <div className="quote-editor-actions">
          <button type="button" className="history-refresh" disabled={saving} onClick={close}>Отмена</button>
          <button type="submit" className="button orange" disabled={!version || saving}>
            {saving ? 'Сохраняем…' : 'Сохранить в PDF'}
          </button>
        </div>
      </form>
    </dialog>
  );
}

type QuoteDocumentActionsProps = Omit<EquipmentDialogProps, 'onClose'> & {
  equipmentCount: number | undefined;
  sessionExpired: boolean;
};

export default function QuoteDocumentActions({ equipmentCount, sessionExpired, ...editor }: QuoteDocumentActionsProps) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const menu = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const { quoteId, vehicle } = editor;
  const menuId = `quote-actions-${quoteId}`;

  useEffect(() => {
    if (!menuOpen) return;
    function dismiss(event: PointerEvent) {
      if (event.target instanceof Node && !menu.current?.contains(event.target)) setMenuOpen(false);
    }
    document.addEventListener('pointerdown', dismiss);
    return () => document.removeEventListener('pointerdown', dismiss);
  }, [menuOpen]);

  return (
    <div className="quote-document-actions">
      <div className="quote-document-links">
        <a className="pdf-link" href={`/api/quotes/${quoteId}/pdf`} target="_blank" rel="noopener noreferrer">
          <Icon name="document"/> Открыть PDF <Icon name="external"/>
        </a>
        <div
          ref={menu}
          className="quote-actions-menu"
          onBlur={event => {
            if (!event.currentTarget.contains(event.relatedTarget)) setMenuOpen(false);
          }}
          onKeyDown={event => {
            if (event.key === 'Escape' && menuOpen) {
              event.stopPropagation();
              setMenuOpen(false);
              trigger.current?.focus();
            }
          }}
        >
          <button
            ref={trigger}
            type="button"
            className="quote-actions-trigger"
            aria-label={vehicle ? `Действия с PDF — ${vehicle}` : 'Действия с PDF'}
            aria-expanded={menuOpen}
            aria-controls={menuId}
            disabled={sessionExpired}
            onClick={() => setMenuOpen(open => !open)}
          >
            <Icon name="more"/>
          </button>
          <div className="quote-actions-dropdown" id={menuId} hidden={!menuOpen}>
            <button type="button" onClick={() => {
              trigger.current?.focus();
              setMenuOpen(false);
              setEditing(true);
            }}>
              <Icon name="edit"/> Редактировать оснащение
            </button>
          </div>
        </div>
      </div>
      {equipmentCount !== undefined && equipmentCount < 8 && (
        <span className={`quote-equipment-warning ${equipmentCount < 6 ? 'is-low' : 'is-fair'}`}>
          <Icon name={equipmentCount < 6 ? 'alert' : 'info'}/>
          <span>
            {equipmentCount === 0 ? 'Оснащение не заполнено'
              : equipmentCount < 6 ? `Мало опций · ${equipmentCount} из 8`
              : `Удовлетворительно · ${equipmentCount} из 8. Можно добавить ещё`}
          </span>
        </span>
      )}
      {editing && <EquipmentDialog {...editor} onClose={() => setEditing(false)}/>}
    </div>
  );
}
