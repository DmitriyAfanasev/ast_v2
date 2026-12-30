from decimal import Decimal

import pytest
from app.domain.offer_calculation import VatStatus, calculate_offer
from app.offers.models import OfferCandidate
from app.offers.selection.pricing import final_price
from app.offers.selection.vat import explicit_price_vat, listing_vat
from support.offers import FIXED_MARKUP, candidate


def test_price_and_unknown_vat() -> None:
    included = candidate(1, 2_000_000, 1, VatStatus.INCLUDED)
    excluded = candidate(2, 2_000_000, 1, VatStatus.EXCLUDED)
    assert final_price(included, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_200_000)
    assert final_price(excluded, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_684_000)
    unknown = candidate(3, 2_000_000, 1, VatStatus.UNKNOWN)
    assert final_price(unknown, Decimal("0.22"), FIXED_MARKUP) == Decimal(2_684_000)
    for item in (included, excluded, unknown):
        calculation = calculate_offer(item.listing.price, item.vat, Decimal("0.22"), FIXED_MARKUP)
        assert calculation.vat_status == item.vat
        assert calculation.applied_vat_rate == (None if item is included else Decimal("0.22"))
        assert calculation.added_vat_rub == (0 if item is included else 484_000)


@pytest.mark.parametrize(
    ("text", "expected", "quote"),
    [
        ("Цeна укaзанa c НДС 22%", VatStatus.INCLUDED, "Цeна укaзанa c НДС"),
        ("Цeна укaзанa бeз HДC", VatStatus.EXCLUDED, "Цeна укaзанa бeз HДC"),
        (
            "НДС 22% включен в стоимость автомобиля",
            VatStatus.INCLUDED,
            "НДС 22% включен в стоимость",
        ),
        ("Полный НДС уже включён в цену", VatStatus.INCLUDED, "НДС уже включён в цену"),
        (
            "НДС уже включен в указанную сумму",
            VatStatus.INCLUDED,
            "НДС уже включен в указанную сумму",
        ),
        ("Возможна продажа с НДС", VatStatus.UNKNOWN, ""),
        (
            "Стоимость указана без НДС.\nАвтомобиль можно приобрести:\n"
            "✔️за наличные\n✔️с полным НДС\n✔️на юридическое лицо\n✔️в кредит\n✔️в лизинг",
            VatStatus.EXCLUDED, "Стоимость указана без НДС",
        ),
        ("Цена без НДС. Цена с полным НДС 18 000 000 ₽.", VatStatus.UNKNOWN, ""),
        ("Возможно, НДС включен в стоимость", VatStatus.UNKNOWN, ""),
        ("Вoзможна цeна c НДС", VatStatus.UNKNOWN, ""),
        ("Цена с НДС. Цeна бeз HДC по запросу", VatStatus.UNKNOWN, ""),
    ],
)
def test_vat_with_mixed_alphabets(text: str, expected: VatStatus, quote: str) -> None:
    """Смешанные алфавиты не скрывают оговорки и не меняют исходную цитату."""
    assert explicit_price_vat(text) == (expected, quote)


def test_vat_label_in_listing_attributes() -> None:
    """Одна метка продажи с НДС не подтверждает включение налога в цену."""
    listing = candidate(1, 8_990_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}}}
    )
    assert listing_vat(listing) == VatStatus.UNKNOWN
    assert final_price(
        OfferCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    ) == Decimal(11_211_800)
    assert (
        listing_vat(listing.model_copy(update={"description_original": "без НДС"}))
        == VatStatus.UNKNOWN
    )
    assert listing_vat(
        listing.model_copy(update={"description_original": "Доступна продажа с НДС"}),
    ) == VatStatus.UNKNOWN
    description = (
        "Стоимость указана без НДС. Автомобиль можно приобрести: "
        "✔️за наличные ✔️с полным НДС ✔️на юридическое лицо ✔️в кредит ✔️в лизинг"
    )
    assert listing_vat(
        listing.model_copy(update={"description_original": description}),
    ) == VatStatus.EXCLUDED


def test_camry_badge_alone_adds_vat_to_price_and_markup() -> None:
    """Для метки без подтверждения НДС добавляет налог по согласованному правилу."""
    listing = candidate(1, 3_999_900, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={"extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}}},
    )
    result = final_price(
        OfferCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    )
    assert result == Decimal("5123878.00")


def test_vat_amount_conflicting_with_listing_price_is_unknown() -> None:
    """Не относит отдельную цену с НДС к другой сумме в шапке объявления."""
    listing = candidate(1, 12_600_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
                "description_original": "Цена: 15 372 000 ₽ с НДС.",
            "extra": {"attributes": {"Продажа с НДС": "Возможен вычет"}},
        },
    )
    assert listing_vat(listing) == VatStatus.UNKNOWN
    updated = listing.model_copy(update={"price": Decimal(15_372_000)})
    assert listing_vat(updated) == VatStatus.INCLUDED
    updated = listing.model_copy(update={
        "description_original": "Полный НДС включён в цену 15 372 000 рублей.",
    })
    assert listing_vat(updated) == VatStatus.UNKNOWN


def test_price_explicitly_excludes_vat_with_accounting_wording() -> None:
    listing = candidate(1, 14_878_000, 0, VatStatus.UNKNOWN).listing.model_copy(
        update={
            "description_original": "☑️Новый автомобиль\n☑️Цена указана без учёта НДС\n☑️Лизинг",
        }
    )
    assert listing_vat(listing) == VatStatus.EXCLUDED
    assert final_price(
        OfferCandidate(listing, listing_vat(listing), Decimal(0)),
        Decimal("0.22"),
        FIXED_MARKUP,
    ) == Decimal("18395160.00")
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Возможна цена без учета НДС",
                }
            )
        )
        == VatStatus.UNKNOWN
    )


def test_vat_for_full_vat_price_in_both_offer_workflows():
    listing = candidate(1, 5_800_000, 0, VatStatus.UNKNOWN).listing
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Новый автомобиль, ЦЕНА УКАЗАНА С ПОЛНЫМ НДС, доставка обсуждается."
                }
            )
        )
        == VatStatus.INCLUDED
    )
    assert (
        listing_vat(
            listing.model_copy(update={"description_original": "Возможна цена с полным НДС."})
        )
        == VatStatus.UNKNOWN
    )
    assert (
        listing_vat(
            listing.model_copy(
                update={
                    "description_original": "Цена указана с полным НДС, цена без НДС по запросу."
                }
            )
        )
        == VatStatus.UNKNOWN
    )
