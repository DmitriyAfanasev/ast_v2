#!/bin/sh
# Проверяет разбор сохранённых страниц без запросов к площадкам.
set -eu
cd "$(dirname "$0")/.."
MARKETPLACE_INTERVAL_SECONDS=0 uv run --locked pytest -q \
  tests/test_avito.py::test_visible_vehicle_facts \
  tests/test_avito_search.py::test_avito_search_filters_pages_and_isolates_links \
  tests/test_auto_ru.py::test_genuine_search_and_detail \
  tests/test_drom.py::test_provider_decodes_declared_charset_for_search_and_detail \
  tests/test_drom.py::test_empty_search_is_distinguished_from_unknown_or_broken_markup
