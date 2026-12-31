import { useState, type FormEvent } from 'react';
import {
  confirmEmail, login, profileSetupHash, register, requestPasswordReset, resendVerification, resetPassword,
} from './auth';
import { request } from './api';
import BotLinks, { messengerNames, type Messenger } from './BotLinks';
import PasswordField from './PasswordField';
import './entry.css';

type Mode = 'bot' | 'login' | 'register' | 'resend' | 'verify' | 'forgot' | 'reset';

const copy: Record<Mode, { title: string; description?: string; action: string }> = {
  bot: { title: 'Вход по коду', description: 'Введите код из личного чата с ботом. Он действует 5 минут.', action: 'Войти' },
  login: { title: 'Вход в аккаунт', action: 'Войти' },
  register: { title: 'Создать аккаунт', description: 'Отправим ссылку для подтверждения почты и создания пароля.', action: 'Отправить письмо' },
  resend: { title: 'Новое письмо', description: 'Запросите новую ссылку на адрес, указанный при регистрации.', action: 'Отправить ссылку' },
  verify: { title: 'Создайте пароль', description: 'После сохранения пароля почта подтвердится, и вы сразу войдёте в аккаунт.', action: 'Сохранить пароль и войти' },
  forgot: { title: 'Восстановление пароля', description: 'Укажите электронную почту, с которой вы регистрировались.', action: 'Отправить ссылку' },
  reset: { title: 'Новый пароль', description: 'Задайте новый пароль для входа в аккаунт.', action: 'Сохранить пароль' },
};

function initialMode(): Mode {
  const mode = new URLSearchParams(window.location.search).get('mode');
  return mode && Object.hasOwn(copy, mode) ? mode as Mode : 'login';
}

export default function LoginSection() {
  const [mode, setMode] = useState(initialMode);
  const [provider, setProvider] = useState<Messenger>();
  const [email, setEmail] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const token = new URLSearchParams(window.location.hash.slice(1)).get('token') ?? '';
  const validLink = /^[A-Za-z0-9_-]{43}$/.test(token);
  const settingPassword = mode === 'verify' || mode === 'reset';
  const { title, description, action } = copy[mode];

  function switchMode(next: Mode, message = '', messenger?: Messenger) {
    setProvider(messenger);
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
      if (mode === 'bot') {
        await request('/api/auth/bot-login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ code: String(data.get('code')).trim() }),
        });
        window.location.assign('/quote');
      } else if (settingPassword) {
        if (password !== data.get('password_confirmation')) {
          setError('Пароли не совпадают');
          return;
        }
        if (mode === 'verify') {
          await confirmEmail(token, password);
          window.location.replace(`/quote${profileSetupHash}`);
        } else {
          await resetPassword(token, password);
          switchMode('login', 'Пароль изменён. Войдите с новым паролем.');
        }
      } else if (mode === 'register') {
        await register(email);
        switchMode('resend', 'Письмо отправлено. Проверьте входящие и папку «Спам».');
      } else if (mode === 'resend') {
        await resendVerification(email);
        setNotice('Если адрес ждёт подтверждения и с последней отправки прошло две минуты, мы отправили новую ссылку. Проверьте также папку «Спам».');
      } else if (mode === 'forgot') {
        await requestPasswordReset(email);
        setNotice('Если для этого адреса есть подтверждённый аккаунт, на почту придёт ссылка. Проверьте папку «Спам».');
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
    <main className="auth-page">
      <div className="container auth-card">
        <section className="auth-form" aria-labelledby="auth-title">
          <h1 id="auth-title">{provider ? `Вход через ${messengerNames[provider]}` : title}</h1>
          {description && <p className="auth-description">{description}</p>}
          {mode === 'bot' && <>
            <details className="login-help">
              <summary>Как получить код?</summary>
              <p>Если бот предложит, нажмите «Старт». Для первого входа выберите «Войти по почте», чтобы подключить свой кабинет, или создайте аккаунт.</p>
              <p>Чтобы получить новый код, нажмите «Вход на сайт» в боте или отправьте /login.</p>
            </details>
          </>}
          {notice && <p className="auth-message" role="status">{notice}</p>}
          {settingPassword && !validLink ? (
            <p className="auth-message auth-message-error" role="alert">Ссылка неполная. Запросите новую ссылку.</p>
          ) : (
            <form key={mode} onSubmit={submit}>
              {mode === 'bot' && (
                <label className="auth-field">Одноразовый код
                  <input name="code" required autoComplete="one-time-code" autoCapitalize="none" spellCheck={false} disabled={busy} placeholder="Вставьте код из чата" pattern="[A-Za-z0-9_\-]{24}" title="Вставьте 24 символа кода"/>
                </label>
              )}
              {!settingPassword && mode !== 'bot' && (
                <label className="auth-field">
                  Электронная почта
                  <input name="email" type="email" autoComplete="username" placeholder="name@example.ru" maxLength={254} value={email} onChange={event => setEmail(event.target.value)} required disabled={busy}/>
                </label>
              )}
              {(mode === 'login' || settingPassword) && (
                <PasswordField
                  name="password"
                  newPassword={settingPassword}
                  disabled={busy}
                  onForgot={mode === 'login' ? () => switchMode('forgot') : undefined}
                />
              )}
              {settingPassword && (
                <PasswordField name="password_confirmation" newPassword disabled={busy}/>
              )}
              {error && <p className="auth-message auth-message-error" role="alert">{error}</p>}
              <button className="entry-primary" type="submit" disabled={busy}>
                {busy ? 'Подождите…' : action}<span aria-hidden="true">→</span>
              </button>
            </form>
          )}
          <div className={mode === 'login' ? 'auth-options login-options' : 'auth-options'}>
            {mode === 'login' && (
              <>
                <BotLinks busy={busy} onLogin={messenger => switchMode('bot', '', messenger)}/>
                <button type="button" className="auth-link auth-link-secondary" disabled={busy} onClick={() => switchMode('bot')}>У меня уже есть код</button>
              </>
            )}
            {(mode === 'login' || mode === 'resend') && (
              <div className="auth-option-row">
                <span>Нет аккаунта?</span>
                <button type="button" className="auth-link" disabled={busy} onClick={() => switchMode('register')}>Регистрация</button>
              </div>
            )}
            {(mode === 'register' || mode === 'verify') && (
              <button type="button" className="auth-link auth-link-secondary" disabled={busy} onClick={() => switchMode('resend')}>Запросить новую ссылку</button>
            )}
            {mode === 'reset' && (
              <button type="button" className="auth-link auth-link-secondary" disabled={busy} onClick={() => switchMode('forgot')}>Запросить ссылку для нового пароля</button>
            )}
            {mode !== 'login' && (
              <button type="button" className="auth-link" disabled={busy} onClick={() => switchMode('login')}>{mode === 'bot' ? 'Войти по почте и паролю' : 'Перейти ко входу'}</button>
            )}
          </div>
        </section>
        <aside className="auth-visual">
          <h2>Подбор автомобилей</h2>
          <p>Сравнивайте объявления и готовьте предложения с НДС.</p>
          <a href="/#demo">Посмотреть пример <span aria-hidden="true">↗</span></a>
        </aside>
      </div>
    </main>
  );
}
