from email.message import EmailMessage

import pytest
from app.services.mailbox import Mailbox, MailSettings, RetryableSendError, parse_message


def test_parse_message_and_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    incoming = EmailMessage()
    incoming["From"] = "Manager <manager@example.test>"
    incoming["Subject"] = "Audi"
    incoming["Message-ID"] = "<original@example.test>"
    incoming["References"] = "<previous@example.test>"
    incoming.set_content("Нужна Audi A8")
    parsed = parse_message(5, incoming.as_bytes())
    assert parsed.sender == "manager@example.test"
    assert "Audi A8" in parsed.text
    sent = []

    class FakeSMTP:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeSMTP":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def close(self) -> None:
            pass

        def login(self, address: str, password: str) -> None:
            assert (address, password) == ("ast@example.test", "secret")

        def send_message(self, message: EmailMessage) -> None:
            sent.append(message)

    monkeypatch.setattr("app.services.mailbox.smtplib.SMTP_SSL", FakeSMTP)
    result = Mailbox(MailSettings("ast@example.test", "secret")).send_reply(parsed, "КП", b"pdf")
    assert result is sent[0]
    assert sent[0]["To"] == "manager@example.test"
    assert sent[0]["In-Reply-To"] == "<original@example.test>"
    assert sent[0]["References"] == "<previous@example.test> <original@example.test>"
    assert "> Нужна Audi A8" in sent[0].get_body().get_content()
    assert list(sent[0].iter_attachments())[0].get_content_type() == "application/pdf"


def test_smtp_connection_failure_is_retryable_but_submission_failure_is_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mailbox = Mailbox(MailSettings("ast@example.test", "secret"))
    message = EmailMessage()

    def fail_connect(*args: object, **kwargs: object) -> None:
        raise OSError("network unreachable")

    monkeypatch.setattr("app.services.mailbox.smtplib.SMTP_SSL", fail_connect)
    with pytest.raises(RetryableSendError):
        mailbox.send_prepared(message)

    class BrokenSubmission:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def login(self, *args: object) -> None:
            pass

        def send_message(self, message: EmailMessage) -> None:
            raise OSError("connection lost after submission")

        def close(self) -> None:
            pass

    monkeypatch.setattr("app.services.mailbox.smtplib.SMTP_SSL", BrokenSubmission)
    with pytest.raises(OSError):
        mailbox.send_prepared(message)


def test_reject_missing_sender_and_message_id() -> None:
    with pytest.raises(ValueError):
        parse_message(1, b"Subject: test\n\nbody")


def test_automatic_reply_is_marked() -> None:
    message = EmailMessage()
    message["From"] = "manager@example.test"
    message["Message-ID"] = "<automatic@example.test>"
    message["Auto-Submitted"] = "auto-replied"
    message.set_content("Нет на рабочем месте")
    assert parse_message(1, message.as_bytes()).automated


def test_html_message_text_is_extracted() -> None:
    message = EmailMessage()
    message["From"] = "manager@example.test"
    message["Message-ID"] = "<html@example.test>"
    message.set_content(
        "<html><style>hidden</style><body><p>Найдите Audi A8</p></body></html>", subtype="html"
    )
    parsed = parse_message(1, message.as_bytes())
    assert "Найдите Audi A8" in parsed.text
    assert "hidden" not in parsed.text


def test_bad_mail_does_not_block_following_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    message = EmailMessage()
    message["From"] = "manager@example.test"
    message["Message-ID"] = "<valid@example.test>"
    message.set_content("Найдите Audi A8")

    class FakeIMAP:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeIMAP":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def login(self, *args: object) -> None:
            pass

        def select(self, *args: object, **kwargs: object) -> tuple:
            return "OK", []

        def response(self, *args: object) -> tuple:
            return "UIDVALIDITY", [b"123"]

        def uid(self, command: str, *args: object) -> tuple:
            if command == "search":
                return "OK", [b"10 11"]
            data = b"Subject: broken\n\nbody" if args[0] == "10" else message.as_bytes()
            return "OK", [(b"metadata", data)]

    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", FakeIMAP)
    validity, messages = Mailbox(MailSettings("ast@example.test", "secret")).read_after(0)
    assert validity == 123
    assert messages[0].parse_error
    assert messages[1].text.strip() == "Найдите Audi A8"


def test_mark_read_checks_uidvalidity_before_storing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class FakeIMAP:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeIMAP":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def login(self, *args: object) -> None:
            pass

        def select(self, *args: object, **kwargs: object) -> tuple:
            assert kwargs["readonly"] is False
            return "OK", []

        def response(self, *args: object) -> tuple:
            return "UIDVALIDITY", [b"123"]

        def uid(self, *args: object) -> tuple:
            calls.append(args)
            return "OK", []

    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", FakeIMAP)
    mailbox = Mailbox(MailSettings("ast@example.test", "secret"))
    with pytest.raises(RuntimeError, match="UIDVALIDITY changed"):
        mailbox.mark_read(10, 124)
    assert calls == []
    mailbox.mark_read(10, 123)
    assert calls == [("store", "10", "+FLAGS.SILENT", r"(\Seen)")]


@pytest.mark.parametrize("already_saved", [False, True])
def test_archive_sent_discovers_folder_and_does_not_duplicate(
    monkeypatch: pytest.MonkeyPatch, already_saved: bool,
) -> None:
    operations = []

    class FakeIMAP:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def __enter__(self) -> "FakeIMAP":
            return self

        def __exit__(self, *args: object) -> None:
            pass

        def login(self, *args: object) -> None:
            pass

        def list(self) -> tuple:
            return "OK", [b'(\\HasNoChildren \\Sent) "|" Sent']

        def select(self, folder: str, readonly: bool) -> tuple:
            assert folder == "Sent" and readonly
            return "OK", []

        def uid(self, *args: object) -> tuple:
            return "OK", [b"123" if already_saved else b""]

        def append(self, *args: object) -> tuple:
            operations.append(args)
            return "OK", []

    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", FakeIMAP)
    message = EmailMessage()
    message["Message-ID"] = "<outgoing@example.test>"
    message.set_content("Ответ")
    Mailbox(MailSettings("ast@example.test", "secret")).archive_sent(message)
    assert len(operations) == (0 if already_saved else 1)
    if operations:
        assert operations[0][:3] == ("Sent", r"(\Seen)", None)
        assert b"Message-ID: <outgoing@example.test>" in operations[0][3]


@pytest.mark.parametrize("found", [False, True])
def test_sent_header_search_failure_scans_headers_without_duplicate(monkeypatch, found):
    appended = []

    class FakeIMAP:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def login(self, *args): pass
        def select(self, *args, **kwargs): return "OK", []
        def uid(self, command, *args):
            if command == "search" and args[-1] != "ALL":
                return "NO", [b"[UNAVAILABLE] Backend error"]
            if command == "search":
                return "OK", [b"10 11"]
            assert command == "fetch"
            second = b"<outgoing@example.test>" if found else b"<other@example.test>"
            return "OK", [(b'1 (UID 10 BODY[HEADER.FIELDS (MESSAGE-ID)] {30}', b'Message-ID: <first@example.test>\r\n\r\n'),
                          (b'2 (UID 11 BODY[HEADER.FIELDS (MESSAGE-ID)] {30}', b'Message-ID: ' + second + b'\r\n\r\n'), b')']
        def append(self, *args):
            appended.append(args)
            return "OK", []

    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", FakeIMAP)
    message = EmailMessage()
    message["Message-ID"] = "<outgoing@example.test>"
    message.set_content("Ответ")
    Mailbox(MailSettings("ast@example.test", "secret", sent_folder="Sent")).archive_sent(message)
    assert len(appended) == (0 if found else 1)


def test_sent_header_scan_incomplete_never_appends(monkeypatch):
    appended = []

    class FakeIMAP:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def login(self, *args): pass
        def select(self, *args, **kwargs): return "OK", []
        def uid(self, command, *args):
            if command == "search" and args[-1] != "ALL":
                return "NO", [b"unavailable"]
            if command == "search":
                return "OK", [b"10 11"]
            return "OK", [(b'1 (UID 10 BODY[HEADER.FIELDS (MESSAGE-ID)] {0}', b'\r\n'), b')']
        def append(self, *args):
            appended.append(args)
            return "OK", []

    monkeypatch.setattr("app.services.mailbox.imaplib.IMAP4_SSL", FakeIMAP)
    message = EmailMessage()
    message["Message-ID"] = "<outgoing@example.test>"
    with pytest.raises(RuntimeError, match="Incomplete"):
        Mailbox(MailSettings("ast@example.test", "secret", sent_folder="Sent")).archive_sent(message)
    assert not appended


def test_internal_date_uses_server_timestamp():
    from datetime import UTC, datetime

    from app.services.mailbox import internal_date

    parts = [(b'1 (UID 42 INTERNALDATE "02-Dec-2026 10:11:12 +0400" BODY[] {4}', b'test')]
    assert internal_date(parts) == datetime(2026, 12, 2, 6, 11, 12, tzinfo=UTC)
    assert internal_date([(b'1 (UID 42)', b'test')]) is None
