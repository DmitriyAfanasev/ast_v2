import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import './style.css';

type Quote = { id: string; status: 'queued' | 'processing' | 'ready' | 'failed'; error: string | null };
type Platform = { id: string; name: string; link_types: string[] };
const labels = { queued: 'В очереди', processing: 'Обрабатывается', ready: 'Готово', failed: 'Ошибка' };
async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  if (!response.ok) { const data = await response.json().catch(() => ({})); throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось выполнить запрос'); }
  return response.json();
}
function App() {
  const [url, setUrl] = useState(''); const [quote, setQuote] = useState<Quote | null>(null);
  const [platforms, setPlatforms] = useState<Platform[]>([]); const [error, setError] = useState(''); const [busy, setBusy] = useState(false);
  useEffect(() => { request<Platform[]>('/api/platforms').then(setPlatforms).catch(() => setError('Не удалось получить список площадок')); }, []);
  useEffect(() => {
    if (!quote || !['queued', 'processing'].includes(quote.status)) return;
    const timer = setInterval(() => request<Quote>(`/api/quotes/${quote.id}`).then(setQuote).catch(() => setError('Не удалось обновить статус')), 3000);
    return () => clearInterval(timer);
  }, [quote?.id, quote?.status]);
  async function create(event: React.FormEvent) {
    event.preventDefault(); setBusy(true); setError('');
    try { setQuote(await request<Quote>('/api/quotes', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({url})})); }
    catch (e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  async function retry() {
    if (!quote) return; setBusy(true); setError('');
    try { setQuote(await request<Quote>(`/api/quotes/${quote.id}/retry`, {method:'POST'})); }
    catch(e) { setError((e as Error).message); } finally { setBusy(false); }
  }
  return <main><p className="brand">АСТ · ЛИЗИНГ</p><h1>Коммерческое предложение</h1><p>Вставьте прямую ссылку на объявление автомобиля. Мы подготовим предварительное предложение в PDF.</p>
    <form onSubmit={create}><label htmlFor="url">Ссылка на объявление</label><div className="form"><input id="url" type="url" required value={url} onChange={e => setUrl(e.target.value)} placeholder="https://auto.ru/..."/><button disabled={busy}>Создать КП</button></div></form>
    <section><h2>Поддерживаемые площадки</h2>{platforms.map(p => <p key={p.id}><strong>{p.name}</strong> — {p.link_types.join(', ')}</p>)}</section>
    {error && <p role="alert" className="error">{error}</p>}
    {quote && <section aria-live="polite"><h2>{labels[quote.status]}</h2><p>Заявка: {quote.id}</p>{quote.error && <p className="error">{quote.error}</p>}{quote.status === 'ready' && <a className="button" href={`/api/quotes/${quote.id}/pdf`} target="_blank" rel="noreferrer">Открыть PDF</a>}{quote.status === 'failed' && <button onClick={retry} disabled={busy}>Повторить</button>}</section>}
  </main>;
}
createRoot(document.getElementById('root')!).render(<App/>);
