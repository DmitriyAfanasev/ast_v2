"""Выбор актуальной части почтовой заявки без изменения исходного письма."""

import re
from dataclasses import dataclass, replace

EMAIL_ADDRESS = re.compile(
    r"(?<![\w.%+'@-])[\w%+'-]+(?:\.[\w%+'-]+)*@"
    r"(?:[^\W_](?:(?:[^\W_]|-){0,61}[^\W_])?\.)+"
    r"(?:[^\W\d_]{2,63}|xn--[a-zA-Z0-9-]{2,59})(?![\w@-]|\.\w)"
)
_FORWARD_SUBJECT = re.compile(r"^(?:fwd?|пересылка)\s*:", re.I)
_REPLY_SUBJECT = re.compile(r"^(?:re|ответ)\s*:", re.I)
_GMAIL_ATTRIBUTION = re.compile(
    r"^(?P<date>(?:пн|вт|ср|чт|пт|сб|вс),\s+\d{1,2}\s+[а-яё]{3,8}\.?\s+"
    r"\d{4}\s+г\.\s+в\s+\d{1,2}:\d{2}),\s*[^<>\r\n]{0,100}"
    r"<\s*(?P<address>[\w.%+'-]{1,64}@[\w.-]{1,253})\s*>\s*:\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_FORWARD = re.compile(
    r"[-–— ]*(?:forwarded message|begin forwarded message|пересылаемое сообщение|"
    r"пересланное сообщение|начало переадресованного сообщения)[:\-–— ]*",
    re.I,
)
_REPLY = re.compile(
    r"[-–— ]*(?:original message|исходное сообщение)[:\-–— ]*"
    r"|(?:on .+ wrote|.+ (?:пишет|написал[аи]?))\s*:"
    r"|\d{1,2}\.\d{1,2}\.\d{4},? [^@]+@.+:",
    re.I,
)
_FROM = re.compile(r"\*?(?:from|от|от кого)\s*:", re.I)
_HEADER = re.compile(r"(?<!\w)\*?(sent|date|to|cc|subject|дата|отправлено|кому|копия|тема)\s*:", re.I)
_INLINE_FORWARD = re.compile(r"[-–—]{2,}\s*пересылаемое сообщение\s*[-–—]{2,}", re.I)
_COVER = re.compile(
    r"(?:отправлено (?:из|с) .+|sent from my .+|добрый (?:день|вечер)|доброе утро|"
    r"здравствуйте|коллеги|(?:прошу )?в работу|прошу помочь с поиском|см\.? ниже|[-_]+)[!., ]*",
    re.I,
)
_PHONE = re.compile(r"(?<!\d)(?:\+7|8)(?:[\s().–-]*\d){10}(?!\d)")
_CONTACT_LABEL = re.compile(
    r"(?:^|[\s|•,;])(?:моб(?:ильный)?|тел(?:ефон)?|mobile|phone|cell|т)(?:\.|\s|:|$)",
    re.I,
)
_OTHER_CONTACT = re.compile(r"клиент|покупател|получател|дилер|продавец|факс|горячая линия", re.I)


def _is_header(lines: list[str], index: int) -> bool:
    """Отличает блок заголовков Outlook от строки с нижней границей цены или года.

    :param lines: Строки текста в порядке вывода.
    :param index: Индекс элемента с нуля.
    :returns: True, если распознан заголовок.
    """
    line = lines[index]
    return bool(_FROM.match(line)) and (
        "@" in line or any(_HEADER.match(item) for item in lines[index + 1 : index + 6])
    )


def _quoted_body(raw: list[str], lines: list[str]) -> bool:
    """Распознаёт самостоятельный текст с маркерами цитаты и переносом длинной строки.

    :param raw: Данные до разбора.
    :param lines: Строки текста в порядке вывода.
    :returns: True, если обнаружена цитата письма.
    """
    first = next((index for index, line in enumerate(lines) if line), None)
    if first is None or not raw[first].startswith(">"):
        return False
    for index in range(first, len(raw)):
        if _GMAIL_ATTRIBUTION.fullmatch(lines[index]):
            return False
        if not raw[index] or raw[index].startswith(">"):
            continue
        # При копировании нескольких пунктов в одну строку её хвост переносится без «>».
        previous = raw[index - 1]
        if not previous.startswith(">") or " > " not in previous:
            return False
    return True


def _forward_body(lines: list[str], index: int) -> int:
    """Пропускает служебные поля в начале вложенной пересылки.

    :param lines: Строки текста в порядке вывода.
    :param index: Индекс элемента с нуля.
    :returns: Позиция начала пересланного текста.
    """
    while index < len(lines):
        line = lines[index]
        if line and not (_FROM.match(line) or _HEADER.match(line) or _REPLY.fullmatch(line)):
            break
        index += 1
    return index


def _forward_sender(lines: list[str]) -> str | None:
    """Читает только поле «От» до следующего заголовка, включая переносы в HTML-письмах.

    :param lines: Строки текста в порядке вывода.
    :returns: Адрес исходного отправителя, если есть, иначе None.
    """
    for index, line in enumerate(lines):
        if not (match := _FROM.match(line)):
            if line and not _HEADER.match(line):
                return None
            continue
        parts: list[str] = []
        for part in (line[match.end():], *lines[index + 1 :]):
            if header := _HEADER.search(part):
                parts.append(part[:header.start()])
                addresses = {value.casefold() for value in EMAIL_ADDRESS.findall(" ".join(parts))}
                return addresses.pop() if len(addresses) == 1 else None
            if _FROM.match(part) or _FORWARD.fullmatch(part):
                break
            if not part:
                continue
            parts.append(part)
        break
    return None


@dataclass(frozen=True)
class CustomerReply:
    """Содержит новую часть ответа и отделённую от неё подпись Gmail.

    :ivar text: Обрабатываемый текст.
    :ivar original_address: Исходный адрес.
    :ivar original_date: Дата исходного письма.
    """

    text: str
    original_address: str = ""
    original_date: str = ""


@dataclass(frozen=True)
class EmailSearchRequest:
    """Содержит тему и тело письма для извлечения параметров и поиска.

    :ivar subject: Тема письма.
    :ivar body: Содержимое сообщения.
    :ivar is_reply: Является ли письмо ответом.
    """

    subject: str
    body: str
    is_reply: bool = False

    def is_forwarded(self) -> bool:
        """Распознаёт пересылку даже с повреждённым или неоднозначным полем «От».

        :returns: True, если письмо переслано.
        """
        return bool(_FORWARD_SUBJECT.match(self.subject.strip())) or any(
            _FORWARD.fullmatch(line.strip().lstrip("> \t")) or _INLINE_FORWARD.search(line)
            for line in self.body.splitlines()
        )

    def manager_phone(self, email: str) -> str | None:
        """Извлекает один подписанный телефон автора, отбрасывая обложку и вложенные переписки.

        :param email: Адрес электронной почты.
        :returns: Телефон менеджера, если есть, иначе None.
        """
        body = self.body
        if self.is_forwarded():
            if self.manager_email() != email.casefold():
                return None
            lines = [line.strip().lstrip("> \t") for line in body.splitlines()]
            for index, line in enumerate(lines):
                if _FORWARD.fullmatch(line) or _INLINE_FORWARD.search(line) or _FROM.match(line):
                    body = "\n".join(lines[index + 1 :])
                    break
        lines = []
        for line in body.splitlines():
            line = line.strip().lstrip("> \t").replace("*", "")
            if _REPLY.fullmatch(line) or _FORWARD.fullmatch(line) or _GMAIL_ATTRIBUTION.match(line):
                break
            if _FROM.match(line) and lines:
                break
            if _HEADER.match(line) or _FROM.match(line):
                continue
            if line:
                lines.append(line)
        signature = "\n".join(lines[-12:])
        if any(addr.casefold() != email.casefold() for addr in EMAIL_ADDRESS.findall(signature)):
            return None
        numbers: set[str] = set()
        mobile: set[str] = set()
        for match in _PHONE.finditer(signature):
            prefix = signature[:match.start()].rstrip().split("\n")[-1]
            suffix = signature[match.end():].split("\n", 1)[0]
            if not _CONTACT_LABEL.search(prefix) or _OTHER_CONTACT.search(prefix + suffix):
                continue
            digits = re.sub(r"\D", "", match.group())[-10:]
            number = f"+7 {digits[:3]} {digits[3:6]}-{digits[6:8]}-{digits[8:]}"
            numbers.add(number)
            if digits.startswith("9"):
                mobile.add(number)
        preferred = mobile or numbers
        return preferred.pop() if len(preferred) == 1 else None

    def manager_email(self) -> str | None:
        """Находит отправителя верхней пересылки Mail.ru, Gmail или Outlook без поиска по подписи.

        :returns: Почта менеджера, если есть, иначе None.
        """
        lines = [line.strip().lstrip("> \t") for line in self.body.splitlines()]
        forwarded = bool(_FORWARD_SUBJECT.match(self.subject.strip()))
        for index, line in enumerate(lines):
            if _FORWARD.fullmatch(line):
                return _forward_sender(lines[index + 1 : index + 16])
            if marker := _INLINE_FORWARD.search(line):
                tail = line[marker.end():].strip()
                return _forward_sender([tail, *lines[index + 1 : index + 16]])
            if forwarded and _FROM.match(line):
                return _forward_sender(lines[index : index + 15])
        return None

    def current(self) -> "EmailSearchRequest":
        """Выбирает верхнее сообщение или первую содержательную пересылку без комментария.

        :returns: Текущая заявка из переписки.
        """
        raw = [line.strip() for line in self.body.splitlines()]
        lines = [line.lstrip("> \t") for line in raw]
        subject = self.subject
        forwarding = bool(_FORWARD_SUBJECT.match(subject.strip()))
        depth = 0
        if (
            not self.is_reply
            and not forwarding
            and not _REPLY_SUBJECT.match(subject.strip())
            and _quoted_body(raw, lines)
        ):
            depth = 1
        start = 0
        for index, line in enumerate(lines):
            if index < start or not line:
                continue
            forward = bool(_FORWARD.fullmatch(line))
            reply = bool(_REPLY.fullmatch(line))
            level = raw[index].count(">", 0, len(raw[index]) - len(line))
            if not (forward or reply or level > depth or _is_header(lines, index)):
                continue
            prefix = lines[start:index]
            can_unwrap = forwarding or (forward and not _REPLY_SUBJECT.match(subject.strip()))
            if not can_unwrap or any(item and not _COVER.fullmatch(item) for item in prefix):
                return EmailSearchRequest(subject, "\n".join(prefix).strip())

            # В Mail.ru текст пересылки часто целиком размечен как цитата.
            depth = level
            forwarding = True
            start = index + 1 if forward or reply else index
            end = _forward_body(lines, start)
            for header in lines[start:end]:
                if re.match(r"\*?(?:subject|тема)\s*:", header, re.I):
                    subject = header.partition(":")[2].strip(" *") or subject
            start = end
        if not start and not depth:
            return self
        return EmailSearchRequest(subject, "\n".join(lines[start:]).strip())

    def customer_reply(self) -> CustomerReply:
        """Отделяет историю переписки и реквизиты исходного письма от слов клиента.

        :returns: Категория ответа клиента.
        """
        body = replace(self, is_reply=True).current().body.strip()
        source = _GMAIL_ATTRIBUTION.search(body)
        if not source:
            return CustomerReply(body)
        return CustomerReply(
            body[: source.start()].rstrip(),
            source["address"],
            " ".join(source["date"].split()),
        )

    def as_text(self) -> str:
        """Формирует запрос с пометками темы и тела письма.

        :returns: Текстовое представление.
        """
        if not self.subject.strip():
            return self.body
        return f"Тема: {self.subject}\n\nТекст письма:\n{self.body}"
