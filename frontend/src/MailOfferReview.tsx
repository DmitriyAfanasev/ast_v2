import { useMemo, useState } from 'react';
import MailCalculation, { type OfferCalculation } from './MailCalculation';
import Icon from './WorkspaceIcon';

export type ReviewGroup = { name: string; urls: string[]; budget_rub: string | null };
export type ListingPick = { position: number; url: string };
export type OfferBatch = {
  id: string;
  picks: ListingPick[];
  prices: { vehicle: string; calculation: OfferCalculation }[];
};
type Props = {
  reason: string;
  groups: ReviewGroup[];
  preview?: OfferBatch | null;
  sender: string;
  disabled: boolean;
  prepare: (picks: ListingPick[]) => void;
  confirm: (id: string) => void;
};

const rubles = new Intl.NumberFormat('ru-RU', {
  style: 'currency', currency: 'RUB', minimumFractionDigits: 0, maximumFractionDigits: 2,
});

function cardsByPosition(reason: string, groups: ReviewGroup[]) {
  const cards = groups.map(() => new Map<string, { label: string; rejection: string }>());
  const summary: string[] = [];
  for (const line of reason.split('\n')) {
    const card = /^• (.{1,140}, (?:Авто\.ру|Дром|Авито)) (https:\/\/(?:auto\.ru|auto\.drom\.ru|www\.avito\.ru)\/[^\s,]+)(, [\d ]+ ₽)? — (.+)$/u.exec(line);
    if (card) {
      const [, title, url, price = '', rejection] = card;
      const position = groups.findIndex((g, index) => g.urls.includes(url) && !cards[index].has(url));
      if (position >= 0) {
        cards[position].set(url, { label: title + price, rejection });
        continue;
      }
    }
    summary.push(line);
  }
  return { cards, summary: summary.join('\n').trim() };
}

export default function MailOfferReview({ reason, groups, preview, sender, disabled, prepare, confirm }: Props) {
  const { cards, summary } = useMemo(() => cardsByPosition(reason, groups), [reason, groups]);
  const [active, setActive] = useState(() => Math.max(0, cards.findIndex(group => group.size)));
  const [selected, setSelected] = useState(() => new Map(preview?.picks.map(p => [p.position, p.url])));
  const picks = groups.flatMap((_, position) => {
    const url = selected.get(position);
    return url && cards[position].has(url) ? [{ position, url }] : [];
  });
  const ready = preview && preview.picks.length === picks.length && picks.every(
    (p, i) => preview.picks[i].position === p.position && preview.picks[i].url === p.url,
  );
  const duplicate = new Set(picks.map(p => p.url)).size !== picks.length;
  const amounts = ready ? preview.prices.map((price, i) => {
    const budget = groups[picks[i].position].budget_rub;
    const total = Number(price.calculation.total_rub);
    return { ...price, total, budget, excess: budget ? total - Number(budget) : 0 };
  }) : [];

  function choose(url: string) {
    const next = new Map(selected);
    if (next.get(active) === url) next.delete(active);
    else next.set(active, url);
    setSelected(next);
  }

  function send() {
    if (!ready) return;
    const lines = amounts.map(({ vehicle, total, excess }) =>
      vehicle + ' — ' + rubles.format(total) + (excess > 0 ? ' (выше бюджета на ' + rubles.format(excess) + ')' : ''));
    if (window.confirm([
      'Отправить КП одним письмом? Вложений — ' + picks.length + '.',
      lines.join('\n'),
      'Получатель — ' + sender + '. Копии получат участники переписки по обычным правилам.',
      'Дополнить отправленный ответ другим КП в этой заявке не получится.',
    ].join('\n\n'))) confirm(preview.id);
  }

  return <>
    <div className="mail-review-reason">{summary}</div>
    <div className="mail-pick-tabs" role="group" aria-label="Автомобили в заявке">
      {groups.map((group, i) => <button key={i} type="button" aria-pressed={i === active}
        onClick={() => setActive(i)}>
        {group.name} · {cards[i].size}{selected.has(i) ? ' ✓' : ''}
      </button>)}
    </div>
    <div className="mail-review-reason mail-pick-list" key={active}>
      {!cards[active]?.size && 'Для этой машины нет доступных ссылок.'}
      {Array.from(cards[active] ?? []).map(([url, card]) => {
        const checked = selected.get(active) === url;
        return <div key={url} className={'mail-review-card' + (checked ? ' is-selected' : '')}>
          <div>
            <strong>{card.label}</strong>{' '}
            <a href={url} target="_blank" rel="noopener noreferrer">Открыть объявление</a>
            <div>{card.rejection}</div>
          </div>
          <button type="button" className="mail-retry" aria-pressed={checked}
            disabled={disabled} onClick={() => choose(url)}>
            <Icon name="document"/>{checked ? 'Снять выбор' : 'Выбрать для КП'}
          </button>
        </div>;
      })}
    </div>
    <div className="mail-pick-summary" aria-live="polite">
      <strong>Выбрано {picks.length} из {groups.length}</strong>
      {picks.map(({ position, url }) => <div key={position}>
        {groups[position].name} — <a href={url} target="_blank" rel="noopener noreferrer">
          {cards[position].get(url)?.label}
        </a>
      </div>)}
      {duplicate && <p role="alert">Выберите разные объявления для каждой машины.</p>}
      {!ready && <span>Сначала проверьте расчёт. Письмо уйдёт только после подтверждения.</span>}
    </div>
    {ready && <div className="mail-draft-grid">
      {amounts.map(({vehicle, calculation, budget, excess}, index) => <section key={index}>
        <strong>{vehicle}</strong>
        <MailCalculation value={calculation}/>
        <div className={excess > 0 ? 'mail-over-budget' : ''}>
          {budget ? 'Бюджет — ' + rubles.format(Number(budget)) : 'Бюджет не определён. Сверьте цену с письмом.'}
          {excess > 0 && <strong> Выше бюджета на {rubles.format(excess)}</strong>}
        </div>
      </section>)}
    </div>}
    {ready ? <button className="mail-retry mail-pick-primary" disabled={disabled} onClick={send}>
      Отправить КП ({picks.length})
    </button> : <button className="mail-retry mail-pick-primary" disabled={disabled || !picks.length || duplicate}
      onClick={() => prepare(picks)}>Подготовить КП ({picks.length})</button>}
  </>;
}
