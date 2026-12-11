import Demo from './Demo';
import './entry.css';

const features = [
  {
    icon: '⌕',
    title: 'Видеть рынок',
    description: 'Сравнивайте найденные цены и источники. Начинайте с машин в России; объявления и подтверждённое наличие показаны отдельно.',
  },
  {
    icon: '▦',
    title: 'Не терять маржу',
    description: 'Учитывайте затраты и услуги подбора до отправки цены клиенту. НДС 16–22% — сразу в итоговом расчёте.',
  },
  {
    icon: '♧',
    title: 'Доводить до предложения',
    description: 'Подготовьте КП в JPEG с прозрачной структурой стоимости — для следующего разговора с клиентом.',
  },
];

const benefits = [
  '25 запросов на КП в день',
  'Поиск по ссылке или описанию',
  'Фирменное или обезличенное КП',
];

function Hero() {
  return (
    <section className="hero">
      <div className="container hero-content">
        <p>ДЛЯ ЛИЗИНГА И АВТОБИЗНЕСА</p>
        <h1>Автоподбор ИИ</h1>
        <h2>От запроса клиента —<br/> к предложению с НДС.</h2>
        <p className="hero-description">Найдите автомобиль, сравните цены, проверьте наличие и подготовьте КП. Меньше разрозненных объявлений — больше внимания сделке.</p>
        <div className="hero-actions">
          <a className="button orange" href="#access">Получить доступ　→</a>
          <a className="button outline" href="#demo">▷　Посмотреть пример</a>
        </div>
        <p className="small">Регистрация на сайте · Без собственных ключей ИИ</p>
      </div>
    </section>
  );
}

function Features() {
  return (
    <section className="features">
      <div className="container">
        <p className="eyebrow">ВАША РАБОТА — СДЕЛКА, А НЕ СБОР ВКЛАДОК</p>
        <h2>Дайте клиенту аргументированное предложение,<br/> а не просто ссылку.</h2>
        <div className="feature-grid">
          {features.map(({ icon, title, description }) => (
            <article key={title}>
              <span className="icon">{icon}</span>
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
          <p>Зарегистрируйтесь, чтобы подобрать автомобиль и&nbsp;подготовить предложение с&nbsp;НДС.</p>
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
    <main>
      <Hero/>
      <Features/>
      <Demo/>
      <Audience/>
      <Access/>
    </main>
  );
}
