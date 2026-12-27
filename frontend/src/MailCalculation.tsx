const vatLabels = {
  included: 'Включён в цену',
  excluded: 'Не включён',
  unknown: 'Неизвестно',
};

export type OfferCalculation = {
  listing_price_rub: string;
  markup_rub: string;
  vat_status: keyof typeof vatLabels;
  applied_vat_rate: string | null;
  added_vat_rub: string;
  total_rub: string;
};

const rubles = new Intl.NumberFormat('ru-RU', {
  style: 'currency', currency: 'RUB', minimumFractionDigits: 0, maximumFractionDigits: 2,
});
const percent = new Intl.NumberFormat('ru-RU', { style: 'percent', maximumFractionDigits: 10 });

export default function MailCalculation({ value }: { value: OfferCalculation }) {
  return (
    <section className="mail-calculation">
      <h3><span>Расчёт КП</span><small>Только для сотрудников</small></h3>
      <dl>
        <div><dt>Цена объявления</dt><dd>{rubles.format(Number(value.listing_price_rub))}</dd></div>
        <div><dt>Наценка АСТ</dt><dd>{rubles.format(Number(value.markup_rub))}</dd></div>
        <div><dt>НДС в объявлении</dt>
          <dd className={value.vat_status === 'unknown' ? 'vat-unknown' : undefined}>
            {vatLabels[value.vat_status]}
          </dd>
        </div>
        <div>
          <dt>Добавлено НДС{value.applied_vat_rate !== null && ' · ' + percent.format(Number(value.applied_vat_rate))}</dt>
          <dd>{rubles.format(Number(value.added_vat_rub))}</dd>
        </div>
        <div className="calculation-total"><dt>Цена в КП</dt><dd>{rubles.format(Number(value.total_rub))}</dd></div>
      </dl>
      {value.vat_status === 'unknown' && (
        <p>В объявлении нет однозначных данных о НДС. Уточните у продавца, входит ли он в цену.</p>
      )}
    </section>
  );
}
