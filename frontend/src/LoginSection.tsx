import { useState, type FormEvent } from 'react';
import { confirmEmail, login, profileSetupHash, register, resendVerification } from './auth';

type Mode = 'login' | 'register' | 'resend' | 'verify';

const copy: Record<Mode, { title: string; description: string; action: string }> = {
  login: { title: 'Вход', description: 'Войдите в свою учётную запись.', action: 'Войти' },
  register: { title: 'Регистрация', description: 'Укажите email. По ссылке из письма вы сможете задать пароль.', action: 'Отправить письмо' },
  resend: { title: 'Новое письмо', description: 'Запросите новую ссылку на адрес, указанный при регистрации.', action: 'Отправить ссылку' },
  verify: { title: 'Подтверждение почты', description: 'Задайте пароль, чтобы подтвердить адрес и завершить регистрацию.', action: 'Подтвердить почту' },
};

function initialMode(): Mode {
  const mode = new URLSearchParams(window.location.search).get('mode');
  return mode === 'register' || mode === 'resend' || mode === 'verify' ? mode : 'login';
}

export default function LoginSection() {
  const [mode, setMode] = useState(initialMode);
  const [email, setEmail] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token') ?? '';
  const validLink = /^[A-Za-z0-9_-]{43}$/.test(token);
  const { title, description, action } = copy[mode];

  function switchMode(next: Mode, message = '') {
    const url = next === 'login' ? '/auth' : `/auth?mode=${next}`;
    window.history.replaceState(null, '', url);
    setMode(next);
    setError('');
    setNotice(message);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const data = new FormData(event.currentTarget);
    const password = data.get('password');
    setError('');
    setNotice('');
    setBusy(true);
    try {
      if (mode === 'verify') {
        if (password !== data.get('password_confirmation')) {
          setError('Пароли не совпадают');
          return;
        }
        await confirmEmail(token, password);
        window.location.replace(`/quote${profileSetupHash}`);
      } else if (mode === 'register') {
        await register(email);
        switchMode('resend', 'Письмо отправлено. Проверьте входящие и папку «Спам».');
      } else if (mode === 'resend') {
        await resendVerification(email);
        setNotice('Если адрес ждёт подтверждения и с последней отправки прошло две минуты, мы отправили новую ссылку. Проверьте также папку «Спам».');
      } else {
        await login({ email, password });
        window.location.assign('/quote');
      }
    } catch (value) {
      setError(value instanceof Error ? value.message : 'Не удалось выполнить запрос');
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
          <h1>{title}<span>.</span></h1>
          <p className="small">{description}</p>
          {mode === 'verify' && !validLink ? (
            <p role="alert" className="error">Ссылка неполная. Запросите новую ссылку.</p>
          ) : (
            <form key={mode} onSubmit={submit}>
              {mode !== 'verify' && (
                <input name="email" type="email" autoComplete="username" aria-label="Электронная почта" placeholder="Электронная почта" maxLength={254} value={email} onChange={event => setEmail(event.target.value)} required disabled={busy}/>
              )}
              {(mode === 'login' || mode === 'verify') && (
                <input name="password" type="password" autoComplete={mode === 'verify' ? 'new-password' : 'current-password'} aria-label="Пароль" placeholder={mode === 'verify' ? 'Пароль — от 12 символов' : 'Пароль'} minLength={mode === 'verify' ? 12 : undefined} maxLength={1024} required disabled={busy}/>
              )}
              {mode === 'verify' && (
                <input name="password_confirmation" type="password" autoComplete="new-password" aria-label="Повторите пароль" placeholder="Повторите пароль" minLength={12} maxLength={1024} required disabled={busy}/>
              )}
              <button className="button orange" disabled={busy}>{busy ? 'Подождите…' : action}</button>
            </form>
          )}
          {notice && <p role="status">{notice}</p>}
          {error && <p role="alert" className="error">{error}</p>}
          <div className="auth-links">
            {mode === 'login' && <span>Забыли пароль? Обратитесь к администратору.</span>}
            {(mode === 'login' || mode === 'resend') && (
              <button type="button" className="text-button" disabled={busy} onClick={() => switchMode('register')}>Создать аккаунт</button>
            )}
            {mode !== 'resend' && (
              <button type="button" className="text-button" disabled={busy} onClick={() => switchMode('resend')}>Запросить новую ссылку</button>
            )}
            {mode !== 'login' && (
              <button type="button" className="text-button" disabled={busy} onClick={() => switchMode('login')}>Перейти ко входу</button>
            )}
          </div>
        </div>
      </div>
    </section>
  );
}
