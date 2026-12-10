import { useEffect, useReducer, useRef, useState, type FormEvent, type SVGProps } from 'react';
import { ApiError, request } from './api';
import HistoryPagination from './HistoryPagination';
import { elapsed, useHistoryClock } from './historyTiming';
import QuoteContactFields, { emptyQuoteContacts, type QuoteContacts } from './QuoteContactFields';
import './workspace.css';

type QuoteStatus = 'queued' | 'processing' | 'ready' | 'failed';
type QuoteStage = 'loading_listing' | 'analyzing_listing' | 'preparing_photos' | 'creating_pdf' | 'saving_pdf';
type Quote = {
  id: string;
  url: string;
  platform: string;
  status: QuoteStatus;
  created_at: string;
  error: string | null;
  result_key: string | null;
  vehicle_make: string | null;
  vehicle_model: string | null;
  vehicle_year: number | null;
  processing_stage: QuoteStage | null;
  processing_started_at: string | null;
  search_finished_at: string | null;
  processing_finished_at: string | null;
};
type HistoryPage = { items: Quote[]; next_cursor: string | null };
type QuoteQuota = { limit: number; remaining: number };

type IconName = 'document' | 'link' | 'clock' | 'external' | 'refresh' | 'plus' | 'check';
function Icon({ name, ...props }: { name: IconName } & SVGProps<SVGSVGElement>) {
  const paths: Record<IconName, React.ReactNode> = {
    document: <><path d="M6 3.5h8l4 4V20a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4.5a1 1 0 0 1 1-1Z"/><path d="M14 3.5v4h4M8.5 12h6.5M8.5 15.5h6.5"/></>,
    link: <><path d="M10 13.5a4 4 0 0 0 5.7 0l2.8-2.8a4 4 0 0 0-5.7-5.7l-1.6 1.6"/><path d="M14 10.5a4 4 0 0 0-5.7 0l-2.8 2.8a4 4 0 0 0 5.7 5.7l1.6-1.6"/></>,
    clock: <><circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v5l3 2"/></>,
    external: <><path d="M13 5h6v6M19 5l-8 8"/><path d="M18 13v5H6V6h5"/></>,
    refresh: <><path d="M19 8a7.5 7.5 0 0 0-12.5-2L4.5 8M5 4v4h4"/><path d="M5 16a7.5 7.5 0 0 0 12.5 2l2-2M19 20v-4h-4"/></>,
    plus: <path d="M12 5v14M5 12h14"/>,
    check: <path d="m5 12 4.5 4.5L19 7"/>,
  };
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" {...props}>{paths[name]}</svg>;
}

const statusLabels: Record<QuoteStatus, string> = {
  queued: 'В очереди', processing: 'В работе', ready: 'Готово', failed: 'Ошибка',
};
const stageLabels: Record<QuoteStage, string> = {
  loading_listing: 'Загрузка объявления',
  analyzing_listing: 'Анализ объявления',
  preparing_photos: 'Подготовка фото',
  creating_pdf: 'Создание PDF',
  saving_pdf: 'Сохранение PDF',
};
const platformLabels: Record<string, string> = { auto_ru: 'Авто.ру', drom: 'Дром' };
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric' });
const timeFormatter = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' });
const isActive = (quote: Quote) => quote.status === 'queued' || quote.status === 'processing';
const isUnauthorized = (error: unknown) => error instanceof ApiError && error.status === 401;
const messageFor = (error: unknown) => error instanceof Error ? error.message : 'Не удалось выполнить запрос';

function QuoteProgress({ quote, now }: { quote: Quote; now: number }) {
  const start = quote.processing_started_at;
  if (!start) return null;

  const active = quote.status === 'processing';
  return <div className="quote-progress">
    {active && quote.processing_stage && <strong>{stageLabels[quote.processing_stage]}</strong>}
    {(active || quote.search_finished_at) && <span>Поиск: {elapsed(start, quote.search_finished_at, now)}</span>}
    {(active || quote.processing_finished_at) && <span>Обработка: {elapsed(start, quote.processing_finished_at, now)}</span>}
  </div>;
}

function formatPriceInput(value: string): string {
  const cleaned = value.replace(/\s/g, '').replace(/[^\d.,]/g, '');
  const separatorIndex = cleaned.search(/[.,]/);
  const integer = separatorIndex < 0 ? cleaned : cleaned.slice(0, separatorIndex);
  const fraction = separatorIndex < 0 ? '' : cleaned.slice(separatorIndex + 1).replace(/[.,]/g, '');
  const groupedInteger = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
  return separatorIndex < 0 ? groupedInteger : `${groupedInteger}${cleaned[separatorIndex]}${fraction}`;
}

function priceCaretPosition(formatted: string, digitsBeforeCaret: number, separatorBeforeCaret: boolean, fractionDigitsBeforeCaret: number): number {
  if (separatorBeforeCaret) {
    const separatorIndex = formatted.search(/[.,]/);
    if (separatorIndex >= 0) return Math.min(separatorIndex + 1 + fractionDigitsBeforeCaret, formatted.length);
  }
  if (digitsBeforeCaret === 0) return 0;
  let digits = 0;
  for (let index = 0; index < formatted.length; index += 1) {
    if (/\d/.test(formatted[index])) digits += 1;
    if (digits === digitsBeforeCaret) return index + 1;
  }
  return formatted.length;
}

function vehicleFromUrl(quote: Quote): string | null {
  try {
    const url = new URL(quote.url);
    const parts = url.pathname.split('/').filter(Boolean);
    let make = '';
    let model = '';
    if (quote.platform === 'drom' && url.hostname === 'auto.drom.ru' && parts.length >= 3) {
      [make, model] = parts.slice(-3, -1);
    } else if (quote.platform === 'auto_ru' && url.hostname === 'auto.ru') {
      const marker = parts.findIndex(part => part === 'sale' || part === 'group');
      if (marker >= 0) [make, model] = parts.slice(marker + 1, marker + 3);
    }
    if (!make || !model || !/^(?=.*[a-z0-9])[a-z0-9_-]+$/i.test(make) || !/^(?=.*[a-z0-9])[a-z0-9_-]+$/i.test(model)) return null;
    const brands: Record<string, string> = { bmw: 'BMW', byd: 'BYD', kia: 'Kia', mercedes: 'Mercedes-Benz', 'mercedes-benz': 'Mercedes-Benz', mercedes_benz: 'Mercedes-Benz', land_rover: 'Land Rover' };
    const title = (value: string) => value.split(/[_-]/).filter(Boolean).map(word => word[0].toUpperCase() + word.slice(1).toLowerCase()).join(' ');
    const brand = brands[make.toLowerCase()] ?? title(make);
    const modelName = /^(?:[a-z]{1,4}[-_]?)?\d+[a-z0-9]*$/i.test(model) ? model.replaceAll('_', '-').toUpperCase() : title(model);
    return `${brand} ${modelName}`;
  } catch { return null; }
}

export default function QuoteWorkspace() {
  const [url, setUrl] = useState('');
  const [manualPrice, setManualPrice] = useState('');
  const [equipment, setEquipment] = useState('');
  const [contacts, setContacts] = useState<QuoteContacts>(emptyQuoteContacts);
  const [branding, setBranding] = useState<'ast' | 'anonymous'>('ast');
  const priceInputRef = useRef<HTMLInputElement>(null);
  const [items, setItems] = useState<Quote[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [pageCursors, setPageCursors] = useState<(string | null)[]>([null]);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [retrying, setRetrying] = useState<string | null>(null);
  const [formError, setFormError] = useState('');
  const [historyError, setHistoryError] = useState('');
  const [pollError, setPollError] = useState(false);
  const [sessionExpired, setSessionExpired] = useState(false);
  const [announcement, setAnnouncement] = useState('');
  const [quota, setQuota] = useState<QuoteQuota | null | 'unavailable'>();
  const [quotaRevision, refreshQuota] = useReducer((revision: number) => revision + 1, 0);

  async function loadHistory(cursors: (string | null)[] = [null]) {
    const before = cursors[cursors.length - 1];
    setLoading(true);
    setHistoryError('');
    try {
      const page = await request<HistoryPage>(`/api/quotes?limit=20${before ? `&before=${encodeURIComponent(before)}` : ''}`);
      setItems(page.items);
      setNextCursor(page.next_cursor);
      setPageCursors(cursors);
      setPollError(false);
    } catch (error) {
      if (isUnauthorized(error)) setSessionExpired(true);
      else setHistoryError(messageFor(error));
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { void loadHistory(); }, []);

  useEffect(() => {
    if (sessionExpired) return;
    let activeRequest: AbortController | undefined;

    async function loadQuota() {
      activeRequest?.abort();
      const controller = new AbortController();
      activeRequest = controller;
      try {
        const quota = await request<QuoteQuota | null>('/api/quotes/quota', { signal: controller.signal });
        if (!controller.signal.aborted) setQuota(quota);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (isUnauthorized(error)) setSessionExpired(true);
        else setQuota('unavailable');
      }
    }

    void loadQuota();
    window.addEventListener('focus', loadQuota);
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void loadQuota();
    }, 60_000);
    return () => {
      activeRequest?.abort();
      window.removeEventListener('focus', loadQuota);
      window.clearInterval(timer);
    };
  }, [quotaRevision, sessionExpired]);

  const now = useHistoryClock(items.some(item => item.status === 'processing' && item.processing_started_at));

  const pendingIds = items.filter(isActive).map(item => item.id).join(',');
  useEffect(() => {
    if (!pendingIds || sessionExpired) return;
    let cancelled = false;
    let inFlight = false;
    const timer = window.setInterval(async () => {
      if (inFlight) return;
      inFlight = true;
      const ids = pendingIds.split(',');
      const batches = Array.from({ length: Math.ceil(ids.length / 50) }, (_, index) => ids.slice(index * 50, (index + 1) * 50));
      const results = await Promise.allSettled(batches.map(batch => {
        const params = new URLSearchParams();
        batch.forEach(id => params.append('ids', id));
        return request<Quote[]>(`/api/quotes/updates?${params}`);
      }));
      if (!cancelled) {
        const updates = new Map<string, Quote>();
        let failed = false;
        results.forEach(result => {
          if (result.status === 'fulfilled') result.value.forEach(quote => updates.set(quote.id, quote));
          else if (isUnauthorized(result.reason)) setSessionExpired(true);
          else failed = true;
        });
        setPollError(failed);
        setItems(current => current.map(item => updates.get(item.id) ?? item));
      }
      inFlight = false;
    }, 5000);
    return () => { cancelled = true; window.clearInterval(timer); };
  }, [pendingIds, sessionExpired]);

  async function createQuote(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setFormError('');
    setAnnouncement('');
    const price = manualPrice.replace(/\s/g, '').replace(',', '.').replace(/^0+(?=\d)/, '');
    if (price && (!/^\d{1,10}(\.\d{1,2})?$/.test(price) || Number(price) <= 0)) {
      setFormError('Введите положительную цену в рублях. Допустимо до 10 цифр до запятой и до 2 после.');
      return;
    }
    setCreating(true);
    try {
      await request<Quote>('/api/quotes', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          branding,
          url: url.trim(),
          manual_price_rub: price || null,
          equipment: equipment.split(/\r?\n/).map(item => item.trim()).filter(Boolean),
          contacts,
        }),
      });
      setUrl('');
      setManualPrice('');
      setEquipment('');
      setContacts(emptyQuoteContacts);
      setAnnouncement('Заявка добавлена в историю. Статус обновится автоматически.');
      refreshQuota();
      await loadHistory();
    } catch (error) {
      if (isUnauthorized(error)) setSessionExpired(true);
      else setFormError(messageFor(error));
      if (error instanceof ApiError && error.status === 429) refreshQuota();
    } finally { setCreating(false); }
  }

  function updateManualPrice(value: string, caret: number) {
    const prefix = value.slice(0, caret).replace(/\s/g, '');
    const separatorIndex = prefix.search(/[.,]/);
    const digitsBeforeCaret = (separatorIndex < 0 ? prefix : prefix.slice(0, separatorIndex)).replace(/\D/g, '').length;
    const separatorBeforeCaret = separatorIndex >= 0;
    const fractionDigitsBeforeCaret = separatorBeforeCaret ? prefix.slice(separatorIndex + 1).replace(/\D/g, '').length : 0;
    const formatted = formatPriceInput(value);
    setManualPrice(formatted);
    requestAnimationFrame(() => {
      const input = priceInputRef.current;
      if (input) {
        const position = priceCaretPosition(formatted, digitsBeforeCaret, separatorBeforeCaret, fractionDigitsBeforeCaret);
        input.setSelectionRange(position, position);
      }
    });
  }

  async function retryQuote(id: string) {
    setRetrying(id);
    setHistoryError('');
    try {
      const quote = await request<Quote>(`/api/quotes/${id}/retry`, { method: 'POST' });
      setItems(current => current.map(item => item.id === id ? quote : item));
      setAnnouncement('Заявка снова поставлена в очередь.');
      refreshQuota();
    } catch (error) {
      if (isUnauthorized(error)) setSessionExpired(true);
      else setHistoryError(messageFor(error));
      if (error instanceof ApiError && error.status === 429) refreshQuota();
    } finally { setRetrying(null); }
  }

  return <main className="workspace">
    <div className="container workspace-inner">
      <div className="workspace-heading">
        <div>
          <p className="workspace-kicker"><span/> ЛИЧНЫЙ КАБИНЕТ</p>
          <h1>Коммерческие <span>предложения.</span></h1>
          <p>Создавайте КП по ссылке и возвращайтесь к ним в любое время.</p>
        </div>
        <a className="workspace-history-link" href="#history"><Icon name="clock"/> История запросов</a>
      </div>

      {sessionExpired && <div className="workspace-notice workspace-notice-error" role="alert">Сессия закончилась. <a href="/auth">Войдите снова</a>, чтобы продолжить работу.</div>}

      <section className="create-card" aria-labelledby="create-title">
        <div className="create-main">
          <div className="create-title-line"><div className="workspace-icon"><Icon name="document"/></div><div><p className="workspace-overline">НОВЫЙ ЗАПРОС</p><h2 id="create-title">Создать предложение</h2></div></div>
          <p className="create-description">Вставьте прямую ссылку на объявление. Подготовим предварительное КП в PDF.</p>
          <form onSubmit={createQuote}>
            <fieldset className="quote-branding" disabled={creating}>
              <legend>Оформление КП</legend>
              <div className="quote-branding-options">
                <label>
                  <input type="radio" name="branding" value="ast" checked={branding === 'ast'} onChange={() => setBranding('ast')}/>
                  <span className="quote-branding-option">
                    Фирменное AST <span className="quote-branding-mark" aria-hidden="true"><Icon name="check"/></span>
                  </span>
                </label>
                <label>
                  <input type="radio" name="branding" value="anonymous" checked={branding === 'anonymous'} onChange={() => setBranding('anonymous')}/>
                  <span className="quote-branding-option">
                    Обезличенное <span className="quote-branding-mark" aria-hidden="true"><Icon name="check"/></span>
                  </span>
                </label>
              </div>
            </fieldset>
            <label htmlFor="quote-url">Ссылка на объявление</label>
            <div className="workspace-input"><Icon name="link"/><input id="quote-url" type="url" required value={url} onChange={event => setUrl(event.target.value)} placeholder="https://auto.ru/..."/></div>
            <details className="workspace-price-section">
              <summary className="workspace-price-heading">
                <span className="price-summary-title"><span className="workspace-option-icon"><Icon name="plus"/></span> Указать цену вручную</span>
                <span className="workspace-option-hint">Необязательно</span>
              </summary>
              <div className="workspace-price-fields">
                <label htmlFor="quote-price">Цена для клиента</label>
                <p className="workspace-price-help" id="quote-price-help">Эта сумма будет указана в предварительном КП. Если оставить поле пустым, рассчитаем её по объявлению.</p>
                <div className="workspace-input workspace-price-input">
                  <input ref={priceInputRef} id="quote-price" inputMode="decimal" value={manualPrice} disabled={creating}
                    onChange={event => updateManualPrice(event.target.value, event.target.selectionStart ?? event.target.value.length)} placeholder="Например, 4 200 000" aria-describedby="quote-price-help"/>
                  <span aria-hidden="true">₽</span>
                </div>
              </div>
            </details>
            <details className="workspace-price-section">
              <summary className="workspace-price-heading">
                <span className="price-summary-title"><span className="workspace-option-icon"><Icon name="plus"/></span> Добавить оснащение</span>
                <span className="workspace-option-hint">Необязательно</span>
              </summary>
              <div className="workspace-price-fields">
                <label htmlFor="quote-equipment">Опции автомобиля</label>
                <p className="workspace-price-help" id="quote-equipment-help">Укажите каждую опцию с новой строки. Мы постараемся исправить опечатки и объединить повторы перед добавлением в PDF.</p>
                <textarea id="quote-equipment" value={equipment} disabled={creating} onChange={event => setEquipment(event.target.value)} rows={5} placeholder={"Панорамная крыша\nКамера кругового обзора"} aria-describedby="quote-equipment-help"/>
              </div>
            </details>
            <details className="workspace-price-section">
              <summary className="workspace-price-heading">
                <span className="price-summary-title"><span className="workspace-option-icon"><Icon name="plus"/></span> Контакты лизинг-менеджера</span>
                <span className="workspace-option-hint">Необязательно</span>
              </summary>
              <div className="workspace-price-fields">
                <p className="workspace-price-help quote-contact-preview-note">
                  Заполненные поля увидит получатель PDF.
                </p>
                <QuoteContactFields
                  contacts={contacts}
                  disabled={creating}
                  onChange={setContacts}
                />
              </div>
            </details>
            <div className="workspace-form-row">
              <div id="quote-quota" className="workspace-quota" role="status">
                {quota === undefined ? 'Проверяем дневной лимит…'
                  : quota === 'unavailable' ? 'Не удалось загрузить дневной лимит.'
                  : quota === null ? 'Создание КП без дневного лимита.'
                  : <>
                    <strong className={quota.remaining === 0 ? 'workspace-quota-exhausted' : undefined}>
                      {quota.remaining === 0 ? 'Дневной лимит исчерпан' : 'Запросов на КП сегодня осталось'} · {quota.remaining} из {quota.limit}
                    </strong>
                    <span>Повторы входят в лимит. Лимит обновляется в полночь по Самаре.</span>
                  </>}
              </div>
              <button className="workspace-submit" type="submit" disabled={creating || loading || retrying !== null || sessionExpired} aria-describedby="quote-quota" aria-live="polite">
                {creating ? <><span className="workspace-spinner" aria-hidden="true"/>Готовим КП…</> : <><Icon name="document"/>Создать КП</>}
              </button>
            </div>
            {formError && <p className="workspace-form-error" role="alert">{formError}</p>}
            <p className="workspace-platforms">Поддерживаемые площадки <strong>Авто.ру</strong><span>·</span><strong>Дром</strong></p>
          </form>
        </div>
        <div className="create-aside"><div className="aside-art" aria-hidden="true"><div className="aside-paper"><span/><span/><span/><i><Icon name="check"/></i></div></div><p className="aside-label">ВСЁ В ОДНОМ МЕСТЕ</p><p className="aside-title">От ссылки<br/>{' '}до готового КП.</p><p className="aside-copy">Когда PDF будет готов, он появится в вашей истории.</p></div>
      </section>

      <section id="history" className="history-section" aria-labelledby="history-title">
        <div className="history-heading"><div><p className="workspace-overline">ВАША РАБОТА</p><h2 id="history-title">История запросов</h2><p>Все ваши предложения, ссылки и статусы в одном месте.</p></div><button className="history-refresh" onClick={() => void loadHistory()} disabled={loading || creating || retrying !== null || sessionExpired}><Icon name="refresh"/> Обновить</button></div>
        {announcement && <p className="workspace-announcement" role="status">{announcement}</p>}
        {historyError && <div className="workspace-notice workspace-notice-error" role="alert">{historyError}</div>}
        {pollError && <div className="workspace-notice" role="status">Не удалось обновить статусы. Попробуем ещё раз автоматически.</div>}
        <div className="history-card" aria-busy={loading}>
          {loading && items.length === 0 ? <div className="history-empty"><div className="empty-icon"><Icon name="clock"/></div><h3>Загружаем историю</h3><p>Это займёт немного времени.</p></div>
          : items.length === 0 && !historyError && !sessionExpired && pageCursors.length === 1 ? <div className="history-empty"><div className="empty-icon"><Icon name="document"/></div><h3>Здесь появятся ваши запросы</h3><p>Создайте первое КП по ссылке на объявление — его можно будет найти здесь в любое время.</p><a href="#quote-url" className="empty-link">Создать предложение</a></div>
          : items.length > 0 ? <><div className="history-columns" aria-hidden="true"><span>ОБЪЯВЛЕНИЕ</span><span>АВТО</span><span>СОЗДАНО</span><span>СТАТУС</span><span>ДОКУМЕНТ</span></div><ul className="history-list">{items.map(item => {
            const date = new Date(item.created_at);
            const parsedVehicle = item.vehicle_make && item.vehicle_model ? `${item.vehicle_make} ${item.vehicle_model}` : null;
            const fromUrl = parsedVehicle ? null : vehicleFromUrl(item);
            return <li className="history-row" key={item.id}>
              <div className="history-source"><div className="source-icon"><Icon name="link"/></div><div className="source-text"><strong>{platformLabels[item.platform] ?? item.platform}</strong><a href={item.url} target="_blank" rel="noopener noreferrer" title={item.url}>{item.url}<Icon name="external"/></a></div></div>
              <div className="history-vehicle"><span className="row-label">Авто</span><strong>{parsedVehicle ?? fromUrl ?? 'Не определено'}</strong><small>{parsedVehicle ? (item.vehicle_year ? `${item.vehicle_year} г.` : 'Из объявления') : fromUrl ? 'По ссылке' : 'Ожидает данных'}</small></div>
              <div className="history-date"><span className="row-label">Создано</span><time dateTime={item.created_at}><strong>{dateFormatter.format(date)}</strong><small>{timeFormatter.format(date)}</small></time></div>
              <div className="history-status"><span className="row-label">Статус</span><span className={`status-badge status-${item.status}`}><span/>{statusLabels[item.status]}</span><QuoteProgress quote={item} now={now}/>{item.error && <p className="row-error">{item.error}</p>}</div>
              <div className="history-action"><span className="row-label">Документ</span>{item.status === 'ready' && item.result_key ? <a className="pdf-link" href={`/api/quotes/${item.id}/pdf`} target="_blank" rel="noopener noreferrer"><Icon name="document"/> Открыть PDF <Icon name="external"/></a> : item.status === 'failed' ? <button className="retry-link" onClick={() => void retryQuote(item.id)} disabled={loading || creating || retrying !== null || sessionExpired}><Icon name="refresh"/>{retrying === item.id ? 'Повторяем…' : 'Повторить'}</button> : <span className="action-muted">{item.status === 'ready' ? 'Недоступен' : 'Ещё не готов'}</span>}</div>
            </li>;
          })}</ul></> : <div className="history-empty"><p>{historyError || sessionExpired ? 'Не удалось загрузить историю. Попробуйте обновить список.' : 'На этой странице нет записей.'}</p></div>}
          <HistoryPagination page={pageCursors.length} hasNext={nextCursor !== null} disabled={loading || creating || retrying !== null || sessionExpired} onPrevious={() => void loadHistory(pageCursors.slice(0, -1))} onNext={() => { if (nextCursor) void loadHistory([...pageCursors, nextCursor]); }}/>
        </div>
        <p className="history-footnote"><Icon name="clock"/> Время показано в часовом поясе вашего устройства. Статусы обновляются автоматически.</p>
      </section>
    </div>
  </main>;
}
