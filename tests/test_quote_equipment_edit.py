"""Проверки изменения оснащения без повторного получения объявления."""

import re
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pymupdf
import pytest
from app.accounts.models import SessionUser
from app.api.dependencies import current_user
from app.api.main import app
from app.documents.edit_equipment import EquipmentEditError, edit_equipment, read_equipment
from app.documents.offer import render_offer
from app.documents.pdf import COMPANY_DETAILS
from app.domain.offer_calculation import VatStatus
from app.domain.schemas import CarListing
from app.infra.files import LocalFiles
from app.offers.models import OfferCandidate
from app.quotes.models import EquipmentVersionConflict, QuoteBranding, Status
from app.quotes.ports import Files
from app.quotes.user_ports import UserQuotes
from support.pdf import sample_photo
from support.quotes import MemoryQuotes


def original_pdf(
    equipment: tuple[str, ...] = ("Старая опция",),
    *,
    include_company_details: bool = False,
    branding: QuoteBranding = QuoteBranding.AST,
) -> bytes:
    """Создаёт готовое КП с указанным оснащением."""
    listing = CarListing(
        source="test",
        external_id="1",
        brand="BMW",
        model="X5",
        price=100,
        currency="RUB",
        country="RU",
        equipment=list(equipment),
    )
    return render_offer(
        OfferCandidate(listing, VatStatus.INCLUDED, Decimal(0)),
        Decimal(120),
        [sample_photo()],
        branding=branding,
        include_company_details=include_company_details,
    )


def test_company_details_preserved_when_editing_equipment() -> None:
    """Проверяет формат страниц и сохранение читаемых реквизитов при изменении оснащения."""
    original = original_pdf(include_company_details=True)
    assert read_equipment(original)[0] == ["Старая опция"]
    updated = edit_equipment(original, ["Камера"])
    assert read_equipment(updated)[0] == ["Камера"]
    with (
        pymupdf.open(stream=original_pdf(), filetype="pdf") as plain,
        pymupdf.open(stream=original, filetype="pdf") as before,
        pymupdf.open(stream=updated, filetype="pdf") as after,
        pymupdf.open(COMPANY_DETAILS) as details,
    ):
        assert len(plain) == len(details) == 1
        assert len(before) == len(after) == 2
        assert before[0].get_pixmap().digest == plain[0].get_pixmap().digest
        assert "Камера" in after[0].get_text()
        assert after[1].rect == after[0].rect
        # Счета должны копироваться целиком и оставаться в разделе своего банка.
        text = after[1].get_text()
        alfa, sber = text.split("ПОВОЛЖСКИЙ БАНК ПАО СБЕРБАНК")
        assert "АО «АЛЬФА-БАНК»" in alfa and "042202824" in alfa
        assert re.findall(r"\b\d{20}\b", alfa) == [
            "40702810929180015803",
            "30101810200000000824",
        ]
        assert "043601607" in sber
        assert re.findall(r"\b\d{20}\b", sber) == [
            "40702810854400074955",
            "30101810200000000607",
        ]
        slide = before[1].get_pixmap()
        assert slide.digest == after[1].get_pixmap().digest == details[0].get_pixmap().digest
        # Над текстом шапка должна занимать всю ширину без боковых полос.
        header = slide.pixel(slide.width // 2, 5)
        assert slide.pixel(0, 5) == slide.pixel(slide.width - 1, 5) == header


def test_anonymous_pdf_never_includes_company_details() -> None:
    """Защищает обезличенный PDF даже при передаче противоречивых настроек."""
    content = original_pdf(include_company_details=True, branding=QuoteBranding.ANONYMOUS)
    with pymupdf.open(stream=content, filetype="pdf") as document:
        assert len(document) == 1


def test_unknown_second_page_is_not_editable() -> None:
    """Сохраняет запрет редактирования произвольных многостраничных документов."""
    with pymupdf.open(stream=original_pdf(), filetype="pdf") as document:
        document.new_page()
        content = document.tobytes()
    with pytest.raises(EquipmentEditError):
        read_equipment(content)
    with pytest.raises(EquipmentEditError):
        edit_equipment(content, [])


def test_wrapped_equipment_counts_as_one_option() -> None:
    """Считает длинную опцию с переносом один раз и сохраняет порядок колонок."""
    options = (
        "Подогрев передних и задних сидений с регулировкой",
        "Камера",
        "Диски",
        "Музыка",
        "Люк",
    )
    assert read_equipment(original_pdf(options))[0] == list(options)


def test_edit_preserves_other_text_and_replaces_equipment() -> None:
    """Убирает старую опцию из PDF, сохраняя автомобиль, цену и новые строки."""
    original = original_pdf()
    options = ["Панорамная крыша", "Камера кругового обзора"]
    assert read_equipment(original)[0] == ["Старая опция"]
    updated = edit_equipment(original, options)
    assert read_equipment(updated)[0] == options
    with pymupdf.open(stream=updated, filetype="pdf") as pdf:
        text = pdf[0].get_text()
    assert "BMW X5" in text and "120 ₽" in text
    assert "Старая опция" not in text
    assert all(option in text for option in options)
    assert read_equipment(edit_equipment(updated, []))[0] == []


@pytest.mark.asyncio
async def test_files_keep_original_on_overflow_and_reject_stale_version(tmp_path) -> None:
    """Не портит исходный PDF при переполнении и не затирает чужую правку."""
    files = LocalFiles(str(tmp_path))
    key = await files.save(uuid4(), 1, original_pdf())
    content = await files.read(key)
    _, version = read_equipment(content)
    with pytest.raises(EquipmentEditError):
        await files.replace_equipment(key, ["Очень длинная опция " * 20] * 16, version)
    assert await files.read(key) == content
    await files.replace_equipment(key, ["Камера"], version)
    with pytest.raises(EquipmentVersionConflict):
        await files.replace_equipment(key, ["Другая опция"], version)
    assert read_equipment(await files.read(key))[0] == ["Камера"]


@pytest.mark.asyncio
async def test_equipment_api_requires_owner_and_updates_same_pdf(
    tmp_path,
    dishka_overrides,
) -> None:
    """Проверяет доступ владельца, проверку версии и сохранение по прежней ссылке."""
    repo = MemoryQuotes()
    files = LocalFiles(str(tmp_path))
    quote = await repo.create("url", "drom")
    key = await files.save(quote.id, 1, original_pdf())
    repo.item = replace(quote, status=Status.READY, result_key=key)
    dishka_overrides({UserQuotes: repo, Files: files})

    async def authenticated():
        """Возвращает сессию для проверки HTTP-маршрутов."""
        return {"id": uuid4(), "email": "test@example.com", "roles": [], "permissions": []}

    app.dependency_overrides[current_user] = authenticated
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            path = f"/api/quotes/{quote.id}"
            assert (await client.get(f"/api/quotes/{uuid4()}/equipment")).status_code == 404
            response = await client.get(f"{path}/equipment")
            assert response.status_code == 200
            body = {**response.json(), "equipment": ["Камера"]}
            assert (await client.put(f"{path}/equipment", json=body)).status_code == 200
            assert (await client.put(f"{path}/equipment", json=body)).status_code == 409
            result = await client.get(f"{path}/pdf")
            assert result.status_code == 200
            assert read_equipment(result.content)[0] == ["Камера"]
    finally:
        app.dependency_overrides.pop(current_user, None)


@pytest.mark.asyncio
async def test_equipment_warnings_follow_the_pdf(
    tmp_path: Path,
    dishka_overrides: Callable[[dict[type, object]], None],
) -> None:
    """Показывает предупреждение для пустого PDF и снимает его после заполнения."""
    data = MemoryQuotes()
    files = LocalFiles(str(tmp_path))
    empty = await data.create("url", "drom")
    key = await files.save(empty.id, 1, original_pdf(()))
    filled = await data.create("url", "drom")
    filled_key = await files.save(filled.id, 1, original_pdf())
    unavailable = await data.create("url", "drom")
    unavailable_key = await files.save(unavailable.id, 1, b"%PDF-unsupported")
    queued = await data.create("url", "drom")
    repo = AsyncMock(spec=UserQuotes)
    repo.get_many_for_user.return_value = [
        replace(empty, status=Status.READY, result_key=key),
        replace(filled, status=Status.READY, result_key=filled_key),
        replace(unavailable, status=Status.READY, result_key=unavailable_key),
        queued,
    ]
    dishka_overrides({UserQuotes: repo, Files: files})
    user_id = uuid4()

    async def authenticated() -> SessionUser:
        """Возвращает сессию владельца проверяемых заявок."""
        return {"id": user_id, "email": "test@example.com", "roles": [], "permissions": []}

    app.dependency_overrides[current_user] = authenticated
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            ids = [empty.id, filled.id, unavailable.id, queued.id, uuid4()]
            params = [("ids", str(quote_id)) for quote_id in ids]
            path = "/api/quotes/equipment-warnings"
            response = await client.get(path, params=params)
            assert response.status_code == 200
            counts = {str(empty.id): 0, str(filled.id): 1}
            assert response.json() == {"missing_ids": [str(empty.id)], "counts": counts}
            repo.get_many_for_user.assert_awaited_once_with(user_id, ids)

            # Независимый процесс может заменить PDF по тому же ключу.
            assert await LocalFiles(str(tmp_path)).equipment_count(key) == 0
            _, version = read_equipment(await files.read(key))
            _, updated_version = await LocalFiles(str(tmp_path)).replace_equipment(
                key, ["Камера"], version,
            )
            assert (await client.get(path, params=params)).json() == {
                "missing_ids": [],
                "counts": {str(empty.id): 1, str(filled.id): 1},
            }

            await files.replace_equipment(key, [], updated_version)
            assert (await client.get(path, params=params)).json() == {
                "missing_ids": [str(empty.id)],
                "counts": counts,
            }
    finally:
        app.dependency_overrides.pop(current_user, None)


@pytest.mark.asyncio
async def test_count_survives_restart_and_ignores_stale_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При холодном старте не разбирает PDF, после внешней замены пересчитывает."""
    key = await LocalFiles(str(tmp_path)).save(uuid4(), 1, original_pdf())
    reader = LocalFiles(str(tmp_path))
    with monkeypatch.context() as patch:
        patch.setattr(
            "app.infra.files.read_equipment", lambda data: pytest.fail("Повторный разбор"),
        )
        assert await reader.equipment_count(key) == 1
    replacement = tmp_path / "replacement"
    replacement.write_bytes(original_pdf(()))
    replacement.replace(tmp_path / key)
    assert await reader.equipment_count(key) == 0
