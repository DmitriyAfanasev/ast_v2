// Выполняется только в окне площадки. Все селекторы задаются локально.
({ selectors: s, action, key, text, url, documentId, channel, recipient: expectedRecipient }) => {
  if (location.href !== url || (documentId && documentId !== performance.timeOrigin)) return null;
  const visible = el => el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  const all = (root, selector) => Array.from(root.querySelectorAll(selector)).filter(visible);
  const one = (root, selector) => {
    const matches = all(root, selector);
    return matches.length === 1 ? matches[0] : null;
  };
  const part = (row, selector, limit = 200) =>
    (row.querySelector(selector)?.innerText ?? '').trim().slice(0, limit);
  // В новой панели Авто.ру нет ссылки на чат. Цена, позиция и последнее сообщение меняются.
  const photo = (root, selector) => {
    const src = one(root, selector)?.src ?? '';
    return src.startsWith('https://') ? src.split(/[?#]/)[0] : '';
  };
  const autoDialog = record => {
    const app = record.row.closest('[class*="ChatApp_visible-"]');
    const panel = app && one(app, '[class*="ChatApp__right-"]');
    if (!panel) return null;
    const user = one(panel, 'a[class*="ChatHeadUserInfo-"][href]');
    const card = one(panel, 'a[class*="ChatOfferCard-"][href]');
    if (!user || !card || part(user, '[class*="ChatHeadUserInfo__name-"]') !== record.item.title ||
        !part(card, '[class*="ChatOfferCard__title-"]').startsWith(record.item.subject) ||
        photo(card, 'img[class*="ChatOfferCard__image-"]') !== record.thumb) return null;
    const recipient = user.origin === location.origin && user.pathname !== '/' &&
      card.origin === location.origin && card.pathname.startsWith('/cars/')
      ? JSON.stringify([user.pathname, card.pathname]) : '';
    return { panel, recipient };
  };
  const rows = all(document, s.row);
  const records = rows.map(row => {
    const link = row.closest('a[href]') ?? row.querySelector('a[href]');
    const path = link && link.origin === location.origin && link.pathname !== '/' &&
      /chat|messag|messeng|dialog|conversation/i.test(link.pathname) ? link.pathname + link.search + link.hash : '';
    const channelPath = location.origin === 'https://www.avito.ru' &&
      /^\/profile\/messenger\/channel\/[\w.~-]+\/?$/.test(path) ? path : '';
    const auto = location.origin === 'https://auto.ru' &&
      row.matches('[data-testid="chat-list-root"] [class*="ChatSnippet2-"]');
    const thumb = auto ? photo(row, 'img[class*="ChatSnippet2__thumbImage-"]') : '';
    const lines = row.innerText.trim().split('\n').filter(Boolean);
    const title = part(row, s.title) || (!auto && lines[0]?.slice(0, 200));
    const subject = part(row, s.subject);
    if (auto && (!thumb || !subject)) return null;
    const id = auto ? 'auto:' + thumb : channelPath || row.dataset.chatId || row.dataset.roomId ||
      row.dataset.channelId || row.dataset.conversationId || row.dataset.dialogId || row.dataset.id || path;
    if (!title || !id || id.length > 512) return null;
    const identity = JSON.stringify([id, title, subject]);
    const drom = location.origin === 'https://my.drom.ru' &&
      row.matches('.dialog-list .dialog-brief[data-dialog-id]');
    const current = drom
      ? row.matches('.dialog-brief_selected') && /^\d+$/.test(row.dataset.dialogId) &&
        location.pathname === '/personal/messaging-modal/dialog-' + row.dataset.dialogId
      : Boolean(path && path === location.pathname + location.search + location.hash);
    return {
      row, identity, current, link, drom, auto, thumb, marked: !drom && row.matches(s.active),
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
  const candidate = detail ? { identity: channel } : active.length === 1 ? active[0] : null;
  const auto = candidate?.auto ? autoDialog(candidate) : null;
  const selected = candidate?.auto && !auto ? null : candidate;
  const recipient = auto?.recipient ?? '';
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
  const root = auto?.panel ?? document;
  const input = auto ? one(root, '[data-testid="chat-input-root"]') : root;
  const editor = input && one(input, s.editor);
  const send = input && one(input, s.send);
  const delayedSend = detail && editor?.matches('form[data-marker="reply"] textarea[data-marker="reply/input"]') &&
    one(editor.form, '[data-marker="reply/startVoiceRecord"]');
  const sameForm = !selected?.drom || (editor?.form?.matches('form.dialogForm') &&
    send?.matches('.bzr-dialog__panel-submit') && send.form === editor.form);
  const autoReply = auto && recipient && editor?.matches('textarea[class*="ChatInput__textarea-"]') &&
    (!send || send.matches('[class*="ChatInput__sendButton-"]'));
  const writable = Boolean(sameForm && editor && (auto ? autoReply : send || delayedSend) &&
    !editor.readOnly && !editor.disabled &&
    (editor.tagName === 'TEXTAREA' || editor.isContentEditable));
  if ((action === 'prepare' || action === 'submit') && expectedRecipient !== recipient) return null;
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
  const messages = selected && state === 'ready' ? all(root, s.message).slice(-80).map(node => ({
    text: part(node, s.body, 4000) || node.innerText.trim().slice(0, 4000),
    direction: node.matches(s.out) ? 'out' : node.matches(s.incoming) ? 'in' : 'unknown',
    time: part(node, s.time, 40),
  })).filter(m => m.text) : [];
  return {
    document_id: performance.timeOrigin, recipient,
    state, threads: state === 'ready' ? unique.slice(0, 80).map(r => r.item) : [],
    active: selected?.identity ?? '', messages, writable,
    draft: Boolean((editor?.value ?? editor?.innerText ?? '').trim()),
  };
}
