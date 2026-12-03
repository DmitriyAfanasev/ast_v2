"""Search marketplace listings for a vehicle described in an email."""

import argparse
import asyncio
import json
import logging
import sys
from decimal import Decimal
from pathlib import Path

from app.core.config import get_settings
from app.domain.listing_data import merge_listing_data
from app.domain.schemas import CarListing, CarSearchFilters
from app.domain.taxonomy import color_alternatives
from app.llm.leasing import extract_request, leasing_client
from app.providers.registry import get_provider
from app.services.leasing_selection import apply_new_car_mileage_limit, score_listing
from app.services.leasing_workflow import prioritize_search_results

log = logging.getLogger(__name__)


async def search_email(text: str) -> dict:
    settings = get_settings()
    filters = apply_new_car_mileage_limit(await extract_request(text, leasing_client(settings)))
    search_filters = CarSearchFilters(
        brand=filters.brand, model=filters.model,
        vehicle_condition=None if filters.vehicle_condition == "new" else filters.vehicle_condition,
        year_from=filters.year_from, year_to=filters.year_to, countries=["RU"],
        sort_by_price=True, limit=100, search_colors=color_alternatives(filters.color),
    )

    async def search_provider(name: str) -> tuple[str, list[tuple[CarListing, Decimal]]]:
        provider = get_provider(name)
        found = await asyncio.wait_for(provider.search(search_filters), timeout=130)
        semaphore = asyncio.Semaphore(3)

        async def detail(listing: CarListing) -> tuple[CarListing, Decimal] | None:
            try:
                async with semaphore:
                    full = await asyncio.wait_for(provider.get_listing(listing.external_id), timeout=45)
                if (full.source, full.external_id) != (listing.source, listing.external_id):
                    return None
                merged = CarListing.model_validate(merge_listing_data(
                    listing.model_dump(mode="json"), full.model_dump(mode="json")
                ))
                score = score_listing(merged, filters)
                return (merged, score) if score is not None else None
            except Exception as exc:
                log.warning("Не удалось проверить %s/%s: %s", name, listing.external_id, exc)
                return None

        ordered = prioritize_search_results(found, filters)[:30]
        results = await asyncio.gather(*(detail(item) for item in ordered))
        return name, [item for item in results if item is not None]

    names = ("auto_ru", "drom")
    results = await asyncio.gather(*(search_provider(name) for name in names), return_exceptions=True)
    failures = {name: str(result) for name, result in zip(names, results, strict=True)
                if isinstance(result, BaseException)}
    matches = [item for result in results if isinstance(result, tuple) for item in result[1]]
    matches.sort(key=lambda item: (-item[1], item[0].price, item[0].source, item[0].external_id))
    return {
        "filters": filters.model_dump(mode="json", exclude_none=True),
        "errors": failures,
        "matches": [{"score": str(score), **listing.model_dump(mode="json")}
                    for listing, score in matches],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Поиск автомобилей по тексту письма")
    parser.add_argument("file", nargs="?", help="UTF-8 файл с письмом; без файла читать stdin")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    result = asyncio.run(search_email(text))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["errors"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
