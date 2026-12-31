"""Проверенная галерея для коммерческого предложения."""

from collections.abc import Iterable

from app.domain.photo_colors import PaintFinish


class ReviewedPhotos(list[bytes | None]):
    """Выбранные фотографии с необязательными оценками цвета из галереи объявления.

    :ivar body_color: Цвет кузова.
    :ivar verified_body_color: Подтверждённый цвет кузова.
    :ivar finish: Характер покрытия кузова.
    :ivar interior_color: Цвет салона.
    :ivar verified_interior_color: Подтверждённый цвет салона.
    :ivar catalog_interior_color: Цвет салона по каталогу.
    :ivar diagnostics: Накопленные результаты и причины отсева.
    """

    def __init__(
        self,
        images: Iterable[bytes | None],
        *,
        body_color: str | None = None,
        verified_body_color: str | None = None,
        finish: PaintFinish = PaintFinish(),
        interior_color: str | None = None,
        verified_interior_color: str | None = None,
        diagnostics: dict[str, int] | None = None,
    ) -> None:
        """Создаёт список фото и сохраняет необязательные оценки.

        :param images: Снимки в порядке обработки.
        :param body_color: Цвет кузова.
        :param verified_body_color: Подтверждённый цвет кузова.
        :param finish: Характер покрытия кузова.
        :param interior_color: Цвет салона.
        :param verified_interior_color: Подтверждённый цвет салона.
        :param diagnostics: Накопленные результаты и причины отсева.
        """
        super().__init__(images)
        self.body_color = body_color
        self.verified_body_color = verified_body_color
        self.finish = finish
        self.interior_color = interior_color
        self.verified_interior_color = verified_interior_color
        self.catalog_interior_color: str | None = None
        self.diagnostics = diagnostics or {}
