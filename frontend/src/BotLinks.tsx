import { useEffect, useState } from 'react';
import { request } from './api';

export const messengerNames = { telegram: 'Telegram', max: 'MAX' };
export type Messenger = keyof typeof messengerNames;
type Names = Record<Messenger, string | null>;
const hosts = { telegram: 'https://t.me/', max: 'https://max.ru/' };
const providers: Messenger[] = ['telegram', 'max'];

function MessengerIcon({ provider }: { provider: Messenger }) {
  if (provider === 'telegram') return (
    <svg aria-hidden="true" width="24" height="24" viewBox="0 0 32 32">
      <circle cx="16" cy="16" r="16" fill="#229ED9"/>
      <path fill="white" d="M6.5 15.4 24 8.6c1-.4 1.6.1 1.4 1.2l-3 13c-.2 1.2-1 1.5-2 .8l-6-4.5c-.7-.5-.8-1-.1-1.6l6.1-5.5c.4-.4.1-.6-.3-.3l-8.3 5.2c-.7.4-1.2.5-2 .3L6.6 16.2c-.8-.2-.9-.5-.1-.8Z"/>
    </svg>
  );
  return (
    <svg aria-hidden="true" width="24" height="24" viewBox="0 0 32 32">
      <defs>
        <linearGradient id="max-brand" x1="0%" y1="100%" x2="95%" y2="10%">
          <stop stopColor="#0bc5ef"/><stop offset=".48" stopColor="#1473fc"/><stop offset="1" stopColor="#9433f5"/>
        </linearGradient>
      </defs>
      <rect width="32" height="32" rx="9" fill="url(#max-brand)"/>
      <path fill="white" fillRule="evenodd" d="M16 4.7A11.3 11.3 0 1 1 11 26c-1.4.8-3.1 1.4-4.2 1-1.1-.5-2.1-5.5-2.1-11A11.3 11.3 0 0 1 16 4.7Zm.2 5.5a5.9 5.9 0 1 1-2.6 11.2l-2.4 1.2c-.5-1.5-1-4-1-6.4a6 6 0 0 1 6-6Z"/>
    </svg>
  );
}

type Props = {
  onLogin?: (provider: Messenger) => void;
  busy?: boolean;
};

export default function BotLinks({ onLogin, busy }: Props) {
  const [names, setNames] = useState<Names>();
  useEffect(() => {
    const controller = new AbortController();
    request<Names>('/api/auth/bots', { signal: controller.signal })
      .then(setNames).catch(() => setNames({ telegram: null, max: null }));
    return () => controller.abort();
  }, []);
  if (!onLogin && !names?.telegram && !names?.max) return null;
  return (
    <div className={onLogin ? 'messenger-login' : 'bot-links'}>
      {providers.map(provider => {
        const name = names?.[provider];
        const label = <>
          <MessengerIcon provider={provider}/>
          {onLogin ? 'Войти через' : 'Открыть'} {messengerNames[provider]}
        </>;
        if (!name || busy) return onLogin && (
          <button key={provider} disabled type="button" className="button light">
            {label}
            {names && !name && <small>{provider === 'max' ? 'Скоро' : 'Недоступно'}</small>}
          </button>
        );
        const href = hosts[provider] + name + (onLogin ? '?start=login' : '');
        return (
          <a key={provider} className="button light" href={href} target="_blank" rel="noopener noreferrer"
            onClick={event => {
              if (!event.ctrlKey && !event.metaKey && !event.shiftKey) onLogin?.(provider);
            }}>
            {label}
          </a>
        );
      })}
    </div>
  );
}
