"""Server-side price list. The price is copied into the order at creation and never changes after."""

from app.errors import InvalidRequest

CATALOG: dict[str, int] = {
    "course-mini": 2_500,
    "ebook-basic": 8_000,
    "ebook-pro": 9_000,
    "bundle-all": 15_000,
}


def price_of(sku: str) -> int:
    try:
        return CATALOG[sku]
    except KeyError:
        raise InvalidRequest(f"unknown sku {sku!r}", code="unknown_sku") from None
