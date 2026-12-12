import pytest
from app.providers.model_routes import find_model_route


@pytest.mark.parametrize(
    ("provider", "brand", "model", "html", "expected"),
    [
        (
            "drom",
            "ford",
            "F-150",
            '<a href="/ford/f150/">F150</a>',
            "https://auto.drom.ru/ford/f150/",
        ),
        (
            "drom",
            "mazda",
            "CX-5",
            '<a href="/mazda/cx-5/">CX-5</a>',
            "https://auto.drom.ru/mazda/cx-5/",
        ),
        (
            "auto_ru",
            "ford",
            "F-150",
            '<a href="/samara/cars/ford/f_150/used/">F-150</a>',
            "https://auto.ru/cars/ford/f_150/",
        ),
        (
            "auto_ru",
            "toyota",
            "RAV4",
            '<a href="/cars/toyota/rav_4/new/">RAV 4</a>',
            "https://auto.ru/cars/toyota/rav_4/",
        ),
    ],
)
def test_model_routes_come_from_each_marketplace(
    provider,
    brand,
    model,
    html,
    expected,
):
    assert find_model_route(html, brand=brand, model=model, provider=provider) == expected


def test_untrusted_or_ambiguous_routes_are_not_used():
    html = (
        '<a href="https://evil.example/ford/f150/">F150</a>'
        '<a href="/ford/f150/">F150</a><a href="/ford/another/">F150</a>'
    )
    assert find_model_route(html, brand="ford", model="F-150", provider="drom") is None
