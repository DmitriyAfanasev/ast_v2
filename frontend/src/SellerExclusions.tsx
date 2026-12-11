import { useEffect, useState, type FormEvent } from 'react';
import { ApiError, request } from './api';
import './seller-exclusions.css';

type Seller = { id: string; name: string };
const endpoint = '/api/mail/seller-exclusions';

function errorMessage(error: unknown) {
  if (error instanceof ApiError && error.status === 401) return 'Сессия истекла. Войдите снова.';
  return error instanceof ApiError ? error.message : 'Не удалось выполнить запрос. Попробуйте ещё раз.';
}

export default function SellerExclusions() {
  const [sellers, setSellers] = useState<Seller[] | null>(null);
  const [name, setName] = useState('');
  const [editing, setEditing] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    request<Seller[]>(endpoint, { signal: controller.signal })
      .then(setSellers)
      .catch(value => { if (!controller.signal.aborted) setError(errorMessage(value)); });
    return () => controller.abort();
  }, [revision]);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !name.trim()) return;
    setBusy(true); setError('');
    try {
      const seller = await request<Seller>(editing ? `${endpoint}/${editing}` : endpoint, {
        method: editing ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name.trim() }),
      });
      setSellers(current => [...(current ?? []).filter(item => item.id !== seller.id), seller]
        .sort((a, b) => a.name.localeCompare(b.name, 'ru')));
      setName(''); setEditing(null);
    } catch (value) { setError(errorMessage(value)); }
    finally { setBusy(false); }
  }

  async function remove(seller: Seller) {
    if (busy) return;
    setBusy(true); setError('');
    try {
      await request<void>(`${endpoint}/${seller.id}`, { method: 'DELETE' });
      setSellers(current => current?.filter(item => item.id !== seller.id) ?? []);
      if (editing === seller.id) { setEditing(null); setName(''); }
    } catch (value) { setError(errorMessage(value)); }
    finally { setBusy(false); }
  }

  return <section className="seller-exclusions" aria-labelledby="seller-exclusions-title">
    <h2 id="seller-exclusions-title">Исключённые продавцы</h2>
    <p>Общий список для почтового подбора. Название сравнивается целиком, без учёта регистра.</p>
    {error && <div className="workspace-notice workspace-notice-error" role="alert">{error}</div>}
    {sellers === null ? (error
      ? <button type="button" onClick={() => setRevision(value => value + 1)}>Повторить загрузку</button>
      : <p role="status">Загружаем список…</p>) : <>
      {sellers.length === 0 ? <p>Список пока пуст.</p> : <ul>
        {sellers.map(seller => <li key={seller.id}>
          <span>{seller.name}</span>
          <div className="seller-actions">
            <button type="button" disabled={busy} onClick={() => { setEditing(seller.id); setName(seller.name); setError(''); }}>Изменить<span className="seller-sr-only"> {seller.name}</span></button>
            <button type="button" disabled={busy} onClick={() => void remove(seller)}>Удалить<span className="seller-sr-only"> {seller.name}</span></button>
          </div>
        </li>)}
      </ul>}
      <form onSubmit={save}>
        <label htmlFor="seller-name">{editing ? 'Изменить название продавца' : 'Название продавца'}</label>
        <div className="seller-form-controls">
          <input id="seller-name" value={name} onChange={event => setName(event.target.value)} maxLength={200} required disabled={busy}/>
          <button type="submit" className="button orange" disabled={busy || !name.trim()}>{editing ? 'Сохранить' : 'Добавить'}</button>
          {editing && <button type="button" disabled={busy} onClick={() => { setEditing(null); setName(''); setError(''); }}>Отмена</button>}
        </div>
      </form>
    </>}
  </section>;
}
