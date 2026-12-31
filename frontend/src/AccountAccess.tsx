import { useEffect, useState } from 'react';
import { request } from './api';
import BotLinks from './BotLinks';

const methods = { email: 'Почта', telegram: 'Telegram', max: 'MAX' };
const actions = { register: 'Регистрация', login: 'Вход на сайт', link: 'Подключение', merge: 'Объединение аккаунтов' };
type Access = {
  methods: (keyof typeof methods)[];
  events: { action: keyof typeof actions; method: keyof typeof methods; created_at: string }[];
};

export default function AccountAccess() {
  const [access, setAccess] = useState<Access | null>();
  useEffect(() => {
    const controller = new AbortController();
    request<Access>('/api/auth/access', { signal: controller.signal })
      .then(setAccess).catch(() => setAccess(null));
    return () => controller.abort();
  }, []);

  return (
    <section className="account-access">
      <h2>Способы входа</h2>
      {!access ? <p role="status">{access === null ? 'Не удалось загрузить историю входов.' : 'Загружаем…'}</p> : <>
        <ul className="access-methods">
          {access.methods.map(method => <li key={method}>{methods[method]} ✓</li>)}
        </ul>
        {access.methods.length < 3 && <details>
          <summary>Как подключить другой способ входа?</summary>
          {access.methods.includes('email')
            ? <p>Откройте личный чат с ботом и выберите «Войти по почте». Введите адрес этого кабинета и подтвердите его кодом из письма.</p>
            : <p>В настройках бота выберите «Добавить почту» и подтвердите адрес. Затем задайте пароль через «Забыли пароль?» на сайте. Если кабинет с этой почтой уже есть, выберите «Объединить с почтовым аккаунтом».</p>}
          {!access.methods.includes('email') && access.methods.length === 1 && <p>Для второго мессенджера получите код в настройках первого и выберите «Подключить через другой бот» во втором.</p>}
          <BotLinks/>
        </details>}
        <h2>История входов и регистрации</h2>
        {!access.events.length && <p>Новых событий пока нет.</p>}
        <ol className="access-events">
          {access.events.map(({ action, method, created_at }, index) => (
            <li key={index}>
              <span>{actions[action]} · <strong>{methods[method]}</strong></span>
              <time dateTime={created_at}>{new Date(created_at).toLocaleString('ru-RU', { dateStyle: 'medium', timeStyle: 'short' })}</time>
            </li>
          ))}
        </ol>
      </>}
    </section>
  );
}
