"""Иллюстративные оценки стоимости доставки, а не определение пошлин и налогов."""

import os
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import Field

from app.domain.enums import BuyerType, CalculationMode, PurchasePurpose
from app.domain.errors import InvalidPricingPolicy, UnsupportedPricingScenario
from app.domain.schemas import CarListing, PriceCalculation, PriceLine, Schema


class PricingPolicy(Schema):
    """Содержит курсы, тарифы и допущения демонстрационного расчёта.

    :ivar version: Версия данных для проверки актуальности.
    :ivar rate_date: Дата курса валют.
    :ivar destination_country: Страна назначения.
    :ivar destination_city: Город назначения.
    :ivar validity_hours: Срок действия в часах.
    :ivar currency: Валюта цены.
    :ivar exchange_rates: Курсы валют.
    :ivar logistics: Расходы на перевозку.
    :ivar recycling_fee: Утилизационный сбор.
    :ivar paperwork: Расходы на оформление.
    :ivar service_fee: Стоимость услуг.
    :ivar duty_rate: Ставка пошлины.
    :ivar contingency_rate: Резерв на дополнительные расходы.
    :ivar rate_source: Источник курса.
    """

    version: str = "demo-policy-v2"
    rate_date: date = Field(default_factory=lambda: datetime.now(UTC).date())
    destination_country: str = Field(default="RU", pattern=r"^[A-Z]{2}$")
    destination_city: str = "Москва"
    validity_hours: Literal[24] = 24

    currency: str = Field(default="RUB", pattern=r"^[A-Z]{3}$")
    exchange_rates: dict[str, Decimal] = Field(
        default_factory=lambda: {
            "RUB": Decimal("1"),
            "EUR": Decimal("100"),
            "USD": Decimal("90"),
            "KRW": Decimal("0.07"),
            "JPY": Decimal("0.6"),
            "BYN": Decimal("28"),
            "GEL": Decimal("33"),
            "CNY": Decimal("12.5"),
            "AED": Decimal("24.5"),
        }
    )
    logistics: Decimal = Field(default=Decimal("200000"), ge=0, allow_inf_nan=False)
    recycling_fee: Decimal = Field(default=Decimal("500000"), ge=0, allow_inf_nan=False)
    paperwork: Decimal = Field(default=Decimal("45000"), ge=0, allow_inf_nan=False)
    service_fee: Decimal = Field(default=Decimal("100000"), ge=0, allow_inf_nan=False)
    duty_rate: Decimal = Field(default=Decimal("0.15"), ge=0, le=1, allow_inf_nan=False)
    contingency_rate: Decimal = Field(default=Decimal("0.03"), ge=0, le=1, allow_inf_nan=False)
    rate_source: str = "демонстрационные курсы и тарифы; не биржевые курсы и не таможенные ставки"


class PricingEngine:
    """Считает предварительную стоимость автомобиля по заданной политике.

    :ivar policy: Параметры расчёта стоимости ввоза.
    """

    def __init__(self, policy: PricingPolicy | None = None) -> None:
        """Берёт политику из аргумента или ``PRICING_POLICY_JSON``, иначе значения по умолчанию.

        :param policy: Параметры расчёта стоимости ввоза.
        """
        if policy is not None:
            self.policy = policy
        else:
            configured = os.getenv("PRICING_POLICY_JSON")
            self.policy = (
                PricingPolicy.model_validate_json(configured)
                if configured and configured.strip()
                else PricingPolicy()
            )

    def calculate(
        self,
        listing: CarListing,
        mode: CalculationMode = CalculationMode.DETAILED,
        *,
        buyer_type: BuyerType = BuyerType.INDIVIDUAL,
        purchase_purpose: PurchasePurpose = PurchasePurpose.PERSONAL,
    ) -> PriceCalculation:
        """Оценивает персональный импорт для физического лица по демонстрационным тарифам.

        Для юрлиц и лизинга нужны отдельные политики налогов, сборов и
        финансирования, поэтому такие сценарии отклоняются явно, а не
        рассчитываются по персональной оценке.

        :param listing: Карточка объявления.
        :param mode: Режим расчёта стоимости.
        :param buyer_type: Категория покупателя.
        :param purchase_purpose: Цель приобретения.
        :returns: Состав и итог расчёта цены.
        :raises UnsupportedPricingScenario: Расчёт для юрлиц и лизинга пока не поддерживается.
        :raises InvalidPricingPolicy: Недопустимые параметры расчёта цены.
        """
        if buyer_type != BuyerType.INDIVIDUAL or purchase_purpose != PurchasePurpose.PERSONAL:
            raise UnsupportedPricingScenario("Расчёт для юрлиц и лизинга пока не поддерживается")
        listing = CarListing.model_validate(listing)
        if mode not in set(CalculationMode):
            raise InvalidPricingPolicy("mode must be detailed, estimate or summary")
        policy = self.policy
        if policy.currency != "RUB":
            raise InvalidPricingPolicy("landed cost policy must use RUB")
        try:
            rate = policy.exchange_rates[listing.currency]
        except KeyError as exc:
            raise InvalidPricingPolicy(f"missing FX rate for {listing.currency}") from exc
        if not rate.is_finite() or rate <= 0:
            raise InvalidPricingPolicy("FX rate must be finite and positive")
        if listing.currency == policy.currency and rate != 1:
            raise InvalidPricingPolicy("same-currency FX rate must equal one")

        def round_money(value: Decimal) -> Decimal:
            """Округляет денежную сумму до копеек по правилу половины вверх.

            :param value: Исходное значение для проверки.
            :returns: Округлённая сумма.
            """
            return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        vehicle = round_money(listing.price * rate)
        duty = round_money(vehicle * policy.duty_rate)
        costs = [
            ("vehicle", "Автомобиль", vehicle),
            ("logistics", "Логистика и доставка", round_money(policy.logistics)),
            ("duty", "Таможенная пошлина (демо)", duty),
            ("recycling", "Утилизационный сбор (демо)", round_money(policy.recycling_fee)),
            ("paperwork", "Оформление и сертификация", round_money(policy.paperwork)),
            ("commission", "Комиссия", round_money(policy.service_fee)),
        ]
        costs.append(
            (
                "contingency",
                "Резерв расходов",
                round_money(sum((cost[2] for cost in costs), Decimal(0)) * policy.contingency_rate),
            )
        )
        return PriceCalculation(
            mode=mode,
            listing_source=listing.source,
            listing_external_id=listing.external_id,
            currency=policy.currency,
            total=sum((cost[2] for cost in costs), Decimal(0)),
            total_rub=sum((cost[2] for cost in costs), Decimal(0)),
            lines=[
                PriceLine(code=code, label=label, amount=amount, currency=policy.currency)
                for code, label, amount in costs
            ],
            assumptions={
                "policy": policy.model_dump(mode="json"),
                "buyer_type": buyer_type,
                "purchase_purpose": purchase_purpose,
                "exchange_rate": str(rate),
                "source_currency": listing.currency,
                "rounding": "ROUND_HALF_UP, 2 decimals",
                "policy_version": policy.version,
                "rate_date": policy.rate_date.isoformat(),
                "source_country": listing.country,
                "destination_country": policy.destination_country,
                "destination_city": policy.destination_city,
                "validity_hours": policy.validity_hours,
                "missing_attributes": [
                    name
                    for name in ("year", "engine_volume_cm3", "power_hp", "fuel_type")
                    if getattr(listing, name) is None
                ],
            },
            warnings=[
                (
                    "Демонстрационный расчет: проверьте курс, доставку, налоги, "
                    "пошлины и утилизационный сбор перед покупкой."
                ),
                "Состояние, наличие автомобиля и сведения продавца не проверены.",
                *[
                    f"Не указан критичный параметр: {label}"
                    for name, label in {
                        "year": "год выпуска",
                        "engine_volume_cm3": "точный объём двигателя в см³",
                        "power_hp": "мощность",
                        "fuel_type": "тип топлива",
                    }.items()
                    if getattr(listing, name) is None
                ],
            ],
            demonstration=True,
        )
