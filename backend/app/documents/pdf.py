"""Операции с готовыми страницами КП под общей блокировкой PyMuPDF."""

import threading
from pathlib import Path

import pymupdf

PDF_LOCK = threading.RLock()
COMPANY_DETAILS = Path(__file__).with_name("ast_company_details.pdf")
_DETAILS_MARKER = "ASTCompanyDetails"


def combine_offers(documents: list[bytes]) -> bytes:
    """Собирает все страницы отправленных КП в один файл истории в порядке вложений.

    :param documents: PDF в порядке позиций заявки.
    :returns: Объединённый PDF.
    """
    with PDF_LOCK, pymupdf.open() as combined:
        for content in documents:
            with pymupdf.open(stream=content, filetype="pdf") as document:
                combined.insert_pdf(document)
        return combined.tobytes()


def append_company_details(content: bytes) -> bytes:
    """Добавляет к готовому КП исходный слайд АСТ без масштабирования.

    :param content: Содержимое документа.
    :returns: PDF с реквизитами компании.
    """
    with (
        PDF_LOCK,
        pymupdf.open(stream=content, filetype="pdf") as document,
        pymupdf.open(COMPANY_DETAILS) as details,
    ):
        document.insert_pdf(details)
        document.xref_set_key(document[-1].xref, _DETAILS_MARKER, "true")
        return document.tobytes()


def has_company_details(document: pymupdf.Document) -> bool:
    """Отличает КП с реквизитами от произвольного многостраничного документа.

    :param document: Открытый PDF предложения.
    :returns: True, если найдена страница с реквизитами.
    """
    return len(document) == 2 and document.xref_get_key(document[1].xref, _DETAILS_MARKER) == (
        "bool",
        "true",
    )
