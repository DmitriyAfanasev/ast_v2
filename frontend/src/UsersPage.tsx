import { useEffect, useRef, useState, type FormEvent } from 'react';
import { ApiError, request } from './api';
import type { AccountProfile } from './auth';
import Icon from './WorkspaceIcon';
import ConfirmationDialog from './ConfirmationDialog';
import './users.css';

type ManagedUser = {
  id: string;
  email: string;
  active: boolean;
  email_confirmed: boolean;
  created_at: string;
  profile: AccountProfile;
  roles: string[];
  quotes_total: number;
  quotes_month: number;
};
type UsersResponse = { items: ManagedUser[]; total: number };
const endpoint = '/api/admin/users';
const pageSize = 20;
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Samara', dateStyle: 'medium' });

function userName(user: ManagedUser) {
  return [user.profile.last_name, user.profile.first_name, user.profile.middle_name].filter(Boolean).join(' ') || 'Имя не указано';
}

function UserDetails({ user, currentUserId, busy, error, onClose, onChangeAccess }: {
  user: ManagedUser;
  currentUserId: string;
  busy: boolean;
  error: string;
  onClose: () => void;
  onChangeAccess: () => Promise<boolean>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [confirming, setConfirming] = useState(false);
  useEffect(() => {
    const modal = dialog.current;
    const opener = document.activeElement;
    modal?.showModal();
    modal?.querySelector('h2')?.focus();
    return () => {
      modal?.close();
      if (opener instanceof HTMLElement) opener.focus();
    };
  }, []);
  return <><dialog ref={dialog} className="user-details" aria-labelledby="user-details-title"
    onClick={event => {
      if (busy || event.target !== event.currentTarget) return;
      const bounds = event.currentTarget.getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) onClose();
    }}
    onCancel={event => { event.preventDefault(); if (!busy) onClose(); }}>
    <div className="user-details-heading">
      <h2 id="user-details-title" tabIndex={-1}>{userName(user)}</h2>
      <button type="button" className="user-details-close" aria-label="Закрыть" disabled={busy} onClick={onClose}><Icon name="close"/></button>
    </div>
    <span className={`user-status ${user.active ? '' : 'is-blocked'}`}>{user.active ? 'Активен' : 'Заблокирован'}</span>
    <p className="user-details-email">{user.email}</p>
    {error && !confirming && <div role="alert" className="workspace-notice workspace-notice-error">{error}</div>}
    <dl>
      <div><dt>Телефон</dt><dd>{user.profile.phone || '—'}</dd></div>
      <div><dt>Telegram</dt><dd>{user.profile.telegram || '—'}</dd></div>
      <div><dt>MAX</dt><dd>{user.profile.max_contact || '—'}</dd></div>
      <div><dt>Регистрация</dt><dd>{dateFormatter.format(new Date(user.created_at))}</dd></div>
      <div><dt>Email подтверждён</dt><dd>{user.email_confirmed ? 'Да' : 'Нет'}</dd></div>
      <div><dt>Роли</dt><dd>{user.roles.map(role => role === 'admin' ? 'Администратор' : role === 'user' ? 'Пользователь' : role).join(', ') || '—'}</dd></div>
      <div><dt>КП за всё время</dt><dd className="user-count">{user.quotes_total}</dd></div>
      <div><dt>КП за месяц</dt><dd className="user-count">{user.quotes_month}</dd></div>
    </dl>
    <div className="user-details-footer"><button type="button" className="button light"
      disabled={busy || user.id === currentUserId} onClick={() => setConfirming(true)}>
      {busy ? 'Сохраняем…' : user.active ? 'Заблокировать' : 'Разблокировать'}
    </button>{user.id === currentUserId && <span>Ваш аккаунт</span>}</div>

  </dialog>
    {confirming && <ConfirmationDialog
      title={user.active ? 'Заблокировать пользователя?' : 'Разблокировать пользователя?'}
      message={user.active
        ? `${user.email} потеряет доступ к аккаунту. Все сессии пользователя будут завершены.`
        : `${user.email} снова сможет войти в аккаунт и создавать КП.`}
      confirmLabel={user.active ? 'Заблокировать' : 'Разблокировать'}
      danger={user.active} busy={busy} error={error}
      onCancel={() => setConfirming(false)}
      onConfirm={() => { void onChangeAccess().then(success => { if (success) setConfirming(false); }); }}/>}
  </>;
}

export default function UsersPage({ currentUserId }: { currentUserId: string }) {
  const [data, setData] = useState<UsersResponse | null>(null);
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [page, setPage] = useState(1);
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState('');
  const [accessError, setAccessError] = useState('');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [activeFilter, setActiveFilter] = useState('');
  const [confirmedFilter, setConfirmedFilter] = useState('');
  const selectedUser = data?.items.find(user => user.id === selectedId);

  function errorMessage(value: unknown) {
    return (value instanceof ApiError && value.status === 401
      ? 'Сессия истекла. Войдите снова.'
      : value instanceof ApiError ? value.message : 'Не удалось выполнить запрос. Попробуйте ещё раз.');
  }

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError('');
    const params = new URLSearchParams({ query: search, offset: String((page - 1) * pageSize), limit: String(pageSize) });
    if (activeFilter) params.set('active', activeFilter);
    if (confirmedFilter) params.set('email_confirmed', confirmedFilter);
    request<UsersResponse>(`${endpoint}?${params}`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(value => { if (!controller.signal.aborted) setError(errorMessage(value)); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [search, page, revision, activeFilter, confirmedFilter]);

  function submitSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSearch(query.trim());
    setPage(1);
    setRevision(value => value + 1);
  }

  async function changeAccess(user: ManagedUser) {
    if (busy) return false;
    setBusy(user.id);
    setAccessError('');
    try {
      const result = await request<{ active: boolean }>(`${endpoint}/${user.id}/access`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ active: !user.active }),
      });
      setData(current => current && ({ ...current, items: current.items.map(item => item.id === user.id ? { ...item, active: result.active } : item) }));
    } catch (value) { setAccessError(errorMessage(value)); return false; }
    finally { setBusy(null); }
    return true;
  }

  return <main className="workspace"><div className="container workspace-inner users-page">
    <div className="workspace-heading"><div>
      <h1>Пользователи</h1>
      <p>Профили, запросы на создание КП и управление доступом.</p>
    </div></div>
    <form className="users-search" onSubmit={submitSearch}>
      <input type="search" aria-label="Поиск пользователей" placeholder="Email, ФИО, телефон или мессенджер"
        maxLength={200} value={query} onChange={event => setQuery(event.target.value)} disabled={busy !== null}/>
      <button className="button light" disabled={busy !== null}>Найти</button>
    </form>
    <div className="users-filters">
      <label>Статус аккаунта<select aria-label="Статус аккаунта" value={activeFilter} onChange={event => { setActiveFilter(event.target.value); setPage(1); }} disabled={busy !== null}>
        <option value="">Все</option><option value="true">Активные</option><option value="false">Заблокированные</option>
      </select></label>
      <label>Подтверждение почты<select aria-label="Подтверждение почты" value={confirmedFilter} onChange={event => { setConfirmedFilter(event.target.value); setPage(1); }} disabled={busy !== null}>
        <option value="">Все</option><option value="true">Подтверждена</option><option value="false">Не подтверждена</option>
      </select></label>
    </div>
    {error && <div role="alert" className="workspace-notice workspace-notice-error">{error}
      <button className="text-button" onClick={() => setRevision(value => value + 1)}>Обновить список</button>
    </div>}
    <p className="users-help">Найдено: {data?.total ?? '…'}. КП за месяц — текущий календарный месяц, время Самары. Учитываются созданные заявки с любым результатом.</p>
    {loading ? <p role="status">Загружаем пользователей…</p> : !error || data ? <>
      {data?.items.length === 0 && <p role="status">Пользователи не найдены.</p>}
      <ul className="users-list history-card" aria-label="Пользователи">
        {data?.items.map(user => <li key={user.id}>
          <button type="button" className="user-row" aria-haspopup="dialog" onClick={() => { setSelectedId(user.id); setAccessError(''); }}>
            <span className="user-row-identity"><strong>{userName(user)}</strong><span>{user.email}</span></span>
            <span className="user-row-date"><span>Регистрация</span><time dateTime={user.created_at}>{dateFormatter.format(new Date(user.created_at))}</time></span>
            <span className={`user-status ${user.active ? '' : 'is-blocked'}`}>{user.active ? 'Активен' : 'Заблокирован'}</span>
            <span className="user-row-count"><strong>{user.quotes_total}</strong><span>КП всего</span></span>
            <span className="user-row-count"><strong>{user.quotes_month}</strong><span>за месяц</span></span>
            <Icon name="external"/>
          </button>
        </li>)}
      </ul>
    </> : null}
    {data && (page > 1 || data.total > pageSize) && <nav className="history-more history-pagination" aria-label="Страницы пользователей">
      <button disabled={loading || busy !== null || page === 1} onClick={() => setPage(value => value - 1)}>Назад</button>
      <span>Страница {page} из {Math.max(1, Math.ceil(data.total / pageSize))}</span>
      <button disabled={loading || busy !== null || page * pageSize >= data.total} onClick={() => setPage(value => value + 1)}>Вперёд</button>
    </nav>}
    {selectedUser && <UserDetails user={selectedUser} currentUserId={currentUserId}
      busy={busy !== null} error={accessError} onClose={() => { setSelectedId(null); if (activeFilter && String(selectedUser.active) !== activeFilter) { setPage(1); setRevision(value => value + 1); } }}
      onChangeAccess={() => changeAccess(selectedUser)}/>}
  </div></main>;
}
