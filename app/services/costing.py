"""What a batch, a bag and a case cost to make, and what's left after a sale.

Part-cents are kept until the very end. Only a number on its way to the screen is rounded.
A cost with something missing is never shown as if it were whole.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from app import db
from app.actors import Actor, NotFound, require
from app.services import measure


@dataclass(frozen=True)
class Line:
    ingredient_id: int
    name: str
    amount: Decimal
    unit: str
    note: str
    cents: Decimal | None
    missing: str  # what has to be filled in before this line has a cost
    checked: bool  # someone has confirmed the price


@dataclass(frozen=True)
class Cost:
    lines: list[Line]
    labor: int
    pounds: Decimal

    @property
    def missing(self) -> list[str]:
        return [f"{line.name} needs {line.missing}" for line in self.lines if line.missing]

    @property
    def unchecked(self) -> list[str]:
        return sorted({line.name for line in self.lines if not line.missing and not line.checked})

    @property
    def ingredients(self) -> Decimal:
        return sum((line.cents for line in self.lines if line.cents is not None), Decimal(0))

    @property
    def batch(self) -> Decimal | None:
        return None if self.missing or not self.lines else self.ingredients + self.labor

    @property
    def pound(self) -> Decimal | None:
        return None if self.batch is None else self.batch / self.pounds


@dataclass(frozen=True)
class Sale:
    """One price for a case, and what's left of it."""

    list_name: str
    cents: int
    keep: int
    percent: int


@dataclass(frozen=True)
class Size:
    id: int
    name: str
    units: int
    bag: Decimal
    case: Decimal
    packed: bool  # the bag, labels and box have been filled in
    batch_makes: int
    sales: list[Sale]


def cents(value: Decimal | int) -> int:
    return int(Decimal(value).quantize(Decimal(1), ROUND_HALF_UP))


def sale(list_name: str, price: int, cost: Decimal) -> Sale:
    keep = price - cost
    return Sale(list_name, price, cents(keep), cents(keep / price * 100))


def price_to_keep(cost: Decimal, percent: int) -> int:
    """The lowest price that leaves at least this share of it."""
    return int((cost / (1 - Decimal(percent) / 100)).quantize(Decimal(1), ROUND_CEILING))


def recipe(conn: db.Conn, actor: Actor, recipe_id: int) -> db.Row:
    require(actor, "manage")
    row = db.one(
        conn, "SELECT r.*, f.name flavor FROM recipes r LEFT JOIN flavors f ON f.id = r.flavor_id"
        " WHERE r.id = ?", recipe_id,
    )  # fmt: skip
    if not row:
        raise NotFound
    return row


def cost(conn: db.Conn, actor: Actor, recipe_id: int) -> Cost:
    row = recipe(conn, actor, recipe_id)
    lines = [
        _line(line)
        for line in db.rows(
            conn, "SELECT l.*, i.name, i.pack_cents, i.pack_amount, i.pack_unit, i.cup_grams,"
            " i.priced_on FROM recipe_lines l JOIN ingredients i ON i.id = l.ingredient_id"
            " WHERE l.recipe_id = ? ORDER BY l.id", recipe_id,
        )
    ]  # fmt: skip
    return Cost(lines, row["labor_cents"], Decimal(row["makes_pounds"]))


def _line(row: db.Row) -> Line:
    amount, price, missing = Decimal(row["amount"]), None, ""
    if row["pack_cents"] is None:
        missing = "a price"
    else:
        used = measure.packs(
            amount, row["unit"], Decimal(row["pack_amount"]), row["pack_unit"],
            Decimal(row["cup_grams"]) if row["cup_grams"] else None,
        )  # fmt: skip
        if used is None:
            each = "each" in (row["unit"], row["pack_unit"])
            missing = "the same unit here as on its price" if each else "the weight of a cup"
        else:
            price = used * row["pack_cents"]
    return Line(
        row["ingredient_id"], row["name"], amount, row["unit"], row["note"], price, missing,
        bool(row["priced_on"]),
    )  # fmt: skip


def sizes(conn: db.Conn, flavor_id: int | None, made: Cost) -> list[Size]:
    """Each size this flavor is sold in, or every size when the recipe has no flavor yet."""
    if made.pound is None:
        return []
    ounce, found = made.pound / 16, []
    for row in db.rows(
        conn, "SELECT s.*, p.size_id packed, COALESCE(bag_cents + label_cents, 0) wrap,"
        " COALESCE(box_cents, 0) box FROM sizes s LEFT JOIN packaging p ON p.size_id = s.id"
        " WHERE ? IS NULL OR s.id IN (SELECT size_id FROM products WHERE flavor_id = ? AND active)"
        " ORDER BY s.sort, s.id", flavor_id, flavor_id,
    ):  # fmt: skip
        units = row["units_per_case"]
        bag_ounces = Decimal(row["ounces_per_case"]) / units
        bag = ounce * bag_ounces + row["wrap"]
        case = bag * units + row["box"]
        sales = [
            sale(price["name"], price["cents"], case)
            for price in db.rows(
                conn, "SELECT l.name, p.cents FROM list_prices p JOIN price_lists l"
                " ON l.id = p.price_list_id WHERE p.size_id = ? ORDER BY l.is_default DESC, l.name",
                row["id"],
            )
        ]  # fmt: skip
        found.append(
            Size(row["id"], row["name"], units, bag, case, row["packed"] is not None,
                 int(made.pounds * 16 / bag_ounces), sales)
        )  # fmt: skip
    return found
