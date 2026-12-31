import { duration, elapsed } from './historyTiming';
import type { Quote } from './quoteHistory';
import QuoteDocumentActions from './QuoteDocumentActions';
import Icon from './WorkspaceIcon';

const statusLabels: Record<Quote['status'], string> = {
  queued: 'В очереди', processing: 'В работе', ready: 'Готово', failed: 'Ошибка',
};
const stageLabels: Record<NonNullable<Quote['processing_stage']>, string> = {
  loading_listing: 'Загрузка объявления',
  analyzing_listing: 'Анализ объявления',
  preparing_photos: 'Подготовка фото',
  creating_pdf: 'Создание PDF',
  saving_pdf: 'Сохранение PDF',
};
const platformLabels: Record<string, string> = { auto_ru: 'Авто.ру', avito: 'Авито', drom: 'Дром' };
const dateFormatter = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', year: 'numeric' });
const timeFormatter = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' });

function QuoteProgress({ quote, now }: { quote: Quote; now: number }) {
  const start = quote.processing_started_at;
  if (!start) return null;

  const active = quote.status === 'processing';
  return <div className="quote-progress">
    {active && quote.processing_stage && <strong>{stageLabels[quote.processing_stage]}</strong>}
    {(active || quote.search_finished_at) && <span>Поиск: {elapsed(start, quote.search_finished_at, now)}</span>}
    {quote.photo_seconds != null
      ? <span>Фото: {duration(quote.photo_seconds)}</span>
      : active && quote.processing_stage === 'preparing_photos' && quote.search_finished_at &&
        <span>Фото: {elapsed(quote.search_finished_at, null, now)}</span>}
    {(active || quote.processing_finished_at) && <span>Общее время: {elapsed(start, quote.processing_finished_at, now)}</span>}
  </div>;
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

type Props = {
  item: Quote;
  now: number;
  equipmentCount: number | undefined;
  sessionExpired: boolean;
  retryDisabled: boolean;
  retrying: boolean;
  onSessionExpired: (expired: true) => void;
  onSaved: (id: string, count: number) => void;
  onRetry: (id: string) => Promise<void>;
};

export default function QuoteHistoryRow({
  item, now, equipmentCount, sessionExpired, retryDisabled, retrying, onSessionExpired, onSaved, onRetry,
}: Props) {
  const date = new Date(item.created_at);
  const parsedVehicle = item.vehicle_make && item.vehicle_model ? `${item.vehicle_make} ${item.vehicle_model}` : null;
  const fromUrl = parsedVehicle ? null : vehicleFromUrl(item);
  return <li className="history-row">
    <div className="history-source"><div className="source-icon"><Icon name="link"/></div><div className="source-text"><strong>{platformLabels[item.platform] ?? item.platform}</strong><a href={item.url} target="_blank" rel="noopener noreferrer" title={item.url}>{item.url}<Icon name="external"/></a></div></div>
    <div className="history-vehicle">
      <span className="row-label">Авто</span>
      <strong>{parsedVehicle ?? fromUrl ?? 'Не определено'}</strong>
      <small>{parsedVehicle ? (item.vehicle_year ? `${item.vehicle_year} г.` : 'Из объявления') : fromUrl ? 'По ссылке' : 'Ожидает данных'}</small>
      {item.include_company_details && <small>С реквизитами АСТ</small>}
    </div>
    <div className="history-date"><span className="row-label">Создано</span><time dateTime={item.created_at}><strong>{dateFormatter.format(date)}</strong><small>{timeFormatter.format(date)}</small>{item.request_source && <small>{{ browser: 'Браузер', telegram: 'Telegram', max: 'MAX' }[item.request_source]}</small>}</time></div>
    <div className="history-status"><span className="row-label">Статус</span><span className={`status-badge status-${item.status}`}><span/>{statusLabels[item.status]}</span><QuoteProgress quote={item} now={now}/>{item.error && <p className="row-error">{item.error}</p>}</div>
    <div className="history-action">
      <span className="row-label">Документ</span>
      {item.status === 'ready' && item.result_key ? (
        <QuoteDocumentActions
          quoteId={item.id}
          vehicle={parsedVehicle ?? fromUrl}
          equipmentCount={equipmentCount}
          sessionExpired={sessionExpired}
          onSessionExpired={onSessionExpired}
          onSaved={count => onSaved(item.id, count)}
        />
      ) : item.status === 'failed' ? (
        <button className="retry-link" onClick={() => void onRetry(item.id)} disabled={retryDisabled}>
          <Icon name="refresh"/>{retrying ? 'Повторяем…' : 'Повторить'}
        </button>
      ) : <span className="action-muted">{item.status === 'ready' ? 'Недоступен' : 'Ещё не готов'}</span>}
    </div>
  </li>;
}
