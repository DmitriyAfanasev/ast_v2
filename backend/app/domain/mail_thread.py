"""Выбор актуальной части почтовой заявки без изменения исходного письма."""

import re
from dataclasses import dataclass

_FORWARD_SUBJECT = re.compile(r"^(?:fwd?|пересылка)\s*:", re.I)
_REPLY_SUBJECT = re.compile(r"^(?:re|ответ)\s*:", re.I)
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
_HEADER = re.compile(r"\*?(sent|date|to|cc|subject|дата|отправлено|кому|копия|тема)\s*:", re.I)
_COVER = re.compile(
    r"(?:отправлено (?:из|с) .+|sent from my .+|добрый (?:день|вечер)|доброе утро|"
    r"здравствуйте|коллеги|(?:прошу )?в работу|прошу помочь с поиском|см\.? ниже|[-_]+)[!., ]*",
    re.I,
)


def _is_header(lines: list[str], index: int) -> bool:
    """Отличает блок заголовков Outlook от строки с нижней границей цены или года."""
    line = lines[index]
    return bool(_FROM.match(line)) and (
        "@" in line or any(_HEADER.match(item) for item in lines[index + 1 : index + 6])
    )


def _forward_body(lines: list[str], index: int) -> int:
    """Пропускает служебные поля в начале вложенной пересылки."""
    while index < len(lines):
        line = lines[index]
        if line and not (_FROM.match(line) or _HEADER.match(line) or _REPLY.fullmatch(line)):
            break
        index += 1
    return index


@dataclass(frozen=True)
class EmailSearchRequest:
    """Содержит тему и тело письма для извлечения параметров и поиска."""

    subject: str
    body: str

    def current(self) -> "EmailSearchRequest":
        """Выбирает верхнее сообщение или первую содержательную пересылку без комментария."""
        raw = [line.strip() for line in self.body.splitlines()]
        lines = [line.lstrip("> \t") for line in raw]
        subject = self.subject
        forwarding = bool(_FORWARD_SUBJECT.match(subject.strip()))
        depth = 0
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

    def as_text(self) -> str:
        """Формирует запрос с пометками темы и тела письма."""
        if not self.subject.strip():
            return self.body
        return f"Тема: {self.subject}\n\nТекст письма:\n{self.body}"
