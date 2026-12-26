import Demo from './Demo';
import Icon from './WorkspaceIcon';
import './entry.css';
import './landing.css';

const features = [
  {
    icon: 'search',
    title: 'Поиск по рынку',
    description: 'Вставьте ссылку или опишите автомобиль. Сравните цены в объявлениях и проверьте наличие у продавца.',
  },
  {
    icon: 'price',
    title: 'Расчёт с НДС',
    description: 'Учтите расходы, стоимость подбора и ставку НДС. Проверьте итоговую цену перед отправкой клиенту.',
  },
  {
    icon: 'document',
    title: 'Готовое предложение',
    description: 'Скачайте КП в формате JPEG с логотипом компании или без него и отправьте клиенту в мессенджере.',
  },
] as const;

const benefits = [
  '25 запросов на КП в день',
  'Поиск по ссылке или описанию',
  'Фирменное или обезличенное КП',
];

function Hero() {
  return (
    <section className="hero">
      <div className="container hero-content">
        <p className="eyebrow">Для лизинга и автобизнеса</p>
        <h1>Подбор авто<br/>для бизнеса<span>.</span></h1>
        <p className="hero-description">Сравните цены на автомобили, рассчитайте стоимость с НДС и подготовьте коммерческое предложение для клиента.</p>
        <div className="hero-actions">
          <a className="button orange" href="#access">Получить доступ <Icon name="arrow"/></a>
          <a className="button outline" href="#demo"><Icon name="play"/>Посмотреть пример</a>
        </div>
      </div>
    </section>
  );
}

function Features() {
  return (
    <section className="features" id="features">
      <div className="container">
        <p className="eyebrow">Возможности</p>
        <h2>От запроса до предложения</h2>
        <div className="feature-grid">
          {features.map(({ icon, title, description }, index) => (
            <article key={title}>
              <div className="feature-symbol" aria-hidden="true"><Icon name={icon}/>0{index + 1}</div>
              <h3>{title}</h3>
              <p>{description}</p>
            </article>
          ))}
        </div>
      </div>
    </section>
  );
}

function Audience() {
  return (
    <>
      <section className="audience">
        <div className="container audience-grid">
          <div>
            <h2>Для тех, кто работает с автомобилями каждый день.</h2>
            <p>Не заменяет опыт менеджера. Собирает поиск, проверку и расчёт в один рабочий процесс.</p>
          </div>
          <div>
            <h3>Лизинг-менеджеру</h3>
            <p>Подберите автомобиль под запрос клиента, уточните наличие и стоимость с НДС. Подготовьте основу для согласования — без обещания автоматического одобрения лизинга.</p>
            <h3>Закупщику автосалона</h3>
            <p>Сопоставьте цены, оцените расходы и маржу, сохраните историю поиска и ответы продавца по конкретной машине.</p>
          </div>
        </div>
      </section>
      <div className="landing-benefits">
        <ul className="container">
          {benefits.map(benefit => <li key={benefit}><span aria-hidden="true">✓</span>{benefit}</li>)}
        </ul>
      </div>
    </>
  );
}

function Access() {
  return (
    <section className="access-section" id="access" aria-labelledby="access-title">
      <div className="container access-panel">
        <div>
          <h2 id="access-title">Создайте первое КП</h2>
          <p>Зарегистрируйтесь, чтобы подобрать автомобиль и&nbsp;подготовить предложение с&nbsp;НДС. Собственные ключи ИИ не нужны.</p>
        </div>
        <div className="access-actions">
          <a className="entry-primary" href="/auth?mode=register">
            Зарегистрироваться <span aria-hidden="true">→</span>
          </a>
          <a className="access-sign-in" href="/auth">Уже есть аккаунт? <strong>Войти</strong></a>
        </div>
      </div>
    </section>
  );
}

export default function LandingPage() {
  return (
    <main className="landing">
      <Hero/>
      <Features/>
      <Demo/>
      <Audience/>
      <Access/>
    </main>
  );
}
