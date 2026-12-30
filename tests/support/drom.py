import json

URL = "https://auto.drom.ru/novosibirsk/toyota/camry/116283061.html"


PHOTO = "https://s12.auto.drom.ru/photo/v2/example/gen600.jpg"


def vehicle(**changes: object) -> dict[str, object]:
    """Собирает синтетическую запись автомобиля с переопределением полей."""
    record = {
        "@type": "Car",
        "name": "Toyota Camry",
        "brand": {"@type": "Brand", "name": "Toyota"},
        "model": "Camry",
        "vehicleModelDate": "2025",
        "offers": {"@type": "Offer", "url": URL, "price": 4000000, "priceCurrency": "RUB"},
        "mileageFromOdometer": {"value": "8912", "unitCode": "KMT"},
        "image": {"@type": "ImageObject", "url": PHOTO},
        "vehicleIdentificationNumber": "528**************",
    }
    return record | changes


def ld(record: object) -> str:
    """Кодирует тестовую запись в JSON-LD."""
    return '<script type="application/ld+json">' + json.dumps(record) + "</script>"


SPECS = """<h1 data-ftid="page-title">Toyota Camry, 2025</h1>
<table data-ftid="bulletin-specifications">
<tr><th data-ftid="property">Двигатель</th>
<td data-ftid="value">бензин, 2.0 л, гибрид</td></tr>
<tr><th data-ftid="property">Мощность</th>
<td data-ftid="value">152 л.с., <button>налог</button></td></tr>
<tr><th data-ftid="property">Коробка передач</th><td data-ftid="value">вариатор</td></tr>
<tr><th data-ftid="property">Цвет</th><td data-ftid="value">черный</td></tr>
<tr><th data-ftid="property">Владельцы</th><td data-ftid="value">1</td></tr>
</table>
<div data-ftid="bulletin-description"><span data-ftid="value">Сервисная история.
+7 (999) 123-45-67 test@example.org</span></div>
<div data-ftid="bull-page_bull-gallery_thumbnails">
<a href="https://s12.auto.drom.ru/photo/v2/example/gen1200.jpg">Фото</a></div>"""


SEARCH_SPECS = f'''<a href="/toyota/camry/">Camry</a><div data-ftid="bulls-list_bull">
<a data-ftid="bull_title" href="{URL}">Toyota Camry, 2025</a>
<div data-ftid="bull_subtitle">2.0 AT Black Edition</div>
<div data-ftid="component_inline-bull-description">2.0 л (152 л.с.),
гибрид, вариатор, передний, 8 912 км</div></div>'''
