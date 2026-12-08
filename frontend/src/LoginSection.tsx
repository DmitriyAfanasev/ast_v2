import { useState, type FormEvent } from 'react';
import { login, register } from './auth';

export default function LoginSection() {
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [registering, setRegistering] = useState(() => new URLSearchParams(window.location.search).get('mode') === 'register');

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setError('');
    setBusy(true);
    const data = new FormData(event.currentTarget);
    try {
      if (registering) {
        if (data.get('password') !== data.get('password_confirmation')) {
          setError('Пароли не совпадают');
          return;
        }
        await register({ email: data.get('email'), password: data.get('password') });
      }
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
          <h1>{registering ? 'Регистрация' : 'Вход'}<span>.</span></h1>
          <p className="small">{registering ? 'Создайте учётную запись для работы с КП.' : 'Войдите в свою учётную запись.'}</p>
          <form onSubmit={submitLogin}>
            <input name="email" type="email" autoComplete="username" aria-label="Логин (email)" placeholder="Логин (email)" required/>
            <input name="password" type="password" autoComplete={registering ? 'new-password' : 'current-password'} aria-label="Пароль" placeholder={registering ? 'Пароль — от 12 символов' : 'Пароль'} minLength={registering ? 12 : undefined} required/>
            {registering && <input name="password_confirmation" type="password" autoComplete="new-password" aria-label="Повторите пароль" placeholder="Повторите пароль" minLength={12} required/>}
            <button className="button orange" disabled={busy}>{busy ? 'Подождите…' : registering ? 'Зарегистрироваться' : 'Войти'}</button>
          </form>
          {error && <p role="alert" className="error">{error}</p>}
          <div className="auth-links">
            <span>Забыли пароль? Обратитесь к администратору.</span>
            <button type="button" className="form-link" onClick={() => { setError(''); setRegistering(!registering); }}>{registering ? 'Уже есть аккаунт? Войти' : 'Создать аккаунт'}</button>
          </div>
        </div>
      </div>
    </section>
  );
}
