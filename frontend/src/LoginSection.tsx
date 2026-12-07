import { useState, type FormEvent } from 'react';
import { login } from './auth';

export default function LoginSection() {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError('');
    setBusy(true);
    const data = new FormData(event.currentTarget);
    try {
      await login({ email: data.get('email'), password: data.get('password') });
      window.location.assign('/quote');
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="auth">
      <div className="container auth-grid">
        <div>
          <p className="eyebrow">АВТОПОДБОР ИИ</p>
          <h2>Автомобиль, расчёт и КП — в одном рабочем процессе.</h2>
          <p>Для лизинг-менеджеров и закупщиков: сравните цены, уточните наличие и подготовьте предложение с НДС.</p>
          <a className="button light" href="#demo">Посмотреть демонстрацию</a>
        </div>
        <div className="auth-form">
          <h1>Вход<span>.</span></h1>
          <p className="small">Логин и пароль выдаются после одобрения анкеты.</p>
          <form onSubmit={submitLogin}>
            <input name="email" type="email" autoComplete="username" aria-label="Логин (email)" placeholder="Логин (email)" required/>
            <input name="password" type="password" autoComplete="current-password" aria-label="Пароль" placeholder="Пароль" required/>
            <button className="button orange" disabled={busy}>{busy ? 'Вход…' : 'Войти'}</button>
          </form>
          {error && <p role="alert" className="error">{error}</p>}
          <div className="auth-links">
            <span>Забыли пароль? Обратитесь к администратору.</span>
            <a href="/#access">Нет доступа? Заполнить анкету</a>
          </div>
        </div>
      </div>
    </section>
  );
}
