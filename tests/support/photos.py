from io import BytesIO

from PIL import Image


def photo(color: str) -> bytes:
    """Создаёт одноцветный JPEG для проверки обработки изображений."""
    result = BytesIO()
    Image.new("RGB", (100, 100), color).save(result, "JPEG", quality=95)
    return result.getvalue()


def rgb_pixel(image: Image.Image, point: tuple[int, int]) -> tuple[int, ...]:
    """Проверяет, что в контрольной точке снимка доступны три канала цвета."""
    pixel = image.getpixel(point)
    assert isinstance(pixel, tuple) and len(pixel) == 3
    return pixel
