"""Автономные проверки Playwright на трёх разметках и собранном интерфейсе AST."""

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from app.messenger.browser import DesktopInbox
from app.messenger.protocol import Command, Site
from app.messenger.sites import BrowserSettings
from playwright.async_api import BrowserContext, Route, async_playwright, expect

DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
EXECUTABLE = os.getenv("TEST_PROFILE_CHROMIUM")
pytestmark = pytest.mark.skipif(not EXECUTABLE, reason="Укажите TEST_PROFILE_CHROMIUM")

CHAT = """
<!doctype html><meta charset="utf-8">
<button ROW onclick="this.setAttribute('aria-selected', 'true')">
  <span data-marker="channels/user-title" data-testid="chat-title">Салон</span>
  <span data-marker="channels/item-title" data-role="subject">Kia Rio</span>
</button>
<main><article data-marker="message" data-message-id="1" data-direction="in">В наличии</article></main>
<textarea placeholder="Напишите сообщение"></textarea>
<button aria-label="Отправить" onclick="reply()">Отправить</button>
<script>
function reply() {
  const box = document.querySelector('textarea');
  const message = document.createElement('article');
  message.dataset.messageId = '2';
  message.dataset.marker = 'message';
  message.dataset.direction = 'out';
  message.innerText = box.value;
  document.querySelector('main').append(message);
  box.value = '';
}
</script>
"""


async def marketplace(route: Route) -> None:
    """Перехватывает все запросы профиля до навигации и имитирует сохранённую авторизацию."""
    host = urlsplit(route.request.url).hostname
    row = {
        "www.avito.ru": 'data-marker="channels/channel" data-channel-id="42"',
        "auto.ru": 'class="ChatListItem" data-room-id="42"',
        "auto.drom.ru": 'data-ftid="chat-item" data-dialog-id="42"',
    }.get(host or "")
    if not row:
        await route.abort()
        return
    await route.fulfill(
        content_type="text/html; charset=utf-8",
        body=CHAT.replace("ROW", row)
        if "session=ok" in (await route.request.all_headers()).get("cookie", "")
        else '<input type="password"><button onclick="document.cookie=\'session=ok; Max-Age=600\';'
        'location.reload()">Login</button>',
    )


async def test_profiles_and_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверяет вход и повторное открытие, смену адресата, черновик и однократный ответ."""
    async with async_playwright() as pw:
        launch = pw.chromium.launch_persistent_context
        contexts: dict[str, BrowserContext] = {}

        async def offline(profile: Path, **options: Any) -> BrowserContext:
            """Подменяет только сеть и режим экрана с сохранением реальных профилей Chrome."""
            options.update(headless=True, service_workers="block")
            context = await launch(profile, **options)
            await context.route("**/*", marketplace)
            contexts[profile.name] = context
            return context

        monkeypatch.setattr(pw.chromium, "launch_persistent_context", offline)
        config = BrowserSettings.model_construct(executable=EXECUTABLE or "")
        inbox = DesktopInbox(config, pw.chromium, tmp_path)
        try:
            for site in Site:
                await inbox.execute(Command(action="open", site=site))
                page = contexts[site.value].pages[0]
                await page.get_by_text("Login").wait_for(timeout=4000)
                view = await inbox.execute(Command(action="sync"))
                assert next(a.state for a in view.accounts if a.site == site) == "login"
                await page.get_by_text("Login").click()
                await page.get_by_text("Салон").wait_for(timeout=4000)
            await inbox.execute(Command(action="close", site=Site.AVITO))
            await inbox.execute(Command(action="open", site=Site.AVITO))
            await contexts["avito"].pages[0].get_by_text("Салон").wait_for(timeout=4000)
            snapshot = await inbox.execute(Command(action="sync"))
            assert len({a.threads[0].id for a in snapshot.accounts}) == 3
            for account in snapshot.accounts:
                thread = account.threads[0].id
                read = Command(action="read", site=account.site, thread=thread)
                dialog = (await inbox.execute(read)).dialog
                assert dialog and dialog.messages[0].text == "В наличии"
                command = Command(
                    action="send",
                    site=account.site,
                    thread=thread,
                    text="Цена с НДС?",
                    revision=dialog.revision,
                )
                page = contexts[account.site.value].pages[0]
                await page.locator("textarea").fill("Личный черновик")
                assert not (await inbox.execute(command)).sent
                assert await page.locator("textarea").input_value() == "Личный черновик"
                await page.locator("textarea").fill("")
                dialog = (await inbox.execute(read)).dialog
                assert dialog
                command.revision = dialog.revision
                await page.locator("[aria-selected]").evaluate("el => el.dataset.id = 'other'")
                await page.locator("[aria-selected]").evaluate("el => el.innerHTML = 'Другой'")
                assert not (await inbox.execute(command)).sent
                assert await page.locator("article").count() == 1
                await page.reload()
                dialog = (await inbox.execute(read)).dialog
                assert dialog
                command.revision = dialog.revision
                await page.reload()
                await page.get_by_text("Салон").click()
                assert not (await inbox.execute(command)).sent
                assert await page.locator("article").count() == 1
                dialog = (await inbox.execute(read)).dialog
                assert dialog
                command.revision = dialog.revision
                assert (await inbox.execute(command)).sent
                assert not (await inbox.execute(command)).sent
                assert await page.locator("article").all_inner_texts() == [
                    "В наличии",
                    "Цена с НДС?",
                ]
                await page.evaluate("document.body.innerHTML = '<input name=captcha>'")
                blocked = await inbox.execute(read)
                assert blocked.dialog is None
                assert next(a.state for a in blocked.accounts if a.site == account.site) == "check"
        finally:
            await inbox.close()


AUTO_CHAT = """
<!doctype html><meta charset="utf-8">
<button onclick="showPanel()">Сообщения</button>
<div hidden class="Modal_visible" style="position:fixed;inset:0">
  <button class="AdminsMarketingPopup__mainButton-abc">Опрос</button>
</div>
<main hidden class="ChatApp__inner-root ChatApp_visible-ab12">
  <section data-testid="chat-list-root">
    <div class="ChatListTabs-tab">Поддержка</div><div class="AiChatPreview-ai">Помощник</div>
    <div class="ChatSnippet2-abc01" onclick="openChat(this)">
      <img class="ChatSnippet2__thumbImage-01" src="https://images.test/car.jpg?size=56">
      <div class="ChatSnippet2__userName-42">Салон</div>
      <div class="ChatSnippet2__date-date">12:30</div>
      <span class="ChatSnippet2__mmm-a_b">Kia Rio</span>
      <span class="ChatSnippet2__price-04">Цена по запросу</span>
      <div class="ChatSnippet2__message-05">В наличии</div>
    </div>
  </section>
  <section class="ChatApp__right-r" hidden>
    <a class="ChatHeadUserInfo-a" href="/seller/42/">
      <div class="ChatHeadUserInfo__name-b">Салон</div>
    </a>
    <a class="ChatOfferCard-c" href="/cars/used/sale/kia/rio/42/">
      <img class="ChatOfferCard__image-d" src="https://images.test/car.jpg?size=96">
      <div class="ChatOfferCard__title-e">Kia Rio, 2021</div>
    </a>
    <div class="ChatMessages-history">
      <div class="ChatMessage-1 ChatMessage_received-2">
        <div class="ChatMessage__text-x">В наличии</div>
        <span class="ChatMessage__time-y">12:30</span>
      </div>
    </div>
    <div data-testid="chat-input-root">
      <textarea class="ChatInput__textarea-input" oninput="toggle()"></textarea>
      <span hidden class="ChatInput__sendButton-123" onclick="reply()">Отправить</span>
    </div>
  </section>
</main>
<script>
function showPanel() {
  const popup = document.querySelector('.Modal_visible');
  if (popup) setTimeout(() => popup.hidden = false, 120);
  else document.querySelector('main').hidden = false;
}
document.addEventListener('keydown', e => {
  if (e.key === 'Escape') document.querySelector('.Modal_visible').remove();
});
function openChat(row) {
  row.classList.add('ChatSnippet2_selected-yes');
  document.querySelector('.ChatApp__right-r').hidden = false;
}
const editor = document.querySelector('textarea');
function toggle() { document.querySelector('.ChatInput__sendButton-123').hidden = !editor.value; }
function reply() {
  const node = document.createElement('div');
  node.className = 'ChatMessage-3 ChatMessage_sent-4';
  node.innerHTML = '<div class="ChatMessage__text-t"></div>';
  node.firstChild.innerText = editor.value;
  document.querySelector('.ChatMessages-history').append(node);
  document.querySelector('.ChatSnippet2__message-05').innerText = editor.value;
  editor.value = '';
  toggle();
}
</script>
"""


async def test_auto_ru_conversation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Читает новую панель Авто.ру и отменяет ответ при подмене ссылки или дублировании чата."""

    async def route_page(route: Route) -> None:
        """Подменяет главную страницу и блокирует обращения за картинками."""
        if route.request.url == "https://auto.ru/":
            await route.fulfill(content_type="text/html; charset=utf-8", body=AUTO_CHAT)
        else:
            await route.abort()

    async with async_playwright() as pw:
        launch = pw.chromium.launch_persistent_context

        async def offline(profile: Path, **options: Any) -> BrowserContext:
            """Открывает имитацию Авто.ру в изолированном профиле."""
            options.update(headless=True, service_workers="block")
            context = await launch(profile, **options)
            await context.route("**/*", route_page)
            return context

        monkeypatch.setattr(pw.chromium, "launch_persistent_context", offline)
        config = BrowserSettings.model_construct(executable=EXECUTABLE or "")
        inbox = DesktopInbox(config, pw.chromium, tmp_path)
        site = Site.AUTO_RU
        try:
            snapshot = await inbox.execute(Command(action="open", site=site))
            context = inbox.windows[site].context
            assert context
            page = context.pages[0]
            (row,) = next(a.threads for a in snapshot.accounts if a.site == site)
            assert (row.title, row.subject, row.preview, row.time) == (
                "Салон",
                "Kia Rio",
                "В наличии",
                "12:30",
            )
            read = Command(action="read", site=site, thread=row.id)
            dialog = (await inbox.execute(read)).dialog
            assert dialog and dialog.revision
            assert [(m.direction, m.text, m.time) for m in dialog.messages] == [
                ("in", "В наличии", "12:30"),
            ]
            command = Command(
                action="send",
                site=site,
                thread=row.id,
                text="Цена с НДС?",
                revision=dialog.revision,
            )
            delivered = await inbox.execute(command)
            assert delivered.sent and delivered.dialog
            assert delivered.dialog.messages[-1].direction == "out"
            assert delivered.dialog.thread == row.id
            command.revision = delivered.dialog.revision
            await page.locator(".ChatHeadUserInfo-a").evaluate("a => a.href = '/seller/43/'")
            assert not (await inbox.execute(command)).sent
            await expect(page.locator("textarea")).to_have_value("")
            await page.locator(".ChatOfferCard__image-d").evaluate("img => img.src = '/other.jpg'")
            sync = Command(action="sync", site=site, thread=row.id)
            assert (await inbox.execute(sync)).dialog is None
            await page.locator(".ChatSnippet2-abc01").evaluate("e => e.after(e.cloneNode(true))")
            duplicate = await inbox.execute(sync)
            assert not next(a.threads for a in duplicate.accounts if a.site == site)
        finally:
            await inbox.close()


async def test_drom_conversation(tmp_path: Path) -> None:
    """Считает только строки списка и запрещает ответ при расхождении адреса и выбора."""
    markup = """
    <ul class="dialog-list">
      <li><a class="dialog-list__link">
        <div class="dialog-brief dialog-brief_selected" data-dialog-id="42">
          <span class="bzr-dialog__message-dt">15:23</span>
          <div class="dialog-brief__latest_msg">Цена с НДС?</div>
          <div class="dialog-brief__interlocutor">Салон</div>
        </div>
      </a></li>
    </ul>
    <div data-dialog-id="42">
      <div data-message-id="100" class="bzr-dialog__msg-container">
        <div class="bzr-dialog__message bzr-dialog__message_out">
          <div class="bzr-dialog__message-body">
            <div class="bzr-dialog__message-meta"><span class="bzr-dialog__message-dt">15:23</span></div>
            <div class="bzr-dialog__body-copy">Цена с НДС?</div>
          </div>
        </div>
      </div>
      <div data-message-id="101" class="bzr-dialog__msg-container">
        <div class="bzr-dialog__message bzr-dialog__message_in">
          <div class="bzr-dialog__message-body">
            <div class="bzr-dialog__message-meta"><span class="bzr-dialog__message-dt">15:24</span></div>
            <div class="bzr-dialog__body-copy">Уточним</div>
          </div>
        </div>
      </div>
    </div>
    <form class="dialogForm">
      <textarea class="bzr-dialog__panel-textarea"></textarea>
      <button class="bzr-dialog__panel-submit" type="submit"></button>
    </form>
    """
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=EXECUTABLE, headless=True)
        try:
            context = await browser.new_context(service_workers="block")
            page = await context.new_page()
            await page.route(
                "**/*",
                lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=markup),
            )
            await page.goto("https://my.drom.ru/personal/messaging-modal/dialog-42")
            inbox = DesktopInbox(BrowserSettings.model_construct(), pw.chromium, tmp_path)
            inbox.windows[Site.DROM].context = context
            snapshot = await inbox.execute(Command(action="sync"))
            account = next(a for a in snapshot.accounts if a.site == Site.DROM)
            (row,) = account.threads
            assert (row.title, row.preview, row.time) == ("Салон", "Цена с НДС?", "15:23")
            read = Command(action="read", site=Site.DROM, thread=row.id)
            dialog = (await inbox.execute(read)).dialog
            assert dialog and dialog.revision
            assert [(m.direction, m.text) for m in dialog.messages] == [
                ("out", "Цена с НДС?"),
                ("in", "Уточним"),
            ]
            await page.evaluate("history.replaceState({}, '', 'dialog-43')")
            stale = Command(
                action="send",
                site=Site.DROM,
                thread=row.id,
                text="Вопрос",
                revision=dialog.revision,
            )
            result = await inbox.execute(stale)
            assert not result.sent and result.dialog is None
            await expect(page.locator("textarea")).to_have_value("")
        finally:
            await browser.close()


async def test_avito_channel_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Сохраняет список при переходе в отдельный чат и блокирует подмену адресата."""
    listing = """
    <a href="/profile/messenger/channel/example-42">
      <div data-marker="channels/channel">
        <span data-marker="channels/user-title">Продавец</span>
      </div>
    </a>
    """
    channel = """
    <div data-marker="messagesHistory">
      <div data-marker="message"><span data-marker="messageText">В наличии</span></div>
    </div>
    <form data-marker="reply" onsubmit="return false">
      <textarea data-marker="reply/input" oninput="toggle()"></textarea>
      <span data-marker="reply/startVoiceRecord" role="button">Голос</span>
      <span data-marker="reply/send" hidden role="button" onclick="reply()">Отправить</span>
    </form>
    <script>
      const editor = document.querySelector('textarea');
      function toggle() {
        document.querySelector('[data-marker="reply/startVoiceRecord"]').hidden = !!editor.value;
        document.querySelector('[data-marker="reply/send"]').hidden = !editor.value;
      }
      function reply() {
        const node = document.createElement('div');
        node.dataset.marker = 'message';
        node.innerText = editor.value;
        document.querySelector('[data-marker="messagesHistory"]').append(node);
        editor.value = '';
        toggle();
      }
    </script>
    """

    async def route_page(route: Route) -> None:
        """Подставляет список и отдельную страницу без сетевых обращений."""
        path = urlsplit(route.request.url).path
        await route.fulfill(
            content_type="text/html; charset=utf-8",
            body=channel if "/channel/" in path else listing,
        )

    async with async_playwright() as pw:
        launch = pw.chromium.launch_persistent_context

        async def offline(profile: Path, **options: Any) -> BrowserContext:
            """Открывает временный профиль только на синтетических страницах."""
            options.update(headless=True, service_workers="block")
            context = await launch(profile, **options)
            await context.route("**/*", route_page)
            return context

        monkeypatch.setattr(pw.chromium, "launch_persistent_context", offline)
        config = BrowserSettings.model_construct(executable=EXECUTABLE or "")
        inbox = DesktopInbox(config, pw.chromium, tmp_path)
        site = Site.AVITO
        try:
            await inbox.execute(Command(action="open", site=site))
            context = inbox.windows[site].context
            assert context
            await context.pages[0].get_by_text("Продавец").wait_for(timeout=4000)
            view = await inbox.execute(Command(action="sync"))
            thread = next(a for a in view.accounts if a.site == site).threads[0].id
            select = Command(action="read", site=site, thread=thread)
            current = await inbox.execute(select)
            assert current.dialog and current.dialog.revision
            assert current.dialog.messages[0].text == "В наличии"
            assert next(a for a in current.accounts if a.site == site).threads[0].id == thread
            command = Command(
                action="send",
                site=site,
                thread=thread,
                revision=current.dialog.revision,
                text="Цена с НДС?",
            )
            delivered = await inbox.execute(command)
            assert delivered.sent and delivered.dialog and delivered.dialog.revision
            stale = command.model_copy(update={"revision": delivered.dialog.revision})
            await context.pages[-1].goto("https://www.avito.ru/profile/messenger/channel/other")
            result = await inbox.execute(stale)
            assert not result.sent and not result.dialog
            await expect(context.pages[-1].locator("textarea")).to_have_value("")
        finally:
            await inbox.close()


@pytest.mark.parametrize("width", [375, 1440])
async def test_workspace(width: int) -> None:
    """Проверяет доступ к чату на телефоне и десктопе и отправку именно в выбранный диалог."""
    if not (DIST / "index.html").is_file():
        pytest.skip("Соберите frontend через npm run build")
    sent: list[str] = []
    connected = False

    async def respond(route: Route) -> None:
        """Подставляет сеанс AST и диалог без внешней сети."""
        nonlocal connected
        url = urlsplit(route.request.url)
        if url.hostname != "ast.test":
            await route.abort()
        elif url.path == "/api/auth/me":
            await route.fulfill(
                json={"id": "test", "roles": ["admin"], "permissions": ["mail.history.read"]},
            )
        elif url.path == "/api/messenger":
            await route.fulfill(json={"connected": connected})
        elif url.path == "/api/messenger/pair":
            await route.fulfill(json={"code": "demo" * 8})
        elif url.path == "/api/messenger/command":
            body = Command.model_validate(route.request.post_data_json)
            if body.action == "send":
                assert body.site == "avito" and body.thread == "chat-1"
                sent.append(body.text)
            dialog = None
            if body.thread:
                dialog = {
                    "thread": "chat-1",
                    "site": "avito",
                    "revision": "new",
                    "messages": [
                        {"direction": "in", "text": "Да, в наличии", "time": "10:12"},
                        *[{"direction": "out", "text": text, "time": "10:14"} for text in sent],
                    ],
                }
            await route.fulfill(
                json={
                    "accounts": [
                        {
                            "site": "avito",
                            "state": "ready",
                            "threads": [
                                {
                                    "id": "chat-1",
                                    "title": "Автосалон",
                                    "subject": "Kia Rio",
                                    "preview": "Да, в наличии",
                                    "time": "10:12",
                                    "unread": True,
                                }
                            ],
                        },
                        {"site": "drom", "state": "login", "threads": []},
                        {"site": "auto_ru", "state": "closed", "threads": []},
                    ],
                    "dialog": dialog,
                    "notice": "",
                    "sent": body.action == "send",
                },
            )
        elif url.path.startswith("/assets/"):
            await route.fulfill(path=DIST / url.path.lstrip("/"))
        else:
            await route.fulfill(path=DIST / "index.html")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=EXECUTABLE)
        try:
            page = await browser.new_page(viewport={"width": width, "height": 900})
            await page.route("**/*", respond)
            await page.goto("https://ast.test/messenger")
            await page.get_by_text("Получить код подключения").click()
            await expect(page.get_by_text("demo" * 8)).to_be_visible()
            assert await page.locator(".work-header nav").evaluate(
                "nav => nav.scrollHeight <= nav.clientHeight && nav.scrollWidth <= nav.clientWidth",
            )
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            connected = True
            await page.get_by_role("button", name="Автосалон", exact=False).click(timeout=6500)
            await expect(page.get_by_role("log")).to_contain_text("Да, в наличии")
            await page.get_by_label("Ответ продавцу").fill("Цена с НДС?")
            assert not sent
            await page.get_by_role("button", name="Отправить", exact=True).click()
            await expect(page.get_by_role("log")).to_contain_text("Цена с НДС?")
            await expect(page.get_by_label("Ответ продавцу")).to_have_value("")
            assert sent == ["Цена с НДС?"]
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        finally:
            await browser.close()
