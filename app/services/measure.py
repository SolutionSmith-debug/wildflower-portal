"""Kitchen amounts: pounds, cups and pieces, and how many packs an amount uses up."""

from __future__ import annotations

import re
from decimal import Decimal

from app.actors import Problem

WEIGHT = {
    "g": Decimal(1),
    "kg": Decimal(1000),
    "oz": Decimal("28.349523125"),
    "lb": Decimal("453.59237"),
}
VOLUME = {  # in cups
    "tsp": Decimal(1) / 48,
    "tbsp": Decimal(1) / 16,
    "fl oz": Decimal(1) / 8,
    "cup": Decimal(1),
    "pt": Decimal(2),
    "qt": Decimal(4),
    "gal": Decimal(16),
    "ml": Decimal(1) / Decimal("236.5882365"),
    "L": Decimal(1000) / Decimal("236.5882365"),
}
UNITS = (*WEIGHT, *VOLUME, "each")
_NUMBER = re.compile(
    r"(?:(\d{1,7}(?:\.\d{1,6})?|\.\d{1,6})|(?:(\d{1,4}) )?(\d{1,3})/(\d{1,3}))", re.ASCII
)


def number(text: str, what: str = "The amount") -> Decimal:
    """A positive number, written like 2, 1.5, 1/2 or 1 1/2."""
    found = _NUMBER.fullmatch(text.strip().replace(",", ""))
    if found and found[1]:
        value = Decimal(found[1])
    elif found and int(found[4]):
        value = Decimal(found[2] or 0) + Decimal(found[3]) / Decimal(found[4])
    else:
        value = Decimal(0)
    if value <= 0:
        raise Problem(f"{what} has to be a number, such as 1.5 or 1/2.")
    return value


def tidy(value: Decimal) -> str:
    """Six decimals at most, with no zeros left hanging."""
    return f"{value.quantize(Decimal('0.000001')).normalize():f}"


def unit(text: str) -> str:
    if text not in UNITS:
        raise Problem("Pick a unit from the list.")
    return text


def _grams(amount: Decimal, unit: str, cup_grams: Decimal | None) -> Decimal | None:
    if unit in WEIGHT:
        return amount * WEIGHT[unit]
    if unit in VOLUME and cup_grams:
        return amount * VOLUME[unit] * cup_grams
    return None


def packs(
    amount: Decimal, unit: str, pack_amount: Decimal, pack_unit: str, cup_grams: Decimal | None
) -> Decimal | None:
    """How many packs this uses. None when a weight and a volume can't be compared."""
    for same in (WEIGHT, VOLUME, {"each": Decimal(1)}):
        if unit in same and pack_unit in same:
            return amount * same[unit] / (pack_amount * same[pack_unit])
    used, whole = _grams(amount, unit, cup_grams), _grams(pack_amount, pack_unit, cup_grams)
    return used / whole if used is not None and whole else None
