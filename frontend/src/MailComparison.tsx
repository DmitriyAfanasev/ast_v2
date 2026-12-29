import { useEffect, useRef, useState } from 'react';
import { request } from './api';
import Icon from './WorkspaceIcon';
import './mailComparison.css';

type Listing = {
  vehicle: string;
  source: string;
  external_id: string;
  title: string;
  url: string | null;
  price_rub: string | null;
  offer_rub: string | null;
  reason: string | null;
  selected: boolean;
};
type Comparison = { found: number; partial: boolean; listings: Listing[] };
type Filter = 'all' | 'priced' | 'rejected';
const sources: Record<string, string> = {
  auto_ru: 'Авто.ру', avtonika: 'Авито', avito: 'Авито', drom: 'Дром',
};
const rubles = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB', minimumFractionDigits: 0 });

function listingUrl(value: string | null) {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && ['auto.ru', 'auto.drom.ru', 'www.avito.ru'].includes(url.host)
      && !url.username && !url.password ? url.href : null;
  } catch { return null; }
}

function decision(item: Listing, price: string | null | undefined) {
  if (item.selected) return <strong><Icon name="check"/> Выбрано для КП</strong>;
  if (item.reason) return item.reason;
  if (item.offer_rub && price) {
    const difference = Number(item.offer_rub) - Number(price);
    if (difference > 0) return `Дороже выбранного на ${rubles.format(difference)}`;
    if (difference === 0) return 'При той же цене выбран другой вариант.';
  }
  return 'Причина не зафиксирована.';
}

function ComparisonResults({ data }: { data: Comparison }) {
  const [filter, setFilter] = useState<Filter>('all');
  const priced = data.listings.filter(item => item.offer_rub !== null);
  const count = new Set(priced.map(item => JSON.stringify([item.source, item.external_id]))).size;
  const selected = data.listings.filter(item => item.selected);
  const prices = new Map(selected.map(item => [item.vehicle, item.offer_rub]));
  const multiple = new Set(data.listings.map(item => item.vehicle)).size > 1;
  const filters = {
    all: { name: 'Все', rows: data.listings },
    priced: { name: 'С расчётом КП', rows: priced },
    rejected: { name: 'Не выбраны', rows: data.listings.filter(item => !item.selected) },
  };
  const rows = [...filters[filter].rows].sort((a, b) =>
    Number(b.selected) - Number(a.selected)
    || Number(Boolean(b.offer_rub)) - Number(Boolean(a.offer_rub))
    || Number(a.offer_rub ?? a.price_rub ?? Infinity) - Number(b.offer_rub ?? b.price_rub ?? Infinity));

  return <>
    <dl className="comparison-stats">
      <div><dt>Найдено</dt><dd>{data.found}</dd></div>
      <div><dt>Сравнили по цене КП</dt><dd>{count}</dd></div>
      <div><dt>Выбрано</dt><dd>{selected.length}</dd></div>
    </dl>
    {data.partial && <p className="comparison-note">Архивная заявка. Сохранились данные по {data.listings.length} из {data.found} объявлений. Часть ссылок и причин недоступна.</p>}
    <div className="comparison-filters" role="group" aria-label="Результат отбора">
      {(Object.keys(filters) as Filter[]).map(key =>
        <button type="button" key={key} aria-pressed={key === filter} onClick={() => setFilter(key)}>
          {filters[key].name} · {filters[key].rows.length}
        </button>)}
    </div>
    <div key={filter} className="comparison-scroll" tabIndex={0}>
      {!rows.length ? <p className="comparison-notice">Нет объявлений по этому фильтру.</p> :
        <table>
          <thead><tr><th>Объявление</th><th>Цена</th><th>Цена КП</th><th>Результат отбора</th></tr></thead>
          <tbody>{rows.map((item, index) => {
            const url = listingUrl(item.url);
            const title = item.title || item.vehicle;
            return <tr key={index} className={item.selected ? 'is-selected' : undefined}>
              <th scope="row">
                {multiple && <small>{item.vehicle}</small>}
                {url ? <a href={url} target="_blank" rel="noopener noreferrer">{title} <Icon name="external"/></a> : title}
                <small>{sources[item.source] ?? item.source} · № {item.external_id}</small>
              </th>
              <td data-label="Цена">{item.price_rub ? rubles.format(Number(item.price_rub)) : '—'}</td>
              <td data-label="Цена КП">{item.offer_rub ? rubles.format(Number(item.offer_rub)) : '—'}</td>
              <td>{decision(item, prices.get(item.vehicle))}</td>
            </tr>;
          })}</tbody>
        </table>}
    </div>
  </>;
}

export default function MailComparison({ messageId, uid }: { messageId: string; uid: number }) {
  const modal = useRef<HTMLDialogElement>(null);
  const [open, setOpen] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [data, setData] = useState<Comparison>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    setFailed(false);
    setData(undefined);
    const query = new URLSearchParams({ message_id: messageId });
    request<Comparison>(`/api/mail/comparison?${query}`, { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setData(result); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [open, messageId, attempt]);

  return <>
    <button type="button" className="comparison-open" aria-haspopup="dialog"
      onClick={() => { modal.current?.showModal(); setOpen(true); }}>
      <Icon name="list"/> Как выбирали КП
    </button>
    <dialog ref={modal} className="mail-comparison" aria-label="Сравнение объявлений"
      onClose={() => { setOpen(false); setData(undefined); }}
      onClick={event => { if (event.target === event.currentTarget) modal.current?.close(); }}>
      <div className="comparison-body">
        <header>
          <h2>Сравнение объявлений <span>Заявка № {uid}</span></h2>
          <button type="button" onClick={() => modal.current?.close()} aria-label="Закрыть"><Icon name="close"/></button>
        </header>
        {data ? <ComparisonResults data={data}/> : failed
          ? <div className="comparison-notice" role="alert">Не удалось загрузить результаты. <button type="button" onClick={() => setAttempt(n => n + 1)}>Повторить</button></div>
          : <p className="comparison-notice" role="status">Загружаем результаты…</p>}
      </div>
    </dialog>
  </>;
}
