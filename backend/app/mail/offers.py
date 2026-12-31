"""Итоги независимых подборов и текст одного ответа на почтовую заявку."""

from dataclasses import dataclass
from decimal import Decimal

from app.offers.contracts import PreparedOffer
from app.offers.diagnostics.report import OfferDiagnostics
from app.offers.progress import OfferComparison


def _rubles(amount: Decimal) -> str:
    """Показывает сумму в рублях, сохраняя ненулевые копейки при сравнении с бюджетом.

    :param amount: Сумма в валюте расчёта.
    :returns: Сумма в рублях для отображения.
    """
    number = f"{amount:,.2f}".removesuffix(".00").replace(",", " ").replace(".", ",")
    return f"{number} ₽"


@dataclass(frozen=True)
class VehicleResult:
    """Хранит готовое КП либо причину отсутствия предложения по одной позиции.

    :ivar name: Имя для поиска или отображения.
    :ivar diagnostics: Накопленные результаты и причины отсева.
    :ivar offer: Подготовленное коммерческое предложение.
    :ivar reason: Причина принятого решения.
    :ivar failed: Сведения о неудачной попытке.
    """

    name: str
    diagnostics: OfferDiagnostics
    offer: PreparedOffer | None = None
    reason: str | None = None
    failed: bool = False

    def budget_notice(self) -> str:
        """Указывает итоговую цену и превышение бюджета только для этой позиции.

        :returns: Пояснение по бюджету.
        """
        budget = self.diagnostics.budget_rub
        total = self.offer.price_rub if self.offer else None
        if budget is None or total is None or total <= budget:
            return ""
        return (
            f"{self.name} — {_rubles(total)} с НДС. "
            f"Это на {_rubles(total - budget)} выше бюджета {_rubles(budget)}."
        )

    def report(self) -> str:
        """Добавляет к условиям поиска итог для сотрудников, включая частичные отказы.

        :returns: Текст отчёта.
        """
        lines = [self.diagnostics.request_summary() or self.name]
        if self.offer is None:
            lines.append("Нужен ручной подбор. " + (self.reason or "Нет подходящих вариантов."))
        else:
            lines.append(f"КП — {self.offer.vehicle or self.name}")
            if notice := self.budget_notice():
                lines.append(notice)
            elif self.offer.price_rub is not None:
                lines.append(f"Цена в КП — {self.offer.price_rub:,.0f} ₽".replace(",", " "))
            if self.offer.listing_url:
                lines.append(self.offer.listing_url)
        return "\n• ".join(lines)


def offer_comparison(results: list[VehicleResult]) -> OfferComparison | None:
    """Сохраняет решения по позициям, считая каждое объявление один раз в общей выдаче.

    :param results: Результаты обработки в исходном порядке.
    :returns: Сравнение предложений, если есть, иначе None.
    """
    rows = []
    for result in results:
        offer = result.offer
        items = result.diagnostics.comparison(result.name, offer.listing_url if offer else None)
        if offer and offer.price_rub is not None:
            for item in items:
                if item["selected"]:
                    item["offer_rub"] = str(offer.price_rub)
        rows.extend(items)
    if not rows:
        return None
    unique = {(entry["source"], entry["external_id"]) for entry in rows}
    return OfferComparison(found=len(unique), partial=False, listings=rows)


def search_summary(results: list[VehicleResult]) -> str:
    """Сохраняет условия и результат каждой позиции в общей сводке письма.

    :param results: Результаты обработки в исходном порядке.
    :returns: Сводка поиска.
    """
    if len(results) == 1:
        summary = results[0].diagnostics.request_summary()
        notice = results[0].budget_notice()
        return "\n• ".join(filter(None, (summary, notice)))
    return "\n• ".join(result.report() for result in results)


def reply_text(results: list[VehicleResult]) -> str:
    """Связывает автомобили с вложениями и явно обозначает позиции без готового КП.

    :param results: Результаты обработки в исходном порядке.
    :returns: Текст ответа клиенту.
    """
    ready = [result for result in results if result.offer]
    missing = [result.name for result in results if not result.offer]
    if len(results) == 1:
        lines = ["Направляем предварительное предложение во вложении."]
    elif len(ready) == 1:
        lines = [f"Направляем предварительное предложение по {ready[0].name} во вложении."]
    else:
        lines = ["Направляем предварительные предложения во вложениях."]
        lines.extend(f"offer-{i}.pdf — {result.name}" for i, result in enumerate(ready, 1))
    lines.extend(notice for result in ready if (notice := result.budget_notice()))
    if missing:
        lines.append("Пока не удалось подготовить КП по следующим позициям:")
        lines.extend(f"• {name}" for name in missing)
    return "\n".join(lines)
