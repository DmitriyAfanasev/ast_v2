from typing import Any


def merge_listing_data(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    """A search summary must not erase previously fetched detail characteristics."""
    result = dict(existing)
    for key, value in incoming.items():
        if key in {"extra", "provenance", "originals"}:
            previous = dict(existing.get(key) or {})
            previous.update(value or {})
            if key == "extra":
                attrs = dict((existing.get("extra") or {}).get("attributes") or {})
                attrs.update((value or {}).get("attributes") or {})
                if attrs:
                    previous["attributes"] = attrs
            result[key] = previous
        elif (
            key == "photos"
            and (existing.get("extra") or {}).get("details_fetched_at")
            and not (incoming.get("extra") or {}).get("details_fetched_at")
        ):
            result[key] = existing.get("photos") or value
        elif value is not None and value != "" and value != []:
            result[key] = value
        elif key not in result:
            result[key] = value
    return result
