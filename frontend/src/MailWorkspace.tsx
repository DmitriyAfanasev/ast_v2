import { useEffect, useRef, useState } from 'react';
import { ApiError, request } from './api';
import './workspace.css';
import './mail.css';

type MailItem = {
  message_id: string; uid: number; status: string; category: string | null;
  sender: string | null; subject: string | null; request_text: string | null;
  response_text: string | null; response_has_pdf: boolean | null;
  listing_url: string | null;
  received_at: string | null; received_at_source: string | null; sent_at: string | null;
  outgoing_state: string | null;
};
type MailPage = { items: MailItem[]; total: number; requests: number; sent: number; needs_attention: number; next_cursor: string | null };
const initialDate = () => {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
};
const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const statuses: Record<string, string> = {
  processing: 'В обработке', queued: 'Ожидает отправки', sending: 'Отправляется',
  sent: 'Ответ отправлен', failed_or_delivery_unknown: 'Нужна проверка',
  classification_uncertain: 'Тип не определён', invalid_message: 'Ошибка чтения', ignored_other: 'Не заявка',
};
function statusFor(item: MailItem) {
  if (item.outgoing_state === 'unknown') return 'failed_or_delivery_unknown';
  if (item.outgoing_state === 'sending') return 'sending';
  return item.status;
}
function displayDate(item: MailItem) {
  if (!item.received_at) return 'Дата не сохранена';
  return `${item.received_at_source === 'observed' ? 'Обработано ' : 'Получено '}${dateFormatter.format(new Date(item.received_at))}`;
}
function listingLink(url: string | null) {
  if (!url) return null;
  try { const parsed = new URL(url); return ['http:', 'https:'].includes(parsed.protocol) ? parsed.href : null; }
  catch { return null; }
}

export default function MailWorkspace() {
  const [day, setDay] = useState(initialDate);
  const [revision, setRevision] = useState(0);
  const [page, setPage] = useState<MailPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [more, setMore] = useState(false);
  const [error, setError] = useState('');
  const [sessionExpired, setSessionExpired] = useState(false);
  const activeDay = useRef(day);

  function url(before?: string) {
    const params = new URLSearchParams({ tz: timeZone, limit: '20' });
    if (day) params.set('day', day);
    if (before) params.set('before', before);
    return `/api/mail/requests?${params}`;
  }
  function changeDay(value: string) { activeDay.current = value; setDay(value); }
  function handleError(value: unknown) {
    if (value instanceof ApiError && value.status === 401) setSessionExpired(true);
    else setError(value instanceof Error ? value.message : 'Не удалось загрузить почтовую историю');
  }
  useEffect(() => {
    const controller = new AbortController();
    activeDay.current = day;
    setLoading(true); setError(''); setPage(null);
    request<MailPage>(url(), { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(value => {
      if (!controller.signal.aborted) handleError(value);
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [day, revision]);

  async function loadMore() {
    if (!page?.next_cursor) return;
    const requestedDay = day;
    setMore(true); setError('');
    try {
      const next = await request<MailPage>(url(page.next_cursor));
      if (activeDay.current !== requestedDay) return;
      setPage(current => current ? { ...next, items: [...current.items, ...next.items.filter(item => !current.items.some(existing => existing.message_id === item.message_id))] } : next);
    } catch (value) { if (activeDay.current === requestedDay) handleError(value); }
    finally { setMore(false); }
  }

  return <main className="workspace"><div className="container workspace-inner">
    <div className="workspace-heading"><div><p className="workspace-kicker"><span/> ДОСТУП АДМИНИСТРАТОРА</p><h1>Почтовые <span>заявки.</span></h1><p>Входящие запросы, ответы и результаты обработки в одном месте.</p></div><a className="workspace-history-link" href="/quote">Мои КП</a></div>
    {sessionExpired && <div className="workspace-notice workspace-notice-error" role="alert">Сессия закончилась. <a href="/auth">Войдите снова</a>.</div>}
    <section className="mail-toolbar" aria-label="Период истории"><div><label htmlFor="mail-day">День получения</label><div className="mail-date-controls"><input id="mail-day" type="date" value={day} onChange={event => changeDay(event.target.value)}/><button className={!day ? 'active' : ''} onClick={() => changeDay('')}>Все даты</button><button onClick={() => changeDay(initialDate())}>Сегодня</button></div><p>Часовой пояс: {timeZone}</p></div><button className="history-refresh" disabled={loading || more || sessionExpired} onClick={() => setRevision(value => value + 1)}>↻ Обновить</button></section>
    <div className="mail-stats" aria-label={day ? 'Статистика за выбранный день' : 'Статистика за всё время'}><div><span>ЗАЯВОК {day ? 'ЗА ДЕНЬ' : 'ВСЕГО'}</span><strong>{page?.requests ?? '—'}</strong></div><div><span>НА ЭТИ ЗАЯВКИ ОТВЕЧЕНО</span><strong>{page?.sent ?? '—'}</strong></div><div><span>ТРЕБУЮТ ПРОВЕРКИ</span><strong>{page?.needs_attention ?? '—'}</strong></div></div>
    <section className="mail-history" aria-labelledby="mail-history-title"><div className="history-heading"><div><p className="workspace-overline">ПОЧТА</p><h2 id="mail-history-title">История обращений</h2><p>{day ? 'Письма, полученные за выбранный день.' : 'Все записи, включая перенесённые без даты.'}</p></div></div>
      {error && <div className="workspace-notice workspace-notice-error" role="alert">{error}</div>}
      <div className="history-card">
        {loading ? <div className="history-empty"><h3>Загружаем историю</h3></div> : page?.items.length ? <><div className="mail-list">{page.items.map(item => {
          const status = statusFor(item);
          const statusClass = status === 'sent' ? 'ready' : status === 'failed_or_delivery_unknown' || status === 'invalid_message' ? 'failed' : status === 'processing' || status === 'sending' ? 'processing' : 'queued';
          return <details className="mail-entry" key={item.message_id}><summary><div className="mail-entry-main"><span className="mail-avatar" aria-hidden="true">✉</span><div><strong>{item.subject || `Старая запись · UID ${item.uid}`}</strong><p>{item.sender || 'Отправитель не сохранён'}</p></div></div><div className="mail-entry-meta"><span>{displayDate(item)}</span><span className={`status-badge status-${statusClass}`}><span/>{statuses[status] ?? status}</span><span className="mail-chevron" aria-hidden="true">⌄</span></div></summary><div className="mail-entry-content"><div><h3>Текст обращения</h3><p className="mail-message">{item.request_text || 'Текст для этой записи не сохранён.'}</p></div><div><h3>{status === 'sent' ? 'Отправленный ответ' : 'Подготовленный ответ'}</h3><p className="mail-message">{item.response_text || (status === 'sent' ? 'Текст ответа для этой записи не сохранён.' : 'Ответ пока не сохранён.')}</p>{item.response_has_pdf && <p className="mail-attachment"><a href={`/api/mail/attachment?${new URLSearchParams({ message_id: item.message_id })}`} target="_blank" rel="noopener noreferrer">{status === 'sent' ? 'Открыть отправленное КП (PDF)' : 'Открыть подготовленное КП (PDF)'}</a></p>}{listingLink(item.listing_url) && <p className="mail-attachment"><a href={listingLink(item.listing_url)!} target="_blank" rel="noopener noreferrer">Открыть объявление</a></p>}{item.sent_at && <p className="mail-sent">Отправлено: {dateFormatter.format(new Date(item.sent_at))}</p>}</div></div></details>;
        })}</div>{page.next_cursor && <div className="history-more"><button disabled={more} onClick={() => void loadMore()}>{more ? 'Загружаем…' : 'Показать ещё'}</button></div>}</> : <div className="history-empty"><div className="empty-icon" aria-hidden="true">✉</div><h3>{error ? 'Не удалось загрузить историю' : 'За этот период записей нет'}</h3><p>{day ? 'Выберите другой день или откройте все даты.' : 'Новые обращения появятся здесь после обработки почты.'}</p></div>}
      </div>
      <p className="history-footnote">Старые записи без даты и классификации не учитываются в количестве заявок за день.</p>
    </section>
  </div></main>;
}
