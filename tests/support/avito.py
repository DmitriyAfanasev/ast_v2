from unittest.mock import MagicMock

import pytest
from scrapling.engines.toolbelt.custom import Response

URL = "https://www.avito.ru/moskva/avtomobili/aston_martin_dbx_4.0_at_2026_8219686430"


PHOTO = "https://10.img.avito.st/image/1/car"


CARD = f"""
<html><head>
<link rel="canonical" href="{URL}">
<meta property="product:price:amount" content="43046600">
<meta property="product:price:currency" content="RUB">
</head><body>
<h1 data-marker="item-view/title-info">Aston Martin DBX 4.0 AT, 2026&nbsp;</h1>
<span data-marker="item-view/item-price">43&nbsp;046&nbsp;600 ₽</span>
<div data-marker="item-view/main-gallery">
  <img src="{PHOTO}" alt="Новый Aston Martin DBX 4.0 AT, 2026, цена 43046600 руб., Москва">
  <img src="{PHOTO}"><img src="https://img.avito.st.example.org/x">
  <img src="http://10.img.avito.st/image/unsafe">
</div>
<div data-marker="item-view/item-params"><ul>
  <li><span>Год выпуска:</span> 2026</li><li>Модификация: 4.0 AT (707 л.с.)</li>
  <li>Объём двигателя: 4 л</li><li>Тип двигателя: Бензин</li>
  <li>Коробка передач: Автомат</li><li>Привод: Полный</li>
  <li>Цвет: Зелёный</li><li>Тип кузова: Внедорожник 5-дверный</li>
  <li>VIN или номер кузова: скрыто</li>
</ul></div>
<div data-marker="item-view/item-description">
  <p>Цена с НДС.</p><p>Комплектация:</p><p>• Обогрев руля</p><p>seller@example.org</p>
</div>
<div data-marker="item"><img src="https://10.img.avito.st/image/other"></div>
</body></html>
"""


def mock_browser_session(
    monkeypatch: pytest.MonkeyPatch,
    html: str,
    status: int = 200,
) -> MagicMock:
    """Подменяет только браузер, оставляя настоящий ответ и селекторы Scrapling."""
    factory = MagicMock()
    session = factory.return_value
    session.fetch.return_value = Response(URL, html, status, "", {}, {}, {})
    monkeypatch.setattr("app.providers.avito.StealthySession", factory)
    return factory
