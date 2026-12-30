import json


class SuitablePhotosReviewer:
    """Считает все переданные снимки подходящими для обложки."""

    async def run(self, messages: list[dict[str, str]], images: list[bytes]) -> str:
        """Возвращает уверенную оценку без надписей и областей для ретуши."""
        return json.dumps(
            {
                "photos": [
                    {
                        "index": i,
                        "cover": True,
                        "text_overlay": "none",
                        "cover_certain": True,
                        "uncertain": False,
                        "regions": [],
                    }
                    for i in range(len(images))
                ]
            },
        )
