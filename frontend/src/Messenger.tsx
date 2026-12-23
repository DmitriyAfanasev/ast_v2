/// <reference types="vite/client" />

import { useEffect, useRef, useState } from 'react';
import { ApiError, request } from './api';
import Icon from './WorkspaceIcon';
import './messenger.css';

const sites = { avito: 'Авито', drom: 'Дром', auto_ru: 'Авто.ру' };
const states = {
  closed: 'Окно закрыто', login: 'Требуется вход', check: 'Пройдите проверку', restricted: 'Доступ ограничен',
  ready: 'Чаты открыты', unknown: 'Откройте сообщения', error: 'Ошибка чтения',
};
type Site = keyof typeof sites;
type Thread = { id: string; title: string; subject: string; preview: string; time: string; unread: boolean };
type Selection = { site: Site; thread: string };
type Account = { site: Site; state: keyof typeof states; threads: Thread[] };
type Message = { text: string; direction: 'in' | 'out' | 'unknown'; time: string };
type Dialog = Selection & { messages: Message[]; revision: string };
type Snapshot = { sent: boolean; accounts: Account[]; dialog: Dialog | null; notice: string };
type Command = {
  action: 'open' | 'close' | 'sync' | 'read' | 'send' | 'listing';
  site?: Site; thread?: string; text?: string; url?: string; revision?: string;
};
const base = '/api/messenger';
const desktopPorts: Record<Site, string | undefined> = {
  avito: import.meta.env.VITE_MESSENGER_AVITO_PORT,
  auto_ru: import.meta.env.VITE_MESSENGER_AUTO_RU_PORT,
  drom: import.meta.env.VITE_MESSENGER_DROM_PORT,
};

function showDesktop(site: Site) {
  const port = Number(desktopPorts[site]);
  if (!['localhost', '127.0.0.1'].includes(location.hostname)) return;
  if (!Number.isInteger(port) || port < 1024 || port > 65535) return;
  window.open(`http://127.0.0.1:${port}/`, '_blank', 'noopener,noreferrer');
}
const empty: Snapshot = { sent: false, accounts: [], dialog: null, notice: '' };

function SiteMark({ site }: { site: Site }) {
  return <span aria-hidden className={'msg-mark msg-' + site}>{site === 'auto_ru' ? 'А.р' : sites[site][0]}</span>;
}

function Connect({ code, busy, onPair }: { code: string; busy: boolean; onPair: () => void }) {
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);
  const cli = '.\\scripts\\messenger.ps1 -Server "' + window.location.origin + '"';
  return <section className="msg-connect">
    <div>
      <h2>Подключите рабочий компьютер</h2>
      <p>Окна площадок откроются на этом компьютере. Пароли и коды из СМС вводите только на сайте площадки.</p>
      <ol>
        <li>Запустите из папки проекта в PowerShell <code>{cli}</code></li>
        <li>Получите код и вставьте его в терминал. Код действует 3 минуты.</li>
        <li>Оставьте терминал открытым. После подключения выберите площадку и откройте на ней сообщения.</li>
      </ol>
      <div className="msg-code">
        {code && <><code>{code}</code><button className="history-refresh" type="button" onClick={async () => {
          try { await navigator.clipboard.writeText(code); setCopied(true); setCopyError(false); }
          catch { setCopyError(true); }
        }}>{copied ? 'Скопировано' : 'Копировать'}</button></>}
        <button type="button" className={code ? 'text-button' : 'button orange'} disabled={busy}
          onClick={() => { setCopied(false); setCopyError(false); onPair(); }}>
          <Icon name="link"/>{code ? 'Новый код' : 'Получить код подключения'}
        </button>
      </div>
      {copyError && <p role="alert">Выделите и скопируйте код вручную.</p>}
    </div>
    <aside><h3>Аккаунты площадок</h3>
      {(Object.keys(sites) as Site[]).map(site =>
        <div key={site}><SiteMark site={site}/><b>{sites[site]}</b></div>)}
      <p>Для каждой площадки сохраняется отдельный профиль Chrome. При следующем запуске он откроется на том же компьютере.</p>
    </aside>
  </section>;
}

function Chat({ dialog, row, busy, draft, setDraft, onSend, onBack }: {
  draft: string; setDraft: (value: string) => void;
  dialog: Dialog; row: Thread; busy: boolean; onSend: (text: string) => Promise<boolean>; onBack: () => void;
}) {
  const [sending, setSending] = useState(false);
  const chat = useRef<HTMLElement>(null);
  useEffect(() => {
    if (window.matchMedia('(max-width: 760px)').matches) chat.current?.scrollIntoView({ block: 'nearest' });
  }, []);
  const history = useRef<HTMLDivElement>(null);
  const last = dialog.messages.at(-1);
  useEffect(() => {
    if (history.current) history.current.scrollTop = history.current.scrollHeight;
  }, [dialog.messages.length, last?.text]);

  return <section className="msg-chat" ref={chat}>
    <div className="msg-top">
      <button type="button" className="text-button msg-back" onClick={onBack} disabled={busy} aria-label="К списку диалогов">←</button>
      <SiteMark site={dialog.site}/>
      <div><b>{row.title}</b><small>{sites[dialog.site]}{row.subject && ' · ' + row.subject}</small></div>
    </div>
    <div className="msg-log" ref={history} role="log" aria-label="История переписки">
      {dialog.messages.length === 0 && <p>Сообщения не видны. Проверьте историю в окне площадки.</p>}
      {dialog.messages.map((message, index) => <div key={index} className={'msg-bubble msg-' + message.direction}>
        <small>{message.direction === 'out' ? 'Вы' : message.direction === 'in' ? row.title : 'Сообщение'} {message.time}</small>
        {message.text}
      </div>)}
    </div>
    <form className="msg-reply" onSubmit={async event => {
      event.preventDefault();
      if (!draft.trim() || !dialog.revision || busy || sending) return;
      setSending(true);
      try {
        if (await onSend(draft.trim())) setDraft('');
      } finally {
        setSending(false);
      }
    }}>
      {dialog.revision || draft ? <>
        <textarea aria-label="Ответ продавцу" placeholder="Напишите ответ…" maxLength={2000}
          value={draft} readOnly={sending} onChange={event => setDraft(event.target.value)}/>
        <button className="button orange" disabled={busy || !draft.trim() || !dialog.revision}>
          <Icon name="send"/>Отправить
        </button>
      </> : null}
      {!dialog.revision && <small>Проверьте черновик и поле ответа в окне площадки.</small>}
    </form>
  </section>;
}

function Inbox({ data, busy, run, onBack }: {
  data: Snapshot; busy: boolean; run: (command: Command) => Promise<boolean>; onBack: () => void;
}) {
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [query, setQuery] = useState('');
  const [filter, setFilter] = useState<Site | ''>('');
  const [listing, setListing] = useState<Site | ''>('');
  const [url, setUrl] = useState('');
  const dialog = data.dialog;
  const rows = data.accounts.flatMap(account => account.threads.map(row => ({ ...row, site: account.site })));
  const active = rows.find(row => row.site === dialog?.site && row.id === dialog.thread);
  const visible = rows.filter(row => (!filter || row.site === filter) &&
    [row.title, row.subject, row.preview].join(' ').toLowerCase().includes(query.trim().toLowerCase()));
  visible.sort((a, b) => Number(b.unread) - Number(a.unread));

  return <>
    <div className="msg-sites">
      {data.accounts.map(({ site, state, threads }) => <section key={site}>
        <SiteMark site={site}/>
        <div><b>{sites[site]}</b><small className={'msg-state ' + state}>
          {state === 'ready' && !threads.length
            ? 'Нет диалогов' : states[state]}
        </small></div>
        <button type="button" className="history-refresh" disabled={busy}
          aria-label={'Открыть ' + sites[site]} onClick={() => {
            showDesktop(site);
            void run({ action: 'open', site });
          }}>
          {state === 'closed' ? 'Войти' : 'К окну'}<Icon name="external"/>
        </button>
        {state !== 'closed' && <button className="text-button" type="button" title="Закрыть окно, сохранив профиль"
          aria-label={'Закрыть окно ' + sites[site]} disabled={busy}
          onClick={() => { setListing(''); run({ action: 'close', site }); }}><Icon name="close"/></button>}
      </section>)}
    </div>
    {data.accounts.some(a => a.state === 'unknown' || a.state === 'login' || a.state === 'check' || a.state === 'restricted') &&
      <p className="msg-help">Войдите на площадку и откройте раздел сообщений в окне Chrome. Если чаты не распознаны, продолжите переписку в этом окне.</p>}
    <div className="msg-toolbar">
      <select aria-label="Площадка" value={filter} onChange={event => setFilter(event.target.value as Site | '')}>
        <option value="">Все площадки</option>
        {Object.entries(sites).map(([id, name]) => <option value={id} key={id}>{name}</option>)}
      </select>
      <button className="history-refresh" disabled={busy || data.accounts.every(a => a.state === 'closed')}
        onClick={() => setListing(listing ? '' : data.accounts.find(a => a.state !== 'closed')?.site ?? '')}>
        <Icon name="plus"/>По объявлению
      </button>
    </div>
    {listing && <form className="msg-listing" onSubmit={event => {
      event.preventDefault();
      showDesktop(listing);
      void run({ action: 'listing', site: listing, url: url.trim() });
    }}>
      <select value={listing} aria-label="Площадка объявления" onChange={event => setListing(event.target.value as Site)}>
        {data.accounts.filter(a => a.state !== 'closed').map(a => <option key={a.site} value={a.site}>{sites[a.site]}</option>)}
      </select>
      <input type="url" aria-label="Ссылка на автомобиль" required value={url} onChange={event => setUrl(event.target.value)}
        placeholder="Прямая ссылка на автомобиль"/>
      <button className="history-refresh" disabled={busy}>Открыть в Chrome<Icon name="external"/></button>
      <small>Первое сообщение отправьте в открывшейся карточке автомобиля.</small>
    </form>}
    <div className={'msg-body' + (active ? ' has-dialog' : '')}>
      <section className="msg-sidebar">
        <label><Icon name="search"/><input type="search" aria-label="Поиск по диалогам" placeholder="Продавец или автомобиль"
          value={query} onChange={event => setQuery(event.target.value)}/></label>
        <div className="msg-list">
          {visible.map(row => <button key={row.id} type="button" aria-pressed={row.id === active?.id}
            className="msg-thread" disabled={busy} onClick={() => run({ action: 'read', site: row.site, thread: row.id })}>
            <SiteMark site={row.site}/>
            <span>
              <strong>{row.unread && <i aria-label="Непрочитано"/>}{row.title}</strong>
              {row.subject && <span>{row.subject}</span>}
              <small>{row.preview || sites[row.site]}</small>
            </span>
            <time>{row.time}</time>
          </button>)}
          {!visible.length && <p>{rows.length ? 'Диалоги не найдены' : 'Пока нет доступных диалогов'}</p>}
        </div>
      </section>
      {active && dialog
        ? <Chat key={dialog.thread} dialog={dialog} row={active} busy={busy} onBack={onBack}
            draft={drafts[dialog.thread] || ''}
            setDraft={value => setDrafts(current => ({ ...current, [dialog.thread]: value }))}
            onSend={text => run({ action: 'send', site: dialog.site, thread: dialog.thread, revision: dialog.revision, text })}/>
        : <div className="msg-placeholder">
            <Icon name="chat"/><h2>{rows.length ? 'Выберите диалог' : 'Откройте чаты площадки'}</h2>
            <p>{rows.length ? 'Здесь появятся сообщения выбранного продавца.' : 'Войдите в аккаунт и откройте сообщения в Chrome. Список обновится автоматически.'}</p>
          </div>}
    </div>
  </>;
}

export default function Messenger() {
  const [connected, setConnected] = useState<boolean | null>(null);
  const [code, setCode] = useState('');
  const [data, setData] = useState<Snapshot>(empty);
  const [notice, setNotice] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const selected = useRef<Selection | null>(null);

  function reset() {
    setConnected(false);
    setData(empty);
    selected.current = null;
  }

  async function perform(action: Command | 'poll' | 'pair' | 'disconnect'): Promise<boolean> {
    if (pending.current) return false;
    pending.current = true;
    setBusy(true);
    try {
      if (action === 'pair') {
        const response = await request<{ code: string }>(base + '/pair', { method: 'POST' });
        setCode(response.code);
        setNotice('');
        return true;
      }
      if (action === 'disconnect') {
        await request(base, { method: 'DELETE' });
        reset();
        setNotice('');
        return true;
      }
      if (action === 'poll') {
        const status = await request<{ connected: boolean }>(base);
        if (!status.connected) { reset(); return false; }
        setConnected(true);
        setCode('');
        action = { action: 'sync', ...selected.current };
      }
      const result = await request<Snapshot>(base + '/command', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(action),
      });
      if (result.accounts.length) {
        setData(result);
        selected.current = result.dialog && { site: result.dialog.site, thread: result.dialog.thread };
      }
      if (result.notice || action.action !== 'sync') setNotice(result.notice);
      return result.sent;
    } catch (error) {
      if (error instanceof ApiError && [401, 403].includes(error.status)) {
        reset();
        setCode('');
        window.location.assign('/auth');
        return false;
      }
      setNotice(typeof action === 'object' && action.action === 'send'
        ? 'Нет подтверждения отправки. Проверьте историю на площадке перед повтором.'
        : error instanceof Error ? error.message : 'Не удалось связаться с браузером');
      setConnected(current => current ?? false);
      return false;
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  useEffect(() => {
    void perform('poll');
    const tick = window.setInterval(() => {
      if (!document.hidden) void perform('poll');
    }, connected ? 10000 : 2500);
    return () => window.clearInterval(tick);
  }, [connected]);
  useEffect(() => {
    if (!code) return;
    const timeout = window.setTimeout(() => setCode(''), 180000);
    return () => window.clearTimeout(timeout);
  }, [code]);

  return <main className="workspace messenger"><div className="container workspace-inner">
    <div className="workspace-heading">
      <div><h1>Переписка</h1>
        <p>{connected ? 'Показаны диалоги, загруженные в открытых окнах площадок.' : 'Сообщения продавцов с Авито, Дрома и Авто.ру'}</p>
      </div>
      {connected && <div className="msg-tools">
        <button type="button" className="history-refresh" disabled={busy}
          onClick={() => { setNotice(''); void perform('poll'); }}><Icon name="refresh"/>Обновить</button>
        <button type="button" className="text-button" disabled={busy} onClick={() => {
          if (window.confirm('Отключить компьютер и закрыть окна площадок? Профили Chrome сохранятся.')) void perform('disconnect');
        }}>Отключить</button>
      </div>}
    </div>
    {notice && <div className="msg-notice" role="status"><Icon name="info"/>{notice}
      <button type="button" className="text-button" aria-label="Скрыть уведомление" onClick={() => setNotice('')}><Icon name="close"/></button>
    </div>}
    {connected === null ? <p>Проверяем подключение…</p>
      : !connected ? <Connect code={code} busy={busy} onPair={() => void perform('pair')}/>
      : <Inbox data={data} busy={busy} run={perform} onBack={() => {
          selected.current = null;
          setData(current => ({ ...current, dialog: null }));
        }}/>}
  </div></main>;
}
