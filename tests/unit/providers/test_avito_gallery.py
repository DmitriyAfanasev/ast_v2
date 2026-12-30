import logging
from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest
from app.core.config import Settings
from app.providers.avito import (
    AvitoBrowser,
    collect_gallery_photos,
)
from app.providers.avito_check.solver import AvitoCheck, CheckOutcome
from patchright.sync_api import Page
from pydantic import ValidationError
from support.avito import URL


@pytest.mark.parametrize("value", ["0", "6", "abc"])
def test_check_attempts_reject_invalid_settings(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    """Отклоняет неверный лимит до запуска браузера."""
    monkeypatch.setenv("AVITO_CHECK_ATTEMPTS", value)
    with pytest.raises(ValidationError, match="avito_check_attempts"):
        Settings()


def test_verification_button_blocks_access() -> None:
    """Кнопка проверки означает ограничение даже без текста блокировки."""
    page = MagicMock(spec=Page)
    frame = MagicMock()
    button = MagicMock()
    button.count.return_value = 1
    button.is_visible.return_value = True
    frame.get_by_text.return_value.first = button
    frame.locator.return_value.first.count.return_value = 0
    page.frames = [frame]
    page.title.return_value = ""
    page.locator.return_value.inner_text.return_value = ""

    check = AvitoCheck()
    assert check.is_check_required(page)
    assert check.is_access_restricted(page)


@pytest.mark.parametrize(
    ("outcomes", "success"),
    [
        ([CheckOutcome.PASSED], True),
        ([CheckOutcome.NEXT_PUZZLE, CheckOutcome.PASSED], True),
        ([CheckOutcome.NEXT_PUZZLE, CheckOutcome.NEXT_PUZZLE], False),
        ([CheckOutcome.STOP], False),
    ],
)
def test_check_attempts_per_listing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcomes: list[CheckOutcome],
    success: bool,
    tmp_path: Path,
) -> None:
    """Проверка завершается при успехе, отказе или исчерпании лимита из окружения."""
    monkeypatch.setenv("AVITO_CHECK_ATTEMPTS", "2")
    caplog.set_level(logging.INFO, logger="app.providers.avito_check.solver")
    attempt = MagicMock(side_effect=outcomes)
    monkeypatch.setattr(AvitoCheck, "try_puzzle_once", attempt)
    monkeypatch.setattr(AvitoCheck, "is_access_restricted", MagicMock(return_value=True))
    monkeypatch.setattr(AvitoCheck, "click_verification_button", MagicMock(return_value=True))
    wait = MagicMock(return_value=True)
    monkeypatch.setattr(AvitoCheck, "wait_for_puzzle", wait)
    monkeypatch.setattr(
        "app.providers.avito_check.solver.screenshot_path",
        lambda provider: tmp_path / f"{provider}.png",
    )
    browser = AvitoBrowser(Settings())
    page = MagicMock(spec=Page)
    page.screenshot.side_effect = OSError("Screenshot unavailable")
    assert browser.check_access(page) is success
    assert attempt.call_count == wait.call_count == len(outcomes)
    assert f"Попытка проверки Авито {len(outcomes)} из 2" in caplog.messages


def test_puzzle_distance_when_piece_extends_past_window() -> None:
    """Деталь у края окна не должна останавливать проверку из-за отрицательного crop."""
    image = np.full((201, 302, 3), 170, dtype=np.uint8)
    pattern = np.full((80, 80, 3), 170, dtype=np.uint8)
    cv2.rectangle(pattern, (15, 18), (43, 40), (20, 20, 20), 2)
    cv2.circle(pattern, (52, 55), 11, (40, 40, 40), 2)
    image[30:110, :80] = pattern
    image[30:110, 140:220] = pattern
    encoded, buffer = cv2.imencode(".png", image)
    assert encoded
    window, piece, frame = MagicMock(), MagicMock(), MagicMock()
    frame.locator.side_effect = [window, piece]
    window.first = window
    piece.first = piece
    window.count.return_value = piece.count.return_value = 1
    window.is_visible.return_value = True
    window.bounding_box.return_value = {"x": 10, "y": 10, "width": 302, "height": 201}
    piece.bounding_box.return_value = {"x": 6, "y": 40, "width": 80, "height": 80}
    window.screenshot.return_value = buffer.tobytes()
    page = MagicMock(spec=Page)
    page.frames = [frame]

    assert AvitoCheck().estimate_slider_distance(page) == pytest.approx(140, abs=2)


def test_gallery_starts_with_selected_slide() -> None:
    """В циклической галерее главным остаётся первый кадр, а не его левый сосед."""
    page = MagicMock(spec=Page)
    page.url = URL
    gallery = page.locator.return_value.first
    options, slides = MagicMock(), MagicMock()
    gallery.locator.side_effect = [slides, options]
    options.count.return_value = 4
    options.nth.return_value.get_attribute.return_value = "true"
    slides.evaluate_all.side_effect = [
        ["wheel", "front", "side"],
        ["front", "side", "rear"],
        ["side", "rear", "wheel"],
        ["rear", "wheel", "front"],
    ]
    urls: list[str] = []
    collect_gallery_photos(page, url=URL, urls=urls)
    assert urls == ["front", "side", "rear", "wheel"]


def test_gallery_removes_neighbor_after_video_is_selected() -> None:
    """Убирает обложку, которую удалось опознать лишь при открытии соседнего слайда."""
    page = MagicMock(spec=Page)
    page.url = URL
    options, slides = MagicMock(), MagicMock()
    page.locator.return_value.first.locator.side_effect = [slides, options]
    options.count.return_value = 3
    options.nth.return_value.get_attribute.return_value = "true"
    slides.evaluate_all.side_effect = [
        ["rear", "front", "poster"],
        ["front", {"poster": "poster"}, "rear"],
        ["poster", "rear", "front"],
    ]
    urls: list[str] = []
    videos: list[str] = []
    collect_gallery_photos(page, url=URL, urls=urls, video_urls=videos)
    assert urls == ["front", "rear"]
    assert videos == ["poster"]
