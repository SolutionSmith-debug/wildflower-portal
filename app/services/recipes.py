"""Recipes, ingredient prices and packaging. Private to the office: stores never see any of it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app import audit, clock, db, money
from app.actors import Actor, NotFound, Problem, require
from app.services import costing, measure

MOST_LINES = 40


@dataclass(frozen=True)
class Used:
    """One ingredient in a recipe, as it was typed."""

    ingredient: str
    amount: str
    unit: str
    note: str = ""


@dataclass(frozen=True)
class Draft:
    name: str
    flavor_id: int | None
    pounds: str
    labor_cents: int
    note: str
    lines: list[Used]


# ---- ingredients


def ingredients(conn: db.Conn, actor: Actor) -> list[db.Row]:
    require(actor, "manage")
    return db.rows(
        conn, "SELECT i.*, (SELECT COUNT(DISTINCT recipe_id) FROM recipe_lines"
        " WHERE ingredient_id = i.id) used FROM ingredients i ORDER BY i.name",
    )  # fmt: skip


def named(conn: db.Conn, actor: Actor, name: str) -> int:
    """The ingredient with this name. A new name becomes a new ingredient with no price yet."""
    require(actor, "manage")
    name = " ".join(name.split())[:60]
    if not name:
        raise Problem("Give the ingredient a name.")
    row = db.one(conn, "SELECT id FROM ingredients WHERE name = ?", name)
    if row:
        return int(row["id"])
    with db.tx(conn):
        ingredient_id = db.insert(conn, "ingredients", name=name)
        audit.write(conn, actor, "added", "ingredient", ingredient_id, f"{name} added")
    return ingredient_id


def set_price(
    conn: db.Conn, actor: Actor, ingredient_id: int, cents: int, amount: str, unit: str,
    on: date | None,
) -> None:  # fmt: skip
    """What a pack costs now. `on` is the day someone saw that price, if anyone has."""
    require(actor, "manage")
    size, unit = measure.tidy(measure.number(amount, "The pack size")), measure.unit(unit)
    if cents <= 0:
        raise Problem("The price has to be more than nothing.")
    with db.tx(conn):
        old = db.one(conn, "SELECT * FROM ingredients WHERE id = ?", ingredient_id)
        if not old:
            raise NotFound
        db.update(
            conn, "ingredients", ingredient_id, pack_cents=cents, pack_amount=size,
            pack_unit=unit, priced_on=on.isoformat() if on else None,
        )  # fmt: skip
        if (old["pack_cents"], old["pack_amount"], old["pack_unit"]) != (cents, size, unit):
            audit.write(
                conn, actor, "priced", "ingredient", ingredient_id,
                f"{old['name']} is now {money.show(cents)} for {size} {unit}",
                before=[old["pack_cents"], old["pack_amount"], old["pack_unit"]],
                after=[cents, size, unit],
            )  # fmt: skip


def change_ingredient(
    conn: db.Conn, actor: Actor, ingredient_id: int, name: str, cup_grams: str
) -> None:
    require(actor, "manage")
    name = " ".join(name.split())[:60]
    weight = measure.tidy(measure.number(cup_grams, "The weight of a cup")) if cup_grams else ""
    with db.tx(conn):
        if not db.one(conn, "SELECT 1 FROM ingredients WHERE id = ?", ingredient_id):
            raise NotFound
        taken = db.one(
            conn, "SELECT 1 FROM ingredients WHERE name = ? AND id != ?", name, ingredient_id
        )
        if not name or taken:
            raise Problem("Give the ingredient a name that isn’t taken.")
        db.update(conn, "ingredients", ingredient_id, name=name, cup_grams=weight)


def remove_ingredient(conn: db.Conn, actor: Actor, ingredient_id: int) -> None:
    require(actor, "manage")
    with db.tx(conn):
        row = db.one(conn, "SELECT name FROM ingredients WHERE id = ?", ingredient_id)
        if not row:
            raise NotFound
        if db.one(conn, "SELECT 1 FROM recipe_lines WHERE ingredient_id = ?", ingredient_id):
            raise Problem(f"{row['name']} is in a recipe. Take it out of there first.")
        conn.execute(
            "UPDATE receipt_lines SET ingredient_id = NULL WHERE ingredient_id = ?",
            (ingredient_id,),
        )
        conn.execute("DELETE FROM ingredients WHERE id = ?", (ingredient_id,))
        audit.write(conn, actor, "removed", "ingredient", ingredient_id, f"{row['name']} removed")


# ---- recipes


def listing(conn: db.Conn, actor: Actor) -> list[tuple[db.Row, costing.Cost]]:
    require(actor, "manage")
    return [
        (row, costing.cost(conn, actor, row["id"]))
        for row in db.rows(conn, "SELECT * FROM recipes ORDER BY name")
    ]


def save(conn: db.Conn, actor: Actor, draft: Draft, recipe_id: int | None = None) -> int:
    require(actor, "manage")
    name = " ".join(draft.name.split())[:80]
    pounds = measure.tidy(measure.number(draft.pounds, "What a batch makes"))
    if not draft.lines or len(draft.lines) > MOST_LINES:
        raise Problem(f"A recipe needs 1 to {MOST_LINES} ingredients.")
    with db.tx(conn):
        taken = db.one(
            conn, "SELECT 1 FROM recipes WHERE name = ? AND id != ?", name, recipe_id or 0
        )
        if not name or taken:
            raise Problem("Give the recipe a name that isn’t taken.")
        if draft.flavor_id and not db.one(
            conn, "SELECT 1 FROM flavors WHERE id = ?", draft.flavor_id
        ):
            raise NotFound
        fields = {
            "name": name, "flavor_id": draft.flavor_id, "makes_pounds": pounds,
            "labor_cents": draft.labor_cents, "note": draft.note.strip()[:2000],
        }  # fmt: skip
        if recipe_id:
            costing.recipe(conn, actor, recipe_id)
            db.update(conn, "recipes", recipe_id, **fields)
            conn.execute("DELETE FROM recipe_lines WHERE recipe_id = ?", (recipe_id,))
            word = "changed"
        else:
            recipe_id, word = db.insert(conn, "recipes", **fields), "added"
        for line in draft.lines:
            _add_line(conn, actor, recipe_id, line)
        audit.write(
            conn, actor, word, "recipe", recipe_id, f"Recipe for {name} {word}",
            makes_pounds=pounds, labor=draft.labor_cents,
            lines=[[line.ingredient, line.amount, line.unit] for line in draft.lines],
        )  # fmt: skip
    return recipe_id


def _add_line(conn: db.Conn, actor: Actor, recipe_id: int, line: Used) -> None:
    db.insert(
        conn, "recipe_lines", recipe_id=recipe_id,
        ingredient_id=named(conn, actor, line.ingredient),
        amount=measure.tidy(measure.number(line.amount, f"{line.ingredient}: the amount")),
        unit=measure.unit(line.unit), note=line.note.strip()[:60],
    )  # fmt: skip


def remove(conn: db.Conn, actor: Actor, recipe_id: int) -> None:
    name = costing.recipe(conn, actor, recipe_id)["name"]
    with db.tx(conn):
        conn.execute("DELETE FROM recipe_lines WHERE recipe_id = ?", (recipe_id,))
        conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))
        audit.write(conn, actor, "removed", "recipe", recipe_id, f"Recipe for {name} removed")


# ---- packaging


def packaging(conn: db.Conn, actor: Actor) -> list[db.Row]:
    require(actor, "manage")
    return db.rows(
        conn, "SELECT s.*, p.bag_cents, p.label_cents, p.box_cents FROM sizes s"
        " LEFT JOIN packaging p ON p.size_id = s.id ORDER BY s.sort, s.id",
    )  # fmt: skip


def set_packaging(
    conn: db.Conn, actor: Actor, size_id: int, bag: int, labels: int, box: int
) -> None:
    require(actor, "manage")
    with db.tx(conn):
        size = db.one(conn, "SELECT name FROM sizes WHERE id = ?", size_id)
        if not size:
            raise NotFound
        old = db.one(conn, "SELECT * FROM packaging WHERE size_id = ?", size_id)
        if old and (old["bag_cents"], old["label_cents"], old["box_cents"]) == (bag, labels, box):
            return
        conn.execute("DELETE FROM packaging WHERE size_id = ?", (size_id,))
        db.insert(
            conn, "packaging", size_id=size_id, bag_cents=bag, label_cents=labels, box_cents=box
        )
        audit.write(
            conn, actor, "priced", "packaging", size_id, f"Packaging changed for {size['name']}",
            bag=bag, labels=labels, box=box,
        )  # fmt: skip


# ---- loading a kitchen file


def load(conn: db.Conn, actor: Actor, plan: dict[str, Any]) -> str:
    """Load recipes kept in a file, all of them or none. Only while there are no recipes."""
    require(actor, "manage")
    if db.one(conn, "SELECT 1 FROM recipes"):
        raise Problem("There are recipes here already. Change them on screen instead.")
    flavors = {row["code"]: row["id"] for row in db.rows(conn, "SELECT id, code FROM flavors")}
    sizes = {row["code"]: row["id"] for row in db.rows(conn, "SELECT id, code FROM sizes")}
    on = date.fromisoformat(plan["priced_on"]) if plan.get("priced_on") else None
    if on and on > clock.today():
        raise Problem("The prices can’t be from a day that hasn’t come yet.")
    with db.tx(conn):
        for item in plan["ingredients"]:
            ingredient_id = named(conn, actor, item["name"])
            change_ingredient(conn, actor, ingredient_id, item["name"], item.get("cup_grams", ""))
            if item.get("price"):
                cents = money.parse(item["price"])
                set_price(conn, actor, ingredient_id, cents, item["amount"], item["unit"], on)
        for code, item in plan.get("packaging", {}).items():
            parts = [money.parse(item[part]) for part in ("bag", "labels", "box")]
            set_packaging(conn, actor, sizes[code], *parts)
        for item in plan["recipes"]:
            draft = Draft(
                item["name"], flavors[item["flavor"]] if item.get("flavor") else None,
                item["pounds"], money.parse(item.get("labor", "0")), item.get("note", ""),
                [Used(*line) for line in item["lines"]],
            )  # fmt: skip
            save(conn, actor, draft)
    return f"{len(plan['recipes'])} recipes and {len(plan['ingredients'])} ingredients"


def unit_change(old: db.Row, cents: int, amount: Decimal, unit: str) -> Decimal | None:
    """How much dearer a new price is, as a percent. None when the two can't be compared."""
    if old["pack_cents"] is None:
        return None
    cup = Decimal(old["cup_grams"]) if old["cup_grams"] else None
    used = measure.packs(amount, unit, Decimal(old["pack_amount"]), old["pack_unit"], cup)
    return None if not used else (cents / (used * old["pack_cents"]) - 1) * 100
