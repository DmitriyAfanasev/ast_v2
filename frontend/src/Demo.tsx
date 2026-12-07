import { useState } from 'react';

const roles = ['Лизинг-менеджер', 'Закупщик'];
const steps = [
  {
    label: '⌕  1. Поиск',
    title: 'Сравните предложения',
    text: 'Поиск по запросу или ваша ссылка на объявление. Цена, город и источник — рядом, а не в десятке открытых вкладок.',
  },
  {
    label: '◯  2. Проверка',
    title: 'Отделите объявление от факта',
    text: 'Сервис повторно проверяет объявление. Переписка через Telegram начинается, когда продавец открывает персональную ссылку бота. До его ответа наличие не считается подтверждённым.',
  },
  {
    label: '▦  3. Расчёт',
    title: 'Посчитайте стоимость под ключ',
    text: 'Добавьте доставку, оформление, проверку и свою маржу. Измените НДС — итог пересчитается сразу.',
  },
  {
    label: '♧  4. КП',
    title: 'Покажите клиенту итог',
    text: 'Скачайте КП в JPEG и отправьте привычным способом. В рабочем сервисе КП доступно после подтверждения продавцом; автоматическая рассылка пока не включена.',
  },
];
const listings = [
  { city: 'Москва · Площадка объявлений', price: '3 850 000 ₽' },
  { city: 'Казань · Сайт дилера', price: '4 100 000 ₽' },
  { city: 'Самара · Публичная Telegram-страница', price: '3 990 000 ₽' },
];
const vatRates = [16, 17, 18, 19, 20, 21, 22];

function money(amount: number) {
  return `${Math.round(amount).toLocaleString('ru-RU')} ₽`;
}

function downloadDemoQuote(total: number, vat: number) {
  const canvas = document.createElement('canvas');
  canvas.width = 1200;
  canvas.height = 700;
  const context = canvas.getContext('2d');
  if (!context) return;

  context.fillStyle = '#f8f6f3';
  context.fillRect(0, 0, 1200, 700);
  context.fillStyle = '#f36e21';
  context.font = '24px sans-serif';
  context.fillText('ОБРАЗЕЦ · НЕ ПРЕДЛОЖЕНИЕ ПРОДАЖИ', 70, 90);
  context.fillStyle = '#151b25';
  context.font = 'bold 54px sans-serif';
  context.fillText('Toyota Camry · 2021', 70, 210);
  context.font = '28px sans-serif';
  context.fillText(`Автомобиль, затраты, услуги подбора и НДС ${vat}%`, 70, 290);
  context.fillText('Итого под ключ с НДС', 70, 420);
  context.font = 'bold 58px sans-serif';
  context.fillText(money(total), 70, 500);

  const link = document.createElement('a');
  link.download = 'demo-kp.jpg';
  link.href = canvas.toDataURL('image/jpeg', 0.92);
  link.click();
}

type DemoStepProps = {
  step: number;
  margin: number;
  vat: number;
  total: number;
  onMarginChange: (margin: number) => void;
  onVatChange: (vat: number) => void;
};

function DemoStep({ step, margin, vat, total, onMarginChange, onVatChange }: DemoStepProps) {
  switch (step) {
    case 0:
      return (
        <>
          {listings.map(({ city, price }) => (
            <div className="listing" key={city}>
              <div>Toyota Camry · 2021<small>{city}</small></div>
              <strong>{price}</strong>
            </div>
          ))}
          <p className="small listing-foot">Диапазон примера: 3 850 000–4 100 000 ₽ · средняя 3 980 000 ₽</p>
        </>
      );
    case 1:
      return (
        <div className="demo-card">
          <strong>Пример переписки</strong>
          <p>Менеджер: Автомобиль в наличии в России? Какая актуальная цена? Уточните VIN и возможность продажи с НДС.</p>
          <p>Продавец (демо): В Москве, доступен. Цена — 3 850 000 ₽. VIN и документы отправлю для проверки.</p>
          <p className="small">Ответ привязан к конкретному автомобилю. Проверка документов и условий сделки остаётся за менеджером.</p>
        </div>
      );
    case 2:
      return (
        <div className="demo-card calculator">
          <div className="listing"><span>Автомобиль + затраты</span><strong>3 925 000 ₽</strong></div>
          <label>
            Ваша маржа, ₽
            <input type="number" min="0" value={margin} onChange={event => onMarginChange(Number(event.target.value))}/>
          </label>
          <p className="small">В расчёте не меньше 200 000 ₽</p>
          <label>
            НДС
            <select value={vat} onChange={event => onVatChange(Number(event.target.value))}>
              {vatRates.map(rate => <option key={rate}>{rate}</option>)}
            </select>
          </label>
          <div className="listing"><strong>Итого с НДС</strong><strong>{money(total)}</strong></div>
        </div>
      );
    default:
      return (
        <div className="demo-card">
          <p className="eyebrow">ОБРАЗЕЦ · НЕ ПРЕДЛОЖЕНИЕ ПРОДАЖИ</p>
          <h3>Toyota Camry · 2021</h3>
          <p>Автомобиль, затраты, услуги подбора и НДС {vat}%</p>
          <p>Итого под ключ с НДС</p>
          <h3>{money(total)}</h3>
          <button className="button dark" onClick={() => downloadDemoQuote(total, vat)}>Скачать демо-КП</button>
        </div>
      );
  }
}

export default function Demo() {
  const [role, setRole] = useState(0);
  const [step, setStep] = useState(0);
  const [margin, setMargin] = useState(200_000);
  const [vat, setVat] = useState(22);
  const total = (3_925_000 + Math.max(200_000, margin || 0)) * (1 + vat / 100);

  return (
    <section className="demo" id="demo">
      <div className="container">
        <div className="section-heading">
          <div><p className="eyebrow">ОТ ПОИСКА ДО КП</p><h2>Одна задача. Четыре шага.</h2></div>
          <p className="small muted">Демонстрация · вымышленные данные</p>
        </div>
        <div className="role-tabs" role="tablist" aria-label="Для кого пример">
          {roles.map((name, index) => (
            <button key={name} role="tab" aria-selected={role === index} className={role === index ? 'active' : ''} onClick={() => setRole(index)}>
              {name}
            </button>
          ))}
        </div>
        <p className="demo-intro">
          {role === 0
            ? 'Клиенту нужна Toyota Camry для лизинга. Ваша задача — найти доступный автомобиль и дать понятную стоимость с НДС.'
            : 'Нужно найти Toyota Camry для закупки. Сравните предложения, уточните наличие и оцените итоговую стоимость.'}
        </p>
        <div className="step-tabs" role="tablist" aria-label="Этапы демонстрации">
          {steps.map(({ label }, index) => (
            <button key={label} role="tab" aria-selected={step === index} onClick={() => setStep(index)}>
              {label}
            </button>
          ))}
        </div>
        <div className="step-content" role="tabpanel">
          <div>
            <p className="eyebrow">ШАГ {step + 1} / 4</p>
            <h3>{steps[step].title}</h3>
            <p>{steps[step].text}</p>
            <p className="small">Это учебный пример, не текущие объявления и не подтверждение наличия.</p>
          </div>
          <div>
            <DemoStep step={step} margin={margin} vat={vat} total={total} onMarginChange={setMargin} onVatChange={setVat}/>
          </div>
        </div>
        <div className="demo-bottom">
          <strong>Попробуйте этот процесс на своих запросах.</strong>
          <a className="button dark" href="/#access">Оставить заявку　→</a>
        </div>
      </div>
    </section>
  );
}
