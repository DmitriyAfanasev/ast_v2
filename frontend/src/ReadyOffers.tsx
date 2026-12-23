import { useEffect, useRef, useState } from 'react';
import { ApiError, request } from './api';
import Icon from './WorkspaceIcon';
import './ready-offers.css';

export const readyPermission = 'ready.offers.read';
const endpoint = '/api/ready-offers';

type Offer = {
  run: number;
  position: number;
  brand: string;
  model: string;
  variant: string;
  requested: string;
  geography: string;
  year: number;
  mileage: number;
  color: string;
  interior: string;
  trim: string;
  city: string;
  vat: 'included' | 'excluded' | 'unknown';
  vat_rate?: string | null;
  total: string;
  checked: string;
  expires: string;
  source?: string;
  url?: string;
  demo: boolean;
  limited: boolean;
  coverage?: Record<string, string>;
  depth: number;
  admitted: boolean;
};

const platforms: Record<string, string> = { avito: 'Авито', auto_ru: 'Авто.ру', drom: 'Дром' };
const statuses: Record<string, string> = {
  ok: 'есть объявления', partial: 'проверена часть выдачи', empty: 'нет объявлений', disabled: 'отключено', paused: 'приостановлено',
  blocked: 'доступ ограничен', rejected: 'отказ', temporary: 'временно недоступно', parse_error: 'ошибка данных',
};
const labels: Record<string, string> = {
  white: 'белый', black: 'чёрный', gray: 'серый', grey: 'серый', blue: 'синий', green: 'зелёный',
  beige: 'бежевый', red: 'красный', silver: 'серебристый', brown: 'коричневый', orange: 'оранжевый',
  yellow: 'жёлтый', purple: 'фиолетовый', pink: 'розовый', gold: 'золотой', hybrid: 'гибрид',
  petrol: 'бензин', diesel: 'дизель', electric: 'электро', full: 'полный привод', front: 'передний привод',
  rear: 'задний привод', automatic: 'АКПП', manual: 'МКПП', robot: 'робот', cvt: 'вариатор',
};
const format = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
const times = new Intl.DateTimeFormat('ru-RU', {
  timeZone: 'Europe/Samara', day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit',
});
const localized = (s: string) => s.split(' ').map(word => labels[word] ?? word).join(' ');
const normalized = (s: string) => s.toLowerCase().replace(/ё/g, 'е').replace(/[^a-zа-я0-9]/g, '');
const title = (s: string) => s.replace(/(^|[-,] *)([а-яё])/g, (_, space, letter) => space + letter.toUpperCase());
const empty = { query: '', city: '', year: '', color: '', vat: '', budget: '', area: '' };

function OfferPhoto({ item }: { item: Offer }) {
  const [unavailable, setUnavailable] = useState(false);
  const caption = [item.brand, item.model, item.city, '№' + item.position].join(' ');
  const src = endpoint + '/' + item.run + '/' + item.position + '/cover';
  return (
    <div className="ready-photo">
      {unavailable ? <span>Фото недоступно</span> : (
        <a href={src} target="_blank" rel="noopener noreferrer" aria-label={'Открыть фото ' + caption}>
          <img loading="lazy" decoding="async" src={src} alt={caption} onError={() => setUnavailable(true)}/>
        </a>
      )}
      <div className="ready-rank" aria-label={'Место ' + item.position}>{item.position}</div>
    </div>
  );
}

type MarketEstimate = {
  run: number;
  position: number;
  sample: number;
  assumed_vat: number;
  median_rub: string | null;
  difference_pct: string | null;
};

function priceLabel(delta: number) {
  if (delta < -5) return 'Ниже на ' + format.format(-delta) + '%';
  if (delta > 5) return 'Выше на ' + format.format(delta) + '%';
  return delta === 0 ? 'По медиане' : 'В рынке · ' + (delta > 0 ? '+' : '') + format.format(delta) + '%';
}

function Comparison({ item, market }: { item: Offer; market: MarketEstimate }) {
  const delta = Number(market.difference_pct);
  const gap = Number(item.total) - Number(market.median_rub);
  const sample = market.sample;
  const percent = new Intl.NumberFormat('ru-RU', { style: 'percent', maximumFractionDigits: 2 });
  const vat = item.vat_rate == null ? 'НДС' : 'НДС ' + percent.format(Number(item.vat_rate));
  return (
    <div className="ready-comparison" id={'market-' + item.run + '-' + item.position}>
      <div>
        <div className="ready-benchmark">
          <strong>Медиана аналогов</strong><strong>{rub(market.median_rub)}</strong>
        </div>
        <div className="ready-scale" aria-hidden="true">
          <i style={{ left: Math.min(99, Math.max(1, 50 + delta * 2)) + '%' }}/>
        </div>
        <div className="ready-scale-labels" aria-hidden="true">
          <span>Ниже</span><span>±5%</span><span>Выше</span>
        </div>
        <p>{gap === 0 ? 'Цена КП совпадает с медианой' :
          'Цена КП ' + (gap < 0 ? 'ниже' : 'выше') + ' на ' + format.format(Math.abs(gap)) + ' ₽'}</p>
      </div>
      <div>
        <strong>Проверенные аналоги · {sample}{sample < 10 && ' · малая выборка'}</strong>
        <p>Медиана цен продавцов с НДС без нашей наценки.
          {market.assumed_vat > 0 && ' Для ' + market.assumed_vat + ' из ' + sample + ' аналогов начислили ' + vat + ' сверху.'}</p>
        <p>Та же модель, год и мощность, разница в пробеге до 1 000 км. Города и комплектации могут отличаться.
          Сначала проверяем дешёвые объявления, поэтому оценка может быть занижена.</p>
      </div>
    </div>
  );
}

function Selection({ offers, estimates, admin }: {
  offers: Offer[];
  estimates: MarketEstimate[] | null;
  admin: boolean;
}) {
  const first = offers[0];
  const [expanded, setExpanded] = useState<number | null>(null);
  const coverage = Object.entries(first.coverage ?? {});
  return (
    <section className="ready-group" aria-label={first.brand + ' ' + first.model}>
      <div className="ready-heading">
        <div>
          <h2>{first.brand} {first.model} {localized(first.requested || '')}</h2>
          <span>{title(first.geography)}</span>
        </div>
        {admin ? <details>
          <summary>{first.limited ? 'Неполная проверка' : 'Охват поиска'}<Icon name="down"/></summary>
          <div className="ready-coverage">
            <strong>До {first.depth} объявлений на выдачу</strong>
            {coverage.map(([scope, status]) => {
              const [source, city] = scope.split('/');
              return <div key={scope}>{platforms[source]} · {title(city)} — {statuses[status] || 'нет сведений'}</div>;
            })}
          </div>
        </details> : first.limited && <span>Неполная проверка</span>}
      </div>
      {offers.map(item => {
        const market = estimates?.find(m => m.run === item.run && m.position === item.position);
        const delta = Number(market?.difference_pct);
        const show = expanded === item.position;
        return (
          <article className="ready-offer" key={item.position}>
            <OfferPhoto item={item}/>
            <div className="ready-spec">
              <strong>{item.year} г. · {format.format(item.mileage)} км · {item.city}</strong>
              <span>{localized(item.variant) || item.trim || 'Версия не указана'}</span>
              <span>{[item.color && 'Кузов ' + localized(item.color), item.interior && 'салон ' + localized(item.interior)].filter(Boolean).join(' · ') || 'Цвет не указан'}</span>
            </div>
            <div className="ready-time">
              {item.demo && <strong>{admin && item.source && platforms[item.source] + ' · '}Демо</strong>}
              {admin && !item.demo && item.source && item.url &&
                <a href={item.url} target="_blank" rel="noopener noreferrer">{platforms[item.source]} <Icon name="external"/></a>}
              <span>Проверено {times.format(new Date(item.checked))}</span>
              <span>До {times.format(new Date(item.expires))}</span>
              {item.admitted && <span>Возраст по дате допуска</span>}
            </div>
            <div className="ready-price">
              <strong>{format.format(Number(item.total))} ₽</strong>
              <span>{item.vat === 'included' ? 'НДС в цене продавца' :
                (item.vat === 'unknown' ? 'НДС не указан, начислен' : 'НДС начислен') +
                (item.vat_rate == null ? '' : ' ' + (Number(item.vat_rate) * 100).toLocaleString('ru-RU') + '%')}</span>
              {!item.demo && (market?.median_rub != null ? (
                <button type="button" className="ready-price-check"
                  data-level={delta < -5 ? 'low' : delta > 5 ? 'high' : 'mid'}
                  aria-expanded={show} aria-controls={'market-' + item.run + '-' + item.position}
                  aria-label={'Сравнение с рынком. ' + priceLabel(delta)}
                  onClick={() => setExpanded(show ? null : item.position)}>
                  {priceLabel(delta)} <Icon name="down"/>
                </button>
              ) : <span>{estimates === null ? 'Оценка недоступна' : 'Мало аналогов'}</span>)}
            </div>
            <a className="ready-download" href={endpoint + '/' + item.run + '/' + item.position + '/pdf'}
              aria-label={'Скачать PDF ' + item.brand + ' ' + item.model + ' ' + item.city + ' №' + item.position}>
              <Icon name="document"/>Скачать PDF
            </a>
            {show && market?.median_rub != null && <Comparison item={item} market={market}/>}
          </article>
        );
      })}
    </section>
  );
}

type Summary = {
  id: string;
  name: string;
  variant: string;
  area: string;
  colors: string[];
  mileage: number;
  days: number;
  year_from: number | null;
  year_to: number | null;
  demand: { count_15: number; count_90: number; mail: number; web: number };
  pinned: boolean;
  state: string;
  offers: number;
  last_checked: string | null;
  sample: number | null;
  minimum: string | null;
  median: string | null;
  delta_7: string | null;
  delta_30: string | null;
  coverage: Record<string, string>;
};

type Overview = {
  profiles: Summary[];
  requests: number;
  unknown: number;
  first: string | null;
  last: string | null;
  sources: string[];
  worker: boolean;
  daily: string | null;
};

const states: Record<string, string> = {
  requested: 'Проверка запрошена', pending: 'В очереди', running: 'Идёт сбор',
  staged: 'Публикация', done: 'Сбор завершён', failed: 'Сбой сбора',
  obsolete: 'Заменено', waiting: 'Ожидает сбора',
};
const activeStates = new Set(['requested', 'running', 'pending', 'staged']);
const calendar = new Intl.DateTimeFormat('ru-RU', { timeZone: 'Europe/Samara' });
function rub(value: string | null) {
  return value == null ? '—' : format.format(Number(value)) + ' ₽';
}

function Profiles({ data, admin, reload }: {data: Overview; admin: boolean; reload: () => void}) {
  const [pending, setPending] = useState('');
  const [notice, setNotice] = useState('');
  const [query, setQuery] = useState('');
  const items = data.profiles.filter(p => normalized(p.name + p.variant + p.area).includes(normalized(query)));
  const canCheck = data.worker && data.sources.length > 0;
  async function recheck(item: Summary) {
    setPending(item.id);
    setNotice('');
    try {
      const response = await fetch(endpoint + '/' + item.id + '/recheck', { method: 'POST' });
      if (response.ok) {
        setNotice('Запрошена перепроверка ' + item.name);
        reload();
      } else {
        setNotice((await response.json()).detail || 'Проверка недоступна');
      }
    } catch {
      setNotice('Не удалось передать запрос. Обновите список.');
    } finally {
      setPending('');
    }
  }
  return (
    <section className="ready-overview">
      <div className="ready-meta">
        <div><span>Заявки за 90 дней</span><strong>{data.requests}</strong>
          <small>{data.first && data.last ? calendar.format(new Date(data.first)) + ' — ' + calendar.format(new Date(data.last)) : 'Нет обращений'}</small></div>
        <div><span>Профили поиска</span><strong>{data.profiles.length}</strong><small>Без модели · {data.unknown} заявок</small></div>
        <div><span>Сбор по воскресеньям</span><strong>{data.daily || 'Отключён'}</strong>
          <small>{data.worker ? 'Воркер подключён' : 'Нет сигнала от воркера'}</small></div>
        {admin && <div><span>Источники</span><strong>{data.sources.length} из 3</strong>
          <small>{data.sources.map(s => platforms[s]).join(' · ') || 'Нет активных каналов'}</small></div>}
      </div>
      {admin && data.worker && !canCheck && <p className="ready-warning"><Icon name="info"/>Подключите парсеры площадок или выгрузки с ценами и карточками.</p>}
      <div className="ready-profile-heading">
        <h2>Профили на неделю</h2>
        <input aria-label="Найти профиль" type="search" value={query} placeholder="Марка, модель или город" onChange={e => setQuery(e.target.value)}/>
      </div>
      {notice && <p role="status">{notice}</p>}
      <div className="ready-profile-list">
        <div className="ready-columns" aria-hidden="true">
          <span>Место и профиль</span><span>За 15 дней</span><span>За 90 дней</span><span>Статус</span><span>КП</span>
        </div>
        {items.map(item => (
          <details key={item.id}>
            <summary>
              <span className="ready-identity"><b>{data.profiles.indexOf(item) + 1}</b>
                <span><strong>{item.name} {localized(item.variant)}</strong>
                  <small>{title(item.area)}{item.pinned && ' · Закреплено'}</small>
                </span>
              </span>
              <span><small>15 дней · </small>{item.demand.count_15}</span>
              <span><small>90 дней · </small>{item.demand.count_90}</span>
              <span>{states[item.state] || item.state}
                {admin && item.state === 'running' && data.sources.length > 0 && <>
                  {' · '}охват {new Set(Object.keys(item.coverage).map(scope => scope.split('/')[0])).size} из {data.sources.length}
                </>}
              </span>
              <span><small>КП · </small>{item.offers}/3</span>
              <Icon name="down"/>
            </summary>
            <div className="ready-profile-body">
              <div><strong>Условия поиска</strong>
                <p>{[item.year_from && 'от ' + item.year_from + ' г.', item.year_to && 'до ' + item.year_to + ' г.',
                  item.colors.map(localized).join(', '), 'до ' + format.format(item.mileage) + ' км', 'за ' + item.days + ' дн.'].filter(Boolean).join(' · ')}</p>
                <p>Почта · {item.demand.mail}　По ссылке · {item.demand.web}</p>
                {item.last_checked && <p>Последняя проверка {times.format(new Date(item.last_checked))}</p>}
              </div>
              <div><strong>Наблюдаемая выборка</strong>
                {item.sample ? <>
                  <p>Машин · {item.sample}　Минимум · {rub(item.minimum)}</p>
                  <p>Медиана с НДС без наценки · {rub(item.median)}</p>
                  <p>Изменение за 7 дней · {rub(item.delta_7)}　За 30 дней · {rub(item.delta_30)}</p>
                </> : <p>Нет сопоставимых цен</p>}
              </div>
              {admin && <div>
                {Object.entries(item.coverage).map(([scope, state]) => {
                  const [source, city] = scope.split('/');
                  return <p key={scope}>{platforms[source]} · {title(city)} — {statuses[state]}</p>;
                })}
                <button className="history-refresh" type="button" disabled={!canCheck || !!pending || activeStates.has(item.state)}
                  onClick={() => recheck(item)}><Icon name="refresh"/>{pending === item.id ? 'Отправляем…' : 'Перепроверить'}</button>
              </div>}
            </div>
          </details>
        ))}
        {!items.length && <p className="ready-empty">{query ? 'Нет совпадений' : 'Список профилей ещё не сформирован'}</p>}
      </div>
    </section>
  );
}

export default function ReadyOffers({ admin }: {admin: boolean}) {
  const [offers, setOffers] = useState<Offer[] | null>(null);
  const [estimates, setEstimates] = useState<MarketEstimate[] | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [profiles, setProfiles] = useState<boolean | null>(null);
  const [overviewError, setOverviewError] = useState(false);
  const [filters, setFilters] = useState(empty);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [starting, setStarting] = useState(false);
  const [startError, setStartError] = useState('');
  const [queued, setQueued] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [now, setNow] = useState(Date.now);
  const search = useRef<HTMLInputElement>(null);
  const active = overview?.profiles.filter(p => activeStates.has(p.state)).length ?? 0;
  const canStart = Boolean(overview?.worker && overview.sources.length && overview.profiles.length);

  async function startCollection() {
    setStarting(true);
    setStartError('');
    setQueued(0);
    try {
      const result = await request<{ queued: number }>(endpoint + '/run', { method: 'POST' });
      setQueued(result.queued);
      setProfiles(true);
    } catch (e) {
      setStartError(e instanceof ApiError ? e.message : 'Не удалось подтвердить запуск. Проверьте очередь.');
    } finally {
      setRefresh(n => n + 1);
      setStarting(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    request<MarketEstimate[]>(endpoint + '/market', { signal: controller.signal, cache: 'no-store' })
      .then(data => { if (!controller.signal.aborted) setEstimates(data); })
      .catch(() => { if (!controller.signal.aborted) setEstimates(null); });
    request<Overview>(endpoint + '/overview', { signal: controller.signal, cache: 'no-store' }).then(data => {
      setOverview(data);
      if (!data.profiles.some(p => activeStates.has(p.state))) setQueued(0);
      setOverviewError(false);
    }).catch(() => {
      if (!controller.signal.aborted) {
        setOverview(null);
        setOverviewError(true);
      }
    });
    request<Offer[]>(endpoint, { signal: controller.signal, cache: 'no-store' }).then(items => {
      setOffers(items);
      setError('');
      setNow(Date.now());
    }).catch(e => {
      if (controller.signal.aborted) return;
      if (e instanceof ApiError && [401, 403].includes(e.status)) { setOffers(null); setOverview(null); }
      setError(e instanceof ApiError ? e.message : 'Не удалось обновить каталог. Повторите попытку.');
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const update = () => { if (!document.hidden) setRefresh(n => n + 1); };
    const timer = window.setInterval(update, active ? 10000 : 60000);
    window.addEventListener('focus', update);
    return () => { window.clearInterval(timer); window.removeEventListener('focus', update); };
  }, [active]);

  useEffect(() => {
    const next = Math.min(...(offers || []).map(o => Date.parse(o.expires)).filter(t => t > now));
    if (!Number.isFinite(next)) return;
    const timer = window.setTimeout(() => setNow(Date.now()), Math.max(50, next - Date.now() + 1));
    return () => window.clearTimeout(timer);
  }, [offers, now]);

  const current = (offers || []).filter(o => Date.parse(o.expires) > now);
  const showingProfiles = profiles ?? Boolean(offers && current.length === 0 && overview?.profiles.length);
  const groups = new Map<number, Offer[]>();
  const matches = current.filter(o => {
    const haystack = normalized([o.brand, o.model, o.variant, localized(o.variant), o.trim].join(' '));
    return filters.query.trim().split(/\s+/).every(word => haystack.includes(normalized(word)))
      && (!filters.city || o.city === filters.city)
      && (!filters.area || o.geography === filters.area)
      && (!filters.color || o.color === filters.color)
      && (!filters.year || String(o.year) === filters.year)
      && (!filters.vat || o.vat === filters.vat)
      && (!filters.budget || Number(o.total) <= Number(filters.budget));
  });
  for (const offer of matches) groups.set(offer.run, [...(groups.get(offer.run) || []), offer]);

  function field(name: keyof typeof empty, value: string) {
    setFilters(previous => ({ ...previous, [name]: value }));
  }
  function options(name: 'city' | 'color' | 'year' | 'area', label: string, all: string) {
    const values = current.map(o => String(name === 'area' ? o.geography : o[name]));
    return <label>{label}
      <select value={filters[name]} onChange={e => field(name, e.target.value)}>
        <option value="">{all}</option>
        {[...new Set([...values, filters[name]])].filter(Boolean).sort().map(v =>
          <option value={v} key={v}>{title(localized(v))}</option>)}
      </select>
    </label>;
  }
  return (
    <main className="workspace ready">
      <div className="container workspace-inner">
        <div className="workspace-heading">
          <div>
            <h1>Готовые КП</h1>
            <p>До трёх проверенных машин в подборке. Нажмите на процент под ценой для сравнения с рынком. Цены с НДС, время самарское.</p>
          </div>
          <div className="ready-actions">
            <button type="button" className="history-refresh" disabled={loading} onClick={() => setRefresh(n => n + 1)}>
              <Icon name="refresh"/>{loading ? 'Обновляем…' : 'Обновить'}
            </button>
            {admin && <button type="button" className="ready-start" onClick={startCollection}
              title="Собрать КП по всем активным профилям" disabled={!canStart || starting || queued > 0 || active > 0}>
              {starting ? 'Запускаем…' : active || queued ? 'Сбор запущен' : 'Запустить сейчас'}
            </button>}
          </div>
        </div>
        {startError && <p className="error" role="alert">{startError}</p>}
        {overview && (active > 0 || queued > 0) && <p className="ready-progress" role="status">
          {queued > 0 && <>Принято профилей — {queued}. </>}
          {active > 0 && <>В очереди и в работе — {active}. Статусы обновляются каждые 10 секунд.</>}
        </p>}
        {error && <p className="error" role="alert">{error}</p>}
        <div className="ready-tabs">
          <button type="button" aria-pressed={!showingProfiles} onClick={() => setProfiles(false)}>Актуальные КП <span>{current.length}</span></button>
          <button type="button" aria-pressed={showingProfiles} onClick={() => setProfiles(true)}>Спрос и сбор <span>{overview?.profiles.length ?? '—'}</span></button>
        </div>
        {showingProfiles && overview && <Profiles data={overview} admin={admin} reload={() => setRefresh(n => n + 1)}/>}
        {showingProfiles && overviewError && <p role="alert">Не удалось загрузить данные о спросе. Обновите каталог.</p>}
        {!showingProfiles && offers && current.length > 0 && <>
          <div className="ready-filters">
            <label className="ready-query">Автомобиль
              <input ref={search} type="search" placeholder="Марка, модель, версия" value={filters.query} onChange={e => field('query', e.target.value)}/>
            </label>
            {options('area', 'Регион подбора', 'Все регионы')}
            {options('city', 'Город машины', 'Все города')}
            {options('color', 'Цвет кузова', 'Любой')}
            {options('year', 'Год', 'Любой')}
            <label>НДС у продавца
              <select value={filters.vat} onChange={e => field('vat', e.target.value)}>
                <option value="">Любой</option><option value="included">Включён</option><option value="excluded">Без НДС</option>
                <option value="unknown">Не указан</option>
              </select>
            </label>
            <label>Цена КП до, ₽
              <input inputMode="numeric" placeholder="Без лимита" value={filters.budget ? format.format(Number(filters.budget)) : ''}
                onChange={e => field('budget', e.target.value.replace(/\D/g, '').slice(0, 12))}/>
            </label>
          </div>
          <div className="ready-count">
            <span aria-live="polite">Подборок {groups.size} · КП {matches.length} из {current.length}</span>
            {Object.values(filters).some(Boolean) && <button className="text-button" onClick={() => {setFilters(empty); search.current?.focus();}}>Сбросить фильтры</button>}
          </div>
          {matches.length === 0 && <p className="ready-empty">Нет КП с такими параметрами. Попробуйте изменить фильтры.</p>}
          {Array.from(groups, ([id, group]) => <Selection key={id} offers={group} estimates={estimates} admin={admin}/>)}
          <p className="ready-note">Перед отправкой клиенту уточните цену и наличие у продавца. Срок действия каждого КП указан в PDF.</p>
        </>}
        {!showingProfiles && offers && !current.length && !error && <div className="ready-empty">
          <h2>Пока нет актуальных КП</h2>
          <p>Здесь появятся подборки после проверки объявлений. КП доступны до семи дней с момента проверки.</p>
          <a href="/quote">Создать КП по ссылке →</a>
        </div>}
      </div>
    </main>
  );
}
