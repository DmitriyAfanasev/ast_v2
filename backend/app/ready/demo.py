"""Воспроизводимый пример с синтетическими заявками, машинами и обложкой."""

import hashlib
import io
from datetime import datetime, timedelta
from decimal import Decimal

from PIL import Image, ImageDraw, ImageFont

from app.ready.demand import Event
from app.ready.models import Card, Profile, Snapshot, Source, Terms, fingerprint
from app.ready.selection import Page

MERCEDES = Profile(
    brand="Mercedes-Benz",
    model="S-Класс",
    generation="W223",
    modification="Long",
    colors=("чёрный",),
)
CITIES = MERCEDES.model_copy(update={"cities": ("москва", "санкт-петербург")})
BMW = Profile(brand="BMW", model="X6")
DEMO_TERMS = Terms(
    sources=["avito", "auto_ru", "drom"], vat=Decimal("0.22"), markup=Decimal("100000"), demo=True
)


def requests(now: datetime) -> list[Event]:
    """Включает как успешный запрос, так и заявки без результата."""
    return [
        Event(
            id=fingerprint(f"demo-{index}"),
            channel="mail" if index % 2 else "web",
            occurred=now,
            items=[profile],
            success=index % 2 == 0,
        )
        for index, profile in enumerate([MERCEDES, CITIES, BMW, MERCEDES, CITIES, MERCEDES])
    ]


def illustration() -> bytes:
    """Рисует тестовую схему для проверки размещения обложки в PDF."""
    image = Image.new("RGB", (1200, 680), "#e4e9ef")
    draw = ImageDraw.Draw(image)
    draw.ellipse((140, 440, 1080, 490), fill="#bac5d0")
    draw.polygon(
        [
            (100, 403),
            (130, 320),
            (315, 288),
            (439, 202),
            (735, 194),
            (898, 286),
            (1040, 310),
            (1100, 358),
            (1090, 423),
            (112, 423),
        ],
        fill="#202f40",
    )
    draw.polygon([(359, 282), (452, 217), (574, 215), (563, 282)], fill="#96acbe")
    draw.polygon([(592, 214), (730, 212), (845, 282), (583, 282)], fill="#aec3d1")
    draw.line((143, 324, 1036, 324), fill="#516374", width=4)
    draw.line((979, 332, 1070, 346), fill="#faf7e9", width=12)
    draw.line((139, 338, 205, 338), fill="#ee6a39", width=10)
    for x in (296, 912):
        for r, color in ((78, "#152332"), (51, "#b7c8d6"), (35, "#50647b"), (14, "#dbe1e6")):
            draw.ellipse((x - r, 402 - r, x + r, 402 + r), fill=color)
    draw.text(
        (600, 571),
        "DEMO   /   AST",
        anchor="mm",
        font=ImageFont.load_default(size=38),
        fill="#5b7086",
    )
    blob = io.BytesIO()
    image.save(blob, format="PNG")
    return blob.getvalue()


class DemoFeed:
    """Имитирует три площадки с пересечением VIN, продажей и изменением цены."""

    def __init__(self, now: datetime) -> None:
        """Привязывает все даты к часам запуска."""
        self.now = now
        self.image = illustration()
        self.digest = hashlib.sha256(self.image).hexdigest()

    def photo(self, digest: str) -> bytes:
        """Возвращает только демонстрационную обложку."""
        return self.image

    def card(
        self,
        identifier: str,
        price: int,
        city: str,
        **values: object,
    ) -> Card:
        """Создаёт разрешённую карточку без контактов."""
        base = dict(
            external_id=identifier,
            brand="Mercedes-Benz",
            model="S-Класс",
            generation="W223",
            modification="Long",
            trim="Premium",
            city=city,
            price=price,
            url=f"https://example.org/cars/{identifier}",
            country="RU",
            currency="RUB",
            seller="Демо",
            color="чёрный",
            interior="бежевый",
            year=self.now.year,
            observed=self.now - timedelta(minutes=15),
            published=self.now - timedelta(days=5),
            mileage=50,
            vehicle_key=identifier,
            vat="included",
            price_type="full",
            cleared=True,
            damaged=False,
            in_stock=True,
            status="active",
            drive="полный",
            transmission="автомат",
            fuel_type="diesel",
            engine_volume_cm3=2993,
            power_hp=330,
            photo_sha256=self.digest,
            cover_verified=True,
            equipment=[
                "Климат-контроль",
                "Камера заднего вида",
                "Подогрев сидений",
                "Круиз-контроль",
                "Панорамная крыша",
                "Датчик дождя",
                "Обогрев руля",
            ],
        )
        return Card.model_validate({**base, **values})

    async def read(
        self,
        source: Source,
        profile: Profile,
        city: str,
    ) -> Page:
        """Возвращает два снимка для проверки порядка и резерва."""
        moscow = "Москва"
        spb = "Санкт-Петербург"
        vin = "WDD22300000000001"
        cars = {
            "avito": [
                self.card("A1", 10_000_000, moscow, vin=vin),
                self.card("A2", 8_000_000, moscow),
                self.card("A3", 9_000_000, "Казань"),
                self.card("A4", 6_000_000, moscow, generation="W222"),
            ],
            "auto_ru": [
                self.card("R1", 10_100_000, moscow, vin=vin),
                self.card("R2", 8_500_000, spb, vat="excluded"),
                self.card("R3", 7_000_000, moscow),
                self.card("R4", 6_500_000, spb, mileage=None),
            ],
            "drom": [
                self.card("D1", 10_500_000, spb),
                self.card("D2", 6_000_000, moscow, photo_sha256=None),
                self.card(
                    "D3",
                    7_000_000,
                    moscow,
                    brand="BMW",
                    model="X6",
                    generation="G06",
                    modification=None,
                    fuel_type="petrol",
                    power_hp=381,
                ),
            ],
        }[source]
        cars = [
            c
            for c in cars
            if c.family == profile.family and (not city or c.city and c.city.lower() == city)
        ]
        checks = []
        for c in cars:
            fresh = c.model_copy(update={"observed": self.now - timedelta(minutes=3)})
            if c.external_id == "A2":
                fresh.price = Decimal("12000000")
            if c.external_id == "R3":
                fresh.status = "sold"
            checks.append(fresh)
        return Page(source, city, "ok" if cars else "empty", Snapshot(results=cars, checks=checks))
