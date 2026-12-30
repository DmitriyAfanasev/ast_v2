import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, request } from './api';
import Icon from './WorkspaceIcon';
import './seller-exclusions.css';

const matchLabels = {
  exact: 'Точное совпадение',
  word_prefix: 'Начинается с целого слова',
};
type MatchType = keyof typeof matchLabels;
type Seller = { id: string; name: string; match_type: MatchType };
const endpoint = '/api/mail/seller-exclusions';

function errorMessage(error: unknown) {
  if (error instanceof ApiError && error.status === 401) return 'Сессия истекла. Войдите снова.';
  return error instanceof ApiError ? error.message : 'Не удалось выполнить запрос. Попробуйте ещё раз.';
}

export default function SellerExclusions() {
  const [sellers, setSellers] = useState<Seller[] | null>(null);
  const [query, setQuery] = useState('');
  const inputRef = useRef<HTMLInputElement>(null);
  const [name, setName] = useState('');
  const [matchType, setMatchType] = useState<MatchType>('exact');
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

  function resetForm() {
    setName('');
    setMatchType('exact');
    setEditing(null);
    setError('');
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || !name.trim()) return;
    setBusy(true); setError('');
    try {
      const seller = await request<Seller>(editing ? `${endpoint}/${editing}` : endpoint, {
        method: editing ? 'PUT' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name.trim(), match_type: matchType }),
      });
      setSellers(current => [...(current ?? []).filter(item => item.id !== seller.id), seller]
        .sort((a, b) => a.name.localeCompare(b.name, 'ru')));
      resetForm(); setQuery('');
    } catch (value) { setError(errorMessage(value)); }
    finally { setBusy(false); }
  }

  async function remove(seller: Seller) {
    if (busy) return;
    setBusy(true); setError('');
    try {
      await request<void>(`${endpoint}/${seller.id}`, { method: 'DELETE' });
      setSellers(current => current?.filter(item => item.id !== seller.id) ?? []);
      if (editing === seller.id) resetForm();
    } catch (value) { setError(errorMessage(value)); }
    finally { setBusy(false); }
  }

  const search = query.trim().toLocaleLowerCase('ru');
  const filtered = sellers?.filter(seller => seller.name.toLocaleLowerCase('ru').includes(search)) ?? [];

  function edit(seller: Seller) {
    setEditing(seller.id);
    setName(seller.name);
    setMatchType(seller.match_type);
    setError('');
    inputRef.current?.focus();
  }

  return <section className="seller-exclusions" aria-labelledby="seller-exclusions-title">
    <div className="workspace-heading">
      <div>
        <h1 id="seller-exclusions-title">Исключённые продавцы</h1>
        <p>При подборе по почте пропускаем объявления продавцов из этого списка.</p>
      </div>
    </div>
    {error && <div className="workspace-notice workspace-notice-error" role="alert">{error}</div>}
    {sellers === null ? (error
      ? <button className="button light" type="button" onClick={() => setRevision(value => value + 1)}>Повторить загрузку</button>
      : <p role="status">Загружаем список…</p>) : <>
      <form className="work-panel" onSubmit={save}>
        <div className="seller-form-controls">
          <div className="seller-name-field">
            <label htmlFor="seller-name">{editing ? 'Изменить название продавца' : 'Название продавца'}</label>
            <input ref={inputRef} id="seller-name" value={name} onChange={event => setName(event.target.value)}
              placeholder="Как в объявлении" aria-describedby="seller-help" maxLength={200} required disabled={busy}/>
          </div>
          <div className="seller-match-field">
            <label htmlFor="seller-match">Тип совпадения</label>
            <select id="seller-match" value={matchType} disabled={busy} aria-describedby="seller-help"
              onChange={event => setMatchType(event.target.value as MatchType)}>
              {Object.entries(matchLabels).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </div>
          <button type="submit" className="button orange" disabled={busy || !name.trim()}>
            <Icon name={editing ? 'check' : 'plus'}/>{editing ? 'Сохранить' : 'Добавить'}
          </button>
          {editing && <button className="button light" type="button" disabled={busy}
            onClick={resetForm}>Отмена</button>}
        </div>
        <p id="seller-help" aria-live="polite">{matchType === 'exact'
          ? 'Название должно совпадать целиком. Регистр букв не важен.'
          : 'Например, «Атлас» исключит «Атлас», «Атлас Сочи» и «Атлас-Авто». «Атласный» и «АвтоАтлас» останутся в подборе.'}</p>
      </form>
      <div className="history-heading">
        <h2>Список исключений <span>{sellers.length}</span></h2>
        {sellers.length > 0 && <label className="seller-search">
          <Icon name="search"/>
          <input type="search" aria-label="Поиск по названию" placeholder="Поиск по названию"
            value={query} onChange={event => setQuery(event.target.value)}/>
        </label>}
      </div>
      <div className="history-card">
        {filtered.length === 0 ? <div className="history-empty" role="status">
          <div className="empty-icon"><Icon name={search ? 'search' : 'store'}/></div>
          <h3>{sellers.length ? 'Совпадений нет' : 'Список пока пуст'}</h3>
          {sellers.length ? <button type="button" className="text-button empty-link" onClick={() => setQuery('')}>Сбросить поиск</button>
            : <p>Введите название продавца выше, чтобы исключить его объявления из подбора.</p>}
        </div> : <ul>
          {filtered.map(seller => <li key={seller.id} className={editing === seller.id ? 'is-editing' : undefined}>
            <span><Icon name="store"/><span>{seller.name}<small>{matchLabels[seller.match_type]}</small></span></span>
            <div className="seller-actions">
              <button type="button" disabled={busy} onClick={() => edit(seller)} aria-label={`Изменить ${seller.name}`}>
                <Icon name="edit"/>Изменить
              </button>
              <button type="button" disabled={busy} onClick={() => void remove(seller)} aria-label={`Удалить ${seller.name}`}>
                <Icon name="trash"/>Удалить
              </button>
            </div>
          </li>)}
        </ul>}
      </div>
    </>}
  </section>;
}
