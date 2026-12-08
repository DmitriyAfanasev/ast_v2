import Demo from './Demo';
import LoginSection from './LoginSection';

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
  '30 поисков в день на менеджера',
  'Ваша ссылка или поисковый запрос',
  'Регистрация на сайте',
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
      <div className="benefits">
        <div className="container">
          {benefits.map(benefit => <div key={benefit}><span>✓</span> {benefit}</div>)}
        </div>
      </div>
    </>
  );
}

function Access() {
  return (
    <section className="access" id="access">
      <div className="container access-grid">
        <div>
          <p className="eyebrow">СЛЕДУЮЩИЙ ЗАПРОС — УЖЕ В СЕРВИСЕ</p>
          <h2>Получите доступ к Автоподбору ИИ.</h2>
          <p>Создайте учётную запись и приступайте к работе.</p>
        </div>
        <div>
          <a className="button orange" href="/auth?mode=register">Зарегистрироваться</a>
          <a className="form-link" href="/auth">У меня есть логин — войти</a>
        </div>
      </div>
    </section>
  );
}

export default function LandingPage({ isAuth }: { isAuth: boolean }) {
  return (
    <main>
      {isAuth ? <LoginSection/> : <Hero/>}
      <Features/>
      <Demo/>
      <Audience/>
      {!isAuth && <Access/>}
    </main>
  );
}
