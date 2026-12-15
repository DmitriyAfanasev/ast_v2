"""Проверяет различие пустой выдачи и ошибок площадок."""

import httpx
import pytest
from app.domain.schemas import CarSearchFilters
from app.providers.auto_ru import AutoRuProvider
from app.providers.base import ProviderUnavailable
from app.providers.drom import DromProvider
from app.providers.empty_search import is_empty_search


@pytest.mark.parametrize(
    ("provider_type", "message"),
    [
        (AutoRuProvider, "Ничего не найдено"),
        (DromProvider, "К сожалению, по заданным условиям не найдено ни одного объявления."),
    ],
)
async def test_empty_search_ignores_similar_offers(
    provider_type: type[AutoRuProvider] | type[DromProvider],
    message: str,
) -> None:
    """Пустая выдача не превращается в ошибку или похожие предложения."""
    html = f"<h2>{message}</h2><h2>Похожие предложения</h2>"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=html, headers={"content-type": "text/html"})
    )
    assert await provider_type(transport=transport).search(CarSearchFilters()) == []


@pytest.mark.parametrize(
    "html",
    [
        "<button disabled><span>Нет предложений</span></button>",
        '<div role="button" aria-disabled="true">Нет предложений</div>',
        "<h2>Сбросьте фильтры</h2><p>Возможно, предложения с такими параметрами очень редки</p>",
    ],
)
def test_auto_ru_empty_search_does_not_include_suggested_listings(html: str) -> None:
    """Пустая выдача с подсказками и похожими объявлениями не даёт кандидатов."""
    provider = AutoRuProvider()
    html += (
        '<h2>Похожие предложения</h2><a href="/cars/used/sale/bmw/x5/12345678-abcdef12/">BMW</a>'
    )
    assert provider._parse_listings(html, page_url="https://auto.ru/rossiya/cars/bmw/x5/all/") == []


def test_auto_ru_regional_no_offers_is_not_empty_search() -> None:
    """Отсутствие предложений в другом регионе не скрывает реальную ошибку разбора."""
    provider = AutoRuProvider()
    with pytest.raises(ValueError):
        provider._parse_listings(
            "<div>Москва: Нет предложений</div>", page_url="https://auto.ru/rossiya/cars/"
        )


@pytest.mark.parametrize("provider_type", [AutoRuProvider, DromProvider])
async def test_unknown_search_page_still_fails(
    provider_type: type[AutoRuProvider] | type[DromProvider],
) -> None:
    """Скрытый текст и неизвестная разметка не считаются пустой выдачей."""
    html = (
        "<script>Ничего не найдено</script><div hidden>"
        "По заданным условиям не найдено ни одного объявления</div><h1>Ошибка</h1>"
    )
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=html, headers={"content-type": "text/html"})
    )
    with pytest.raises(ProviderUnavailable):
        await provider_type(transport=transport).search(CarSearchFilters())


def test_empty_message_on_detail_is_not_search_result() -> None:
    """Сообщение на странице карточки не скрывает ошибку её разбора."""
    provider = AutoRuProvider()
    with pytest.raises(ValueError):
        provider._parse_listings(
            "<h1>Ничего не найдено</h1>",
            page_url="https://auto.ru/cars/used/sale/bmw/x5/12345678-abcdef12/",
        )


@pytest.mark.parametrize(
    "message",
    [
        "Ничего не найдено",
        "Не найдено ни одного объявления",
        "Объявления не найдены",
    ],
)
def test_avito_empty_search_message_is_recognized(message: str) -> None:
    """Распознаёт видимое сообщение Авито об отсутствии объявлений."""
    assert is_empty_search(f"<h1>Поиск автомобилей</h1><p>{message}</p>", provider="avito")


def test_avito_hidden_empty_message_is_not_empty_search() -> None:
    """Скрытый текст не подтверждает пустую выдачу Авито."""
    html = (
        "<script>Ничего не найдено</script>"
        '<div hidden>Не найдено ни одного объявления</div>'
        "<h1>Ошибка</h1>"
    )
    assert not is_empty_search(html, provider="avito")
