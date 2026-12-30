from io import BytesIO

from PIL import Image


def sample_photo() -> bytes:
    """Создаёт одноцветный JPEG для проверки обработки изображений."""
    image = BytesIO()
    Image.new("RGB", (40, 40), "red").save(image, "JPEG")
    return image.getvalue()
