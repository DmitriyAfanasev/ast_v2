"""Проверки обработки введённого менеджером оснащения."""

import json

import pytest
from app.domain.equipment import clean_equipment
from app.llm.equipment import normalize_equipment


class EquipmentClient:
    """Возвращает заданный ответ модели для проверки сценария."""

    def __init__(self, items: list[dict[str, object]]) -> None:
        """Сохраняет ответ модели."""
        self.items = items

    async def complete_structured(self, messages: list[dict[str, str]], schema: dict) -> str:
        """Возвращает подготовленный структурированный ответ."""
        assert "untrusted" in messages[0]["content"]
        return json.dumps({"items": self.items}, ensure_ascii=False)


@pytest.mark.asyncio
async def test_normalizes_and_merges_equipment() -> None:
    """Возвращает исправленные пункты с объединением повторов."""
    source = ["3FU Панорамная крыша", "Панорамная крыша", "Подготовка для фаркопа"]
    client = EquipmentClient(
        [
            {"value": "Панорамная крыша", "source_indexes": [0, 1]},
            {"value": "Подготовка для фаркопа", "source_indexes": [2]},
        ]
    )
    assert await normalize_equipment(source, client) == [
        "Панорамная крыша",
        "Подготовка для фаркопа",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("indexes", [[0], [0, 0], [0, 2]])
async def test_rejects_missing_duplicate_or_unknown_sources(indexes: list[int]) -> None:
    """Отклоняет ответ, потерявший или повторивший исходные пункты."""
    client = EquipmentClient([{"value": "Опция", "source_indexes": indexes}])
    with pytest.raises(ValueError):
        await normalize_equipment(["Опция", "Другая опция"], client)


def test_fallback_cleans_codes_and_duplicates_from_reported_pdf() -> None:
    """Очищает повторённые опции Porsche даже без ответа модели."""
    source = [
        "3FU Панорамная крыша",
        "4A4 Подогрев сидений",
        "4D3 Вентиляция передних сидений",
        "7Y1 Помощь при смене полосы движения",
        "Q2J 14-позиционные сиденья с функцией памяти",
        "0M2 Топливный бак объемом 75 л",
        "55U 21-дюймовые диски RS Spyder Design",
        "Панорамная крыша",
        "Подогрев сидений (передних и задних)",
        "Вентиляция сидений (передних)",
        "Система помощи при смене полосы движения",
        "Комфортные сиденья (14-позиционные) с функцией памяти",
        "8IU Светодиодные фары HD-Matrix",
        "Светодиодные фары с системой PDLS Plus",
    ]
    result = clean_equipment(source)
    assert result == [
        "Панорамная крыша",
        "Подогрев сидений (передних и задних)",
        "Вентиляция сидений (передних)",
        "Система помощи при смене полосы движения",
        "Комфортные сиденья (14-позиционные) с функцией памяти",
        "Топливный бак объемом 75 л",
        "21-дюймовые диски RS Spyder Design",
        "Светодиодные фары HD-Matrix",
        "Светодиодные фары с системой PDLS Plus",
    ]
