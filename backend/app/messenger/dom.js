// Выполняется только в окне площадки. Все селекторы задаются локально.
({ selectors: s, action, key, text, url, documentId, channel }) => {
  if (location.href !== url || (documentId && documentId !== performance.timeOrigin)) return null;
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const all = (root, selector) => Array.from(root.querySelectorAll(selector)).filter(visible);
  const one = (root, selector) => {
    const matches = all(root, selector);
    return matches.length === 1 ? matches[0] : null;
  };
  const part = (row, selector, limit = 200) =>
    (row.querySelector(selector)?.innerText ?? '').trim().slice(0, limit);
  const rows = all(document, s.row);
  const records = rows.map(row => {
    const link = row.closest('a[href]') ?? row.querySelector('a[href]');
    const path = link && link.origin === location.origin && link.pathname !== '/' &&
      /chat|messag|messeng|dialog|conversation/i.test(link.pathname) ? link.pathname + link.search + link.hash : '';
    const channelPath = location.origin === 'https://www.avito.ru' &&
      /^\/profile\/messenger\/channel\/[\w.~-]+\/?$/.test(path) ? path : '';
    const id = channelPath || row.dataset.chatId || row.dataset.roomId || row.dataset.channelId ||
      row.dataset.conversationId || row.dataset.dialogId || row.dataset.id || path;
    const lines = row.innerText.trim().split('\n').filter(Boolean);
    const title = part(row, s.title) || lines[0]?.slice(0, 200);
    const subject = part(row, s.subject);
    if (!title || !id || id.length > 512) return null;
    const identity = JSON.stringify([id, title, subject]);
    const drom = location.origin === 'https://my.drom.ru' &&
      row.matches('.dialog-list .dialog-brief[data-dialog-id]');
    const current = drom
      ? row.matches('.dialog-brief_selected') && /^\d+$/.test(row.dataset.dialogId) &&
        location.pathname === '/personal/messaging-modal/dialog-' + row.dataset.dialogId
      : Boolean(path && path === location.pathname + location.search + location.hash);
    return {
      row, identity, current, link, drom, marked: !drom && row.matches(s.active),
      item: {
        id: identity, title, subject,
        preview: part(row, s.preview, 380) || lines.slice(1).join(' ').slice(0, 380),
        time: part(row, s.time, 40),
        unread: row.matches(s.unread) || Boolean(row.querySelector(s.unread)),
      },
    };
  }).filter(Boolean);
  const counts = new Map();
  for (const { identity } of records) counts.set(identity, (counts.get(identity) || 0) + 1);
  const unique = records.filter(r => counts.get(r.identity) === 1);
  const active = unique.filter(r => r.marked || r.current);
  const detail = channel && !rows.length && location.origin === 'https://www.avito.ru' &&
    /^\/profile\/messenger\/channel\/[\w.~-]+\/?$/.test(location.pathname) &&
    one(document, '[data-marker="messagesHistory"]');
  const selected = detail ? { identity: channel } : active.length === 1 ? active[0] : null;
  const restricted = /доступ ограничен|доступ заблокирован/i.test(document.title);
  const blocked = all(document, s.challenge).length > 0 || /captcha|проверка доступа|вы не робот/i.test(document.title);
  const state = restricted ? 'restricted' : blocked ? 'check' : all(document, s.login).length ? 'login' :
    detail || unique.length || (!rows.length && all(document, s.empty).length) ? 'ready' : 'unknown';
  if (action === 'read') {
    const target = unique.find(r => r.identity === key);
    if (state !== 'ready' || !target) return false;
    if (location.origin === 'https://www.avito.ru' && target.link?.origin === location.origin &&
        /^\/profile\/messenger\/channel\/[\w.~-]+\/?$/.test(target.link.pathname) &&
        !target.link.search && !target.link.hash) return target.link.href;
    if (target !== selected) target.row.click();
    return true;
  }
  const editor = one(document, s.editor);
  const send = one(document, s.send);
  const delayedSend = detail && editor?.matches('form[data-marker="reply"] textarea[data-marker="reply/input"]') &&
    one(editor.form, '[data-marker="reply/startVoiceRecord"]');
  const sameForm = !selected?.drom || (editor?.form?.matches('form.dialogForm') &&
    send?.matches('.bzr-dialog__panel-submit') && send.form === editor.form);
  const writable = Boolean(sameForm && editor && (send || delayedSend) && !editor.readOnly && !editor.disabled &&
    (editor.tagName === 'TEXTAREA' || editor.isContentEditable));
  if (action === 'prepare') {
    if (state !== 'ready' || !writable || selected?.identity !== key ||
        (editor.value ?? editor.innerText).trim()) return null;
    return editor;
  }
  if (action === 'submit') {
    if (state !== 'ready' || !writable || selected?.identity !== key ||
        !send || send.disabled || send.getAttribute('aria-disabled') === 'true' ||
        (detail && !editor.form?.contains(send))) return false;
    const value = editor.value ?? editor.innerText;
    if (value.trim() !== text) return false;
    send.click();
    return true;
  }
  const messages = selected && state === 'ready' ? all(document, s.message).slice(-80).map(node => ({
    text: part(node, s.body, 4000) || node.innerText.trim().slice(0, 4000),
    direction: node.matches(s.out) ? 'out' : node.matches(s.incoming) ? 'in' : 'unknown',
    time: part(node, s.time, 40),
  })).filter(m => m.text) : [];
  return {
    document_id: performance.timeOrigin,
    state, threads: state === 'ready' ? unique.slice(0, 80).map(r => r.item) : [],
    active: selected?.identity ?? '', messages, writable,
    draft: Boolean((editor?.value ?? editor?.innerText ?? '').trim()),
  };
}
