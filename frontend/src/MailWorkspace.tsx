import { useEffect, useRef, useState } from 'react';
import { ApiError, request } from './api';
import HistoryPagination from './HistoryPagination';
import MailCalculation, { type OfferCalculation } from './MailCalculation';
import MailComparison from './MailComparison';
import MailFollowup, { FollowupBadge, followupFilters, type Followup } from './MailFollowup';
import MailOfferReview, { type ListingPick, type OfferBatch, type ReviewGroup } from './MailOfferReview';
import MailSearchParameters, { type SearchParameters } from './MailSearchParameters';
import { elapsed, pollVisible, useHistoryClock } from './historyTiming';
import Icon from './WorkspaceIcon';
import './mail.css';

type MailStage = 'classifying' | 'extracting_request' | 'searching' | 'loading_listings'
  | 'analyzing_listings' | 'preparing_photos' | 'creating_pdf' | 'preparing_reply';
type ProviderState = 'searching' | 'done' | 'failed';
const sellerTypes = {
  official_dealer: 'Официальный дилер',
  business: 'Юрлицо или ИП',
  individual: 'Физлицо',
  unknown: 'Не определён',
} as const;

type SearchResult = { count: number | null; failure: string | null };
type MailItem = SearchParameters & {
  message_id: string; uid: number; status: string; category: string | null;
  sender: string | null; subject: string | null; request_text: string | null;
  response_text: string | null; response_has_pdf: boolean | null;
  listing_url: string | null;
  seller_type?: keyof typeof sellerTypes | null;
  calculation?: OfferCalculation | null;
  processing_error: string | null;
  review_groups?: ReviewGroup[];
  manual_preview?: OfferBatch | null;
  processing_stage: MailStage | null;
  search_providers: Record<string, ProviderState> | null;
  search_results?: Record<string, SearchResult> | null;
  has_comparison?: boolean;
  processing_started_at: string | null;
  processing_finished_at: string | null;
  search_started_at: string | null;
  search_finished_at: string | null;
  received_at: string | null; received_at_source: string | null; sent_at: string | null;
  outgoing_state: string | null;
  followup?: Followup | null;
  manager_email?: string | null;
};
type MailPage = { items: MailItem[]; total: number; requests: number; sent: number; needs_attention: number; next_cursor: string | null };
const initialDate = () => {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
};
const timeZone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'long', year: 'numeric', hour: '2-digit', minute: '2-digit' });
const receivedFormatter = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric' });
const clockFormatter = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' });
const statuses: Record<string, string> = {
  pending_processing: 'Ожидает обработки', processing: 'В обработке', queued: 'Ожидает отправки', sending: 'Отправляется',
  sent: 'Ответ отправлен', failed_or_delivery_unknown: 'Нужна проверка',
  no_offer: 'Поиск завершён', cancelled: 'Поиск отменён',
  classification_uncertain: 'Тип не определён', invalid_message: 'Ошибка чтения', ignored_other: 'Не заявка',
};
const stageLabels: Record<MailStage, string> = {
  classifying: 'Определяем тип обращения',
  extracting_request: 'Извлекаем параметры автомобиля',
  searching: 'Ищем объявления',
  loading_listings: 'Загружаем карточки объявлений',
  analyzing_listings: 'Сравниваем объявления',
  preparing_photos: 'Подготавливаем фото',
  creating_pdf: 'Создаём PDF',
  preparing_reply: 'Готовим ответ',
};
const providerLabels: Record<string, string> = { auto_ru: 'Авто.ру', drom: 'Дром', avito: 'Авито', codex: 'Codex', avtonika: 'Автоника (Авито)' };
const providerStates: Record<ProviderState, string> = {
  searching: 'идёт поиск', done: 'поиск завершён', failed: 'ошибка поиска',
};
type HistoryFilters = { day: string; dayTo: string; status: string; followup: string };
function initialFilters(): HistoryFilters {
  const selected = new URLSearchParams(window.location.search).get('followup');
  const followup = selected && Object.hasOwn(followupFilters, selected) ? selected : '';
  return {day: followup ? '' : initialDate(), dayTo: '', status: '', followup};
}

function mailHistoryUrl({day, dayTo, status, followup}: HistoryFilters, before?: string | null) {
  const params = new URLSearchParams({ tz: timeZone, limit: '20' });
  if (day) params.set('day', day);
  if (dayTo) params.set('day_to', dayTo);
  if (status) params.set('status', status);
  if (followup) params.set('followup', followup);
  if (before) params.set('before', before);
  return `/api/mail/requests?${params}`;
}

const failureLabels: Record<string, string> = {
  access_restricted: 'доступ ограничен', timeout: 'истекло время ожидания',
  provider_unavailable: 'площадка недоступна', load_or_parse_failed: 'не удалось разобрать выдачу',
  browser_failed: 'сбой браузера', html_too_large: 'слишком большой ответ',
  http_status_unknown: 'неизвестный ответ сервера', http_unavailable: 'ошибка подключения',
  access_challenge: 'проверка доступа', listing_missing: 'объявление недоступно',
  not_html: 'неожиданный формат ответа',
};

function searchOutcome(result: SearchResult) {
  const count = result.count === 0 ? 'пустая выдача' : result.count !== null ? `найдено ${result.count}` : '';
  if (!result.failure) return count;
  const code = /^request_rejected_http_(\d{3})$/.exec(result.failure);
  const reason = code ? `HTTP ${code[1]}` : failureLabels[result.failure] ?? 'ошибка поиска';
  return count ? `${count}, был сбой (${reason})` : reason;
}

function providerProgress(item: MailItem) {
  return Object.entries(item.search_providers ?? {}).map(([provider, state]) => {
    const result = item.search_results?.[provider];
    const outcome = result && state !== 'searching' ? searchOutcome(result) : providerStates[state];
    return `${providerLabels[provider] ?? provider} — ${outcome}`;
  }).join(' · ');
}

function MailProgress({ item, now }: { item: MailItem; now: number }) {
  const active = item.status === 'processing';
  const preparing = item.processing_started_at && (active || item.processing_finished_at);
  const searching = item.search_started_at && (active || item.search_finished_at);
  const earlierSearch = item.search_started_at && item.processing_started_at
    && Date.parse(item.search_started_at) < Date.parse(item.processing_started_at);
  const providers = active ? providerProgress(item) : '';
  if (!preparing && !searching && !(active && item.processing_stage)) return null;

  return <div className="mail-progress">
    {active && item.processing_stage && <strong>{stageLabels[item.processing_stage]}</strong>}
    {providers && <span>{providers}</span>}
    <span className="mail-timing">
      {preparing && item.processing_started_at && <span title="С начала обработки заявки до подготовки ответа или завершения работы. Включает поиск, проверку карточек, фото и PDF.">
        {earlierSearch ? 'Последняя обработка' : 'Вся обработка'}: {elapsed(item.processing_started_at, item.processing_finished_at, now)}
      </span>}
      {searching && item.search_started_at && <span title="От начала поиска до перехода к подготовке фото или ответа. Повторные проверки после этого входят в общее время.">
        {earlierSearch ? 'Предыдущий поиск' : preparing ? 'Из неё поиск' : 'Поиск'}: {elapsed(item.search_started_at, item.search_finished_at, now)}
      </span>}
    </span>
  </div>;
}

function statusFor(item: MailItem) {
  if (item.outgoing_state === 'unknown') return 'failed_or_delivery_unknown';
  if (item.outgoing_state === 'sending') return 'sending';
  return item.status;
}
function attentionReason(item: MailItem) {
  if (item.processing_error) return item.processing_error;
  if (item.outgoing_state === 'unknown') return 'Почтовый сервер не подтвердил отправку ответа.';
  if (['no_offer', 'failed_or_delivery_unknown', 'invalid_message', 'classification_uncertain'].includes(item.status)) {
    return 'Причина для этой записи не сохранена.';
  }
  return null;
}
function displayDate(item: MailItem) {
  if (!item.received_at) return 'Дата не сохранена';
  const date = new Date(item.received_at);
  return <time dateTime={item.received_at}>
    {receivedFormatter.format(date)}{' '}
    <span>{item.received_at_source === 'observed' ? 'Обработано' : 'Получено'} в {clockFormatter.format(date)}</span>
  </time>;
}
function listingLink(url: string | null) {
  if (!url) return null;
  try { const parsed = new URL(url); return ['http:', 'https:'].includes(parsed.protocol) ? parsed.href : null; }
  catch { return null; }
}

function linkedText(reason: string) {
  return reason.split(/(https:\/\/(?:auto\.ru|auto\.drom\.ru|www\.avito\.ru)\/[^\s,]+)/g).map((part, index) => {
    const url = index % 2 === 1 ? listingLink(part) : null;
    return url ? <a key={index} href={url} target="_blank" rel="noopener noreferrer">Открыть объявление</a> : part;
  });
}

type ReviewAction = { picks: ListingPick[] } | { preview_id: string };

export default function MailWorkspace() {
  const [filters, setFilters] = useState(initialFilters);
  const {day, dayTo} = filters;
  const [revision, setRevision] = useState(0);
  const [page, setPage] = useState<MailPage | null>(null);
  const [pageCursors, setPageCursors] = useState<(string | null)[]>([null]);
  const [loading, setLoading] = useState(true);
  const [navigating, setNavigating] = useState(false);
  const [error, setError] = useState('');
  const [pollError, setPollError] = useState(false);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [busyMessageId, setBusyMessageId] = useState<string | null>(null);
  const [actionError, setActionError] = useState('');
  const [actionNotice, setActionNotice] = useState('');
  const historyRequest = useRef<AbortController | null>(null);

  function changeFilters(changes: Partial<HistoryFilters>) {
    historyRequest.current?.abort();
    setActionError('');
    setActionNotice('');
    setFilters(current => ({...current, ...changes}));
  }
  function handleError(value: unknown) {
    if (value instanceof ApiError && value.status === 401) setSessionExpired(true);
    else setError(value instanceof Error ? value.message : 'Не удалось загрузить почтовую историю');
  }
  useEffect(() => {
    const controller = new AbortController();
    historyRequest.current = controller;
    setLoading(true); setError(''); setPollError(false); setPage(null);
    setPageCursors([null]);
    setNavigating(false);
    request<MailPage>(mailHistoryUrl(filters), { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(value => {
      if (!controller.signal.aborted) handleError(value);
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [filters, revision]);

  const activeHistory = page?.items.some(item => ['pending_processing', 'processing', 'queued', 'sending'].includes(statusFor(item)));
  const currentCursor = pageCursors[pageCursors.length - 1];
  const now = useHistoryClock(Boolean(page?.items.some(item => item.status === 'processing' && item.processing_started_at)));
  useEffect(() => {
    if (!activeHistory || loading || navigating || busyMessageId || sessionExpired) return;
    const historySignal = historyRequest.current?.signal;
    const controller = new AbortController();
    const stop = pollVisible(async () => {
      try {
        const next = await request<MailPage>(mailHistoryUrl(filters, currentCursor), { signal: controller.signal });
        if (!controller.signal.aborted && !historySignal?.aborted) {
          setPage(next);
          setPollError(false);
        }
      } catch (value) {
        if (!controller.signal.aborted && !historySignal?.aborted) {
          if (value instanceof ApiError && value.status === 401) setSessionExpired(true);
          else setPollError(true);
        }
      }
    });
    return () => { controller.abort(); stop(); };
  }, [activeHistory, currentCursor, filters, loading, navigating, busyMessageId, sessionExpired]);

  async function loadPage(cursors: (string | null)[]) {
    const signal = historyRequest.current?.signal;
    if (!signal || signal.aborted) return;
    setNavigating(true); setError('');
    try {
      const next = await request<MailPage>(mailHistoryUrl(filters, cursors[cursors.length - 1]), { signal });
      if (!signal.aborted) {
        setPage(next);
        setPageCursors(cursors);
        setPollError(false);
      }
    } catch (value) { if (!signal.aborted) handleError(value); }
    finally { if (!signal.aborted) setNavigating(false); }
  }

  async function runAction(item: MailItem, action: 'retry' | 'cancel' | 'request' | 'other' | 'preview-listings' | 'confirm-preview', choice?: ReviewAction) {
    const signal = historyRequest.current?.signal;
    if (!signal || signal.aborted) return;
    if (action === 'cancel' && !window.confirm('Отменить поиск? Письмо останется в истории. Ответ клиенту не отправится.')) return;
    if (action === 'other' && !window.confirm('Отметить как «Не заявка»? Письмо останется в истории и будет отмечено прочитанным. Ответ не отправится.')) return;
    const decision = action === 'request' || action === 'other';
    setBusyMessageId(item.message_id);
    setActionError('');
    setActionNotice('');
    try {
      await request<{ status: string }>(`/api/mail/requests/${decision ? 'classify' : action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message_id: item.message_id, category: decision ? action : undefined, ...choice }),
      });
      if (signal.aborted) return;
      if (decision && filters.status !== 'all') {
        setActionNotice(action === 'request' ? 'Заявка поставлена в очередь на поиск.' : 'Письмо отмечено как «Не заявка».');
      }
      if (action === 'preview-listings' && filters.status === 'no_offer') {
        changeFilters({ status: '' });
        setActionNotice('Готовим расчёт. Проверьте цены в заявке перед отправкой.');
        return;
      }
      if (action === 'confirm-preview') setActionNotice('Подтверждённые КП поставлены в очередь на отправку.');
      const leavesView = (decision || choice) && filters.status !== 'all' && (filters.status !== '' || action === 'other');
      if (leavesView && page?.items.length === 1 && pageCursors.length > 1) {
        await loadPage(pageCursors.slice(0, -1));
      } else if (action === 'cancel' || decision || choice) await loadPage(pageCursors);
      else setRevision(value => value + 1);
    } catch (value) {
      if (signal.aborted) return;
      if (value instanceof ApiError && value.status === 401) setSessionExpired(true);
      else {
        setActionError(value instanceof Error ? value.message : 'Не удалось выполнить действие');
        if (value instanceof ApiError && value.status === 409) await loadPage(pageCursors);
      }
    } finally {
      setBusyMessageId(null);
    }
  }

  const controlsDisabled = loading || navigating || busyMessageId !== null || sessionExpired;

  return <main className="workspace"><div className="container workspace-inner">
    <div className="workspace-heading">
      <h1>Почта</h1>
      <section className="mail-toolbar" aria-label="Фильтры истории">
        <div className="mail-period">
          <button aria-pressed={!dayTo && day === initialDate()} onClick={() => changeFilters({day: initialDate(), dayTo: ''})}>Сегодня</button>
          <button aria-pressed={!!dayTo} onClick={() => changeFilters({day: day || initialDate(), dayTo: dayTo || day || initialDate()})}>Период</button>
          <button aria-pressed={!day} onClick={() => changeFilters({day: '', dayTo: ''})}>Все даты</button>
        </div>
        <div className="mail-dates">
          <input id="mail-day" type="date" aria-label={dayTo ? 'Начало периода' : 'День получения'} value={day} onChange={event => {
            const value = event.target.value;
            changeFilters({day: value, dayTo: !value || !dayTo ? '' : value > dayTo ? value : dayTo});
          }}/>
          {dayTo && <>–<input type="date" aria-label="Конец периода" min={day} value={dayTo} onChange={event => {
            const value = event.target.value;
            if (!value || value >= day) changeFilters({dayTo: value});
          }}/></>}
        </div>
        <select aria-label="Статус письма" value={filters.status} onChange={event => changeFilters({status: event.target.value})}>
          <option value="all">Все письма</option>
          <option value="">Заявки и проверка</option>
          <option value="ignored_other">Не заявка</option>
          <option value="classification_uncertain">Тип не определён</option>
          <option value="sent">Ответ отправлен</option>
          <option value="processing_error">Ошибка обработки</option>
          <option value="pending_processing">В очереди</option>
          <option value="processing">В обработке</option>
          <option value="queued">Ожидает отправки</option>
          <option value="no_offer">Поиск завершён</option>
        </select>
      </section>
    </div>
    {sessionExpired && <div className="workspace-notice workspace-notice-error" role="alert">Сессия закончилась. <a href="/auth">Войдите снова</a>.</div>}
    <div className="mail-stats" role="group" aria-label={dayTo ? 'Статистика за период' : day ? 'Статистика за выбранный день' : 'Статистика за всё время'}>
      <div className="work-panel">
        <span><Icon name="mail"/></span>
        <div>{dayTo ? 'Заявок за период' : day ? 'Заявок за день' : 'Всего заявок'}<strong>{page?.requests ?? '—'}</strong></div>
      </div>
      <div className="work-panel">
        <span><Icon name="send"/></span>
        <div>Отправлено ответов<strong>{page?.sent ?? '—'}</strong></div>
      </div>
      <div className="work-panel">
        <span><Icon name="alert"/></span>
        <div>Без КП или на проверке<strong>{page?.needs_attention ?? '—'}</strong></div>
      </div>
    </div>
    <section className="mail-history" aria-labelledby="mail-history-title">
      <div className="history-heading">
        <div>
          <h2 id="mail-history-title">История писем{page && ` · ${page.total}`}</h2>
          <p>{day ? 'Часовой пояс' : 'Все записи, включая письма без даты'} · {timeZone}</p>
        </div>
        <div className="mail-history-controls">
          <label>Сопровождение КП
            <select aria-label="Статус сопровождения" value={filters.followup} onChange={event => changeFilters({followup: event.target.value})}>
              <option value="">Все статусы</option>
              {Object.entries(followupFilters).map(([key, text]) => <option key={key} value={key}>{text}</option>)}
            </select>
          </label>
          <button className="history-refresh" disabled={controlsDisabled} onClick={() => setRevision(value => value + 1)}>
            <Icon name="refresh"/> Обновить
          </button>
        </div>
      </div>
      {error && <div className="workspace-notice workspace-notice-error" role="alert">{error}</div>}
      {actionError && <div className="workspace-notice workspace-notice-error" role="alert">{actionError}</div>}
      {actionNotice && <div className="workspace-notice" role="status">{actionNotice}</div>}
      {pollError && <div className="workspace-notice" role="status">Не удалось обновить статусы. Попробуем ещё раз автоматически.</div>}
      <div className="history-card" aria-busy={loading || navigating}>
        {loading ? <div className="history-empty"><h3>Загружаем историю</h3></div> : page?.items.length ? <div className="mail-list">{page.items.map(item => {
          const status = statusFor(item);
          const reason = attentionReason(item);
          const undecided = status === 'classification_uncertain' && item.category === 'uncertain';
          const ignored = status === 'ignored_other' && item.category === 'other';
          const unanswered = !item.outgoing_state && !item.sent_at && !item.response_has_pdf && item.response_text == null;
          const canDecide = (undecided || ignored) && unanswered;
          const canQueue = Boolean(item.request_text?.trim() && item.sender?.trim());
          const noOffer = status === 'no_offer';
          const cancelled = status === 'cancelled';
          const canCancel = (status === 'pending_processing' || status === 'processing') && !item.outgoing_state;
          const statusLabel = status === 'sent' && item.followup ? 'КП отправлено'
            : item.manual_preview ? 'Проверьте цены КП'
            : item.outgoing_state === 'unknown' ? 'Доставка не подтверждена'
            : status === 'failed_or_delivery_unknown' && item.processing_error ? 'Ошибка обработки'
            : statuses[status] ?? status;
          const statusClass = status === 'sent' ? 'ready'
            : ignored ? 'ignored'
            : noOffer ? 'search-complete'
            : ['failed_or_delivery_unknown', 'invalid_message', 'classification_uncertain'].includes(status) ? 'failed'
            : status === 'processing' || status === 'sending' ? 'processing' : 'queued';
          const listing = listingLink(item.listing_url);
          const providers = item.status !== 'processing' ? providerProgress(item) : '';
          const failed = status === 'failed_or_delivery_unknown';
          const retryClassification = failed && item.category === null && item.processing_stage === 'classifying'
            && Boolean(item.processing_error && item.sender?.trim()) && !item.search_started_at;
          const retryable = (retryClassification || ((noOffer || failed) && item.category === 'request'))
            && item.request_text?.trim() && unanswered;
          const retryLabel = retryClassification ? 'Повторить обработку' : 'Повторить поиск';
          const showResults = noOffer || (cancelled && Boolean(reason));
          const canSelect = showResults && item.category === 'request' && item.sender?.trim() && unanswered;
          const groups = item.review_groups ?? [];
          const review = reason && <div className={`workspace-notice ${showResults ? 'mail-review' : 'workspace-notice-error'}`}>
            <strong>{showResults ? 'Результат подбора' : 'Причина'}</strong>
            {canSelect && groups.some(group => group.urls.length) ? <MailOfferReview
              key={item.manual_preview?.id ?? item.processing_finished_at ?? reason}
              groups={groups} preview={item.manual_preview} reason={reason}
              sender={item.sender ?? ''} disabled={controlsDisabled}
              prepare={picks => void runAction(item, 'preview-listings', { picks })}
              confirm={preview_id => void runAction(item, 'confirm-preview', { preview_id })}
            /> : <div className="mail-review-reason">{linkedText(reason)}</div>}
            {retryable && <button className="mail-retry" onClick={() => void runAction(item, 'retry')} disabled={controlsDisabled}>
              <Icon name="refresh"/>{busyMessageId === item.message_id ? 'Ставим в очередь…' : retryLabel}
            </button>}
          </div>;
          return (
            <details className="mail-entry" key={item.message_id}>
              <summary>
                <div className="mail-entry-main">
                  <span className="mail-avatar" aria-hidden="true"><Icon name={item.response_has_pdf ? 'document' : 'mail'}/></span>
                  <div>
                    <strong>{item.subject || `Старая запись · UID ${item.uid}`}</strong>
                    <p>{item.sender || 'Отправитель не сохранён'}</p>
                    {item.manager_email && <p className="mail-manager">Лизинг-менеджер · <b>{item.manager_email}</b></p>}
                    <MailProgress item={item} now={now}/>
                  </div>
                </div>
                <div className="mail-entry-meta">
                  <span className="mail-date">{displayDate(item)}</span>
                  <span className="mail-statuses">
                    <span className={`status-badge status-${statusClass}`}><span/>{statusLabel}</span>
                    {item.followup && <FollowupBadge value={item.followup}/>}
                  </span>
                  <span className="mail-chevron" aria-hidden="true"><Icon name="down"/></span>
                </div>
              </summary>
              <div className="mail-entry-content">
                {showResults && review}
                <div>
                  {!showResults && !canDecide && review}
                  {(providers || item.has_comparison) && <div className="mail-provider-result">
                    {providers && <span>{providers}</span>}
                    {item.has_comparison && <MailComparison messageId={item.message_id} uid={item.uid}/>}
                  </div>}
                  <h3>Текст обращения</h3>
                  <p className="mail-message">{item.request_text || 'Текст для этой записи не сохранён.'}</p>
                  <MailSearchParameters item={item}/>
                  {item.followup && item.sent_at && <MailFollowup value={item.followup} sentAt={item.sent_at}/>}
                </div>
                {canDecide ? <div className="mail-decision" aria-busy={busyMessageId === item.message_id}>
                  <h3>{ignored ? 'Изменить статус на «Заявка»?' : 'Как обработать письмо?'}</h3>
                  <p>{canQueue
                    ? 'Заявка попадёт в очередь на поиск. Если получится подготовить КП, сервис отправит его автоматически.'
                    : 'Для поиска нужны текст письма и адрес отправителя.'}</p>
                  <div className="mail-decision-actions">
                    <button disabled={controlsDisabled || !canQueue} onClick={() => void runAction(item, 'request')}>
                      <Icon name="check"/>Это заявка — в очередь
                    </button>
                    {undecided && <button disabled={controlsDisabled} onClick={() => void runAction(item, 'other')}>Другое</button>}
                  </div>
                  <p role="status">{busyMessageId === item.message_id ? 'Сохраняем выбор…' : undecided ? '«Другое» оставит письмо в истории без ответа.' : 'Поиск по этому письму ещё не запускался.'}</p>
                </div> : <div>
                  <h3>{noOffer || cancelled ? 'Ответ клиенту' : status === 'sent' ? 'Отправленный ответ' : 'Подготовленный ответ'}</h3>
                  <p className="mail-message">{noOffer || cancelled ? 'Ответ не отправлялся.' : item.response_text || (status === 'sent' ? 'Текст ответа для этой записи не сохранён.' : 'Ответ пока не сохранён.')}</p>
                  {canCancel && <button className="mail-retry" onClick={() => void runAction(item, 'cancel')} disabled={controlsDisabled}>
                    <Icon name="exclude"/>{busyMessageId === item.message_id ? 'Отменяем…' : status === 'processing' ? 'Остановить поиск' : 'Убрать из очереди'}
                  </button>}
                  {(item.response_has_pdf || listing) && (
                    <div className="mail-attachment">
                      {item.response_has_pdf && <a href={`/api/mail/attachment?${new URLSearchParams({ message_id: item.message_id })}`} target="_blank" rel="noopener noreferrer">
                        <Icon name="document"/> {status === 'sent' ? 'Открыть отправленное КП (PDF)' : 'Открыть подготовленное КП (PDF)'}
                      </a>}
                      {listing && <a href={listing} target="_blank" rel="noopener noreferrer"><Icon name="external"/> Открыть объявление</a>}
                    </div>
                  )}
                  {item.seller_type && <p className="mail-seller">Тип продавца · <strong>{sellerTypes[item.seller_type]}</strong></p>}
                  {item.calculation && <MailCalculation value={item.calculation}/>}
                  {item.sent_at && <p className="mail-sent">Отправлено: {dateFormatter.format(new Date(item.sent_at))}</p>}
                </div>}
              </div>
            </details>
          );
        })}</div> : <div className="history-empty"><div className="empty-icon" aria-hidden="true"><Icon name="mail"/></div><h3>{error ? 'Не удалось загрузить историю' : pageCursors.length > 1 ? 'На этой странице нет записей' : 'За этот период записей нет'}</h3><p>{filters.followup ? 'Проверьте статус письма и дату получения исходной заявки.' : filters.status || day ? 'Измените статус или период поиска.' : 'Новые обращения появятся здесь после обработки почты.'}</p></div>}
        <HistoryPagination page={pageCursors.length} hasNext={Boolean(page?.next_cursor)} disabled={controlsDisabled} onPrevious={() => void loadPage(pageCursors.slice(0, -1))} onNext={() => { if (page?.next_cursor) void loadPage([...pageCursors, page.next_cursor]); }}/>
      </div>
      <p className="history-footnote">Старые записи без даты и классификации не учитываются в количестве заявок за день.</p>
    </section>
  </div></main>;
}
