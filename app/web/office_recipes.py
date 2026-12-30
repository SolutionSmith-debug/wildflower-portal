"""Recipes, what they cost, and the receipts that keep ingredient prices up to date."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from starlette.datastructures import FormData

from app import clock, db, money
from app.actors import Actor, Problem, require
from app.services import costing, measure, receipts, recipes
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep

router = APIRouter(prefix="/office")
MOST_BATCHES = 50


def _upload(form: FormData, most: int) -> bytes:
    upload = form.get("file")
    return b"" if upload is None or isinstance(upload, str) else upload.file.read(most + 1)


def _id(form: FormData, name: str) -> int | None:
    value = core.text(form, name)
    return int(value) if value.isascii() and value.isdigit() and len(value) < 12 else None


# ---- recipes


@router.get("/recipes")
def listing(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/recipes.html", tab="recipes", view="recipes",
        found=recipes.listing(conn, actor),
    )  # fmt: skip


@router.post("/recipes/load")
def load(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    require(actor, "manage")
    try:
        words = recipes.load(conn, actor, json.loads(_upload(form, 1024 * 1024)))
    except (KeyError, TypeError, AttributeError, ValueError) as error:
        if isinstance(error, Problem):
            raise
        raise Problem("That isn’t a recipe file, or something in it isn’t right.") from error
    return core.go("/office/recipes", f"Loaded {words}.")


def _form_page(
    request: Request, conn: db.Conn, actor: Actor, draft: dict[str, object],
    recipe_id: int | None, problem: str = "",
) -> Response:  # fmt: skip
    return core.page(
        request, "office/recipe_form.html", 422 if problem else 200, tab="recipes", draft=draft,
        recipe_id=recipe_id, problem=problem, units=measure.UNITS,
        known=recipes.ingredients(conn, actor), most=recipes.MOST_LINES,
        flavors=db.rows(conn, "SELECT id, name FROM flavors WHERE active ORDER BY sort, name"),
    )  # fmt: skip


@router.get("/recipes/new")
def new(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    require(actor, "manage")
    return _form_page(request, conn, actor, {"labor": "0.00", "lines": []}, None)


@router.get("/recipes/{recipe_id}/edit")
def edit(request: Request, conn: ConnDep, actor: OfficeDep, recipe_id: int) -> Response:
    row = costing.recipe(conn, actor, recipe_id)
    draft: dict[str, object] = {
        "name": row["name"], "flavor": row["flavor_id"], "pounds": row["makes_pounds"],
        "labor": money.plain(row["labor_cents"]), "note": row["note"],
        "lines": [
            recipes.Used(line.name, measure.tidy(line.amount), line.unit, line.note)
            for line in costing.cost(conn, actor, recipe_id).lines
        ],
    }  # fmt: skip
    return _form_page(request, conn, actor, draft, recipe_id)


def _save(
    request: Request, conn: db.Conn, actor: Actor, form: FormData, recipe_id: int | None
) -> Response:
    require(actor, "manage")
    typed = [
        recipes.Used(*(core.text(form, f"{part}{n}")[:60] for part in ("ing", "amount", "unit", "note")))
        for n in range(recipes.MOST_LINES)
    ]  # fmt: skip
    lines = [line for line in typed if line.ingredient or line.amount]
    words = {name: core.text(form, name) for name in ("name", "pounds", "labor", "note")}
    flavor = _id(form, "flavor")
    try:
        draft = recipes.Draft(
            words["name"], flavor, words["pounds"], money.parse(words["labor"] or "0"),
            words["note"], lines,
        )  # fmt: skip
        saved = recipes.save(conn, actor, draft, recipe_id)
    except (Problem, money.BadAmount) as problem:
        shown: dict[str, object] = {**words, "flavor": flavor, "lines": lines}
        return _form_page(request, conn, actor, shown, recipe_id, str(problem))
    return core.go(f"/office/recipes/{saved}", "Saved.")


@router.post("/recipes/new")
def add(request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    return _save(request, conn, actor, form, None)


@router.post("/recipes/{recipe_id}/edit")
def change(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, recipe_id: int
) -> Response:
    costing.recipe(conn, actor, recipe_id)
    return _save(request, conn, actor, form, recipe_id)


@router.post("/recipes/{recipe_id}/remove")
def remove(conn: ConnDep, actor: OfficeDep, _form: OfficeForm, recipe_id: int) -> Response:
    recipes.remove(conn, actor, recipe_id)
    return core.go("/office/recipes", "Removed.")


def _whole(text: str, usual: int, least: int, most: int) -> int:
    """A number from the address bar. Anything odd becomes the nearest one that makes sense."""
    if not (text.isascii() and text.isdigit() and len(text) < 6):
        return usual
    return max(least, min(most, int(text)))


@router.get("/recipes/{recipe_id}")
def one(
    request: Request, conn: ConnDep, actor: OfficeDep, recipe_id: int,
    batches: str = "", keep: str = "", size: str = "", price: str = "",
) -> Response:  # fmt: skip
    """The recipe, its costs and the calculator. The calculator changes nothing that's saved."""
    row = costing.recipe(conn, actor, recipe_id)
    made = costing.cost(conn, actor, recipe_id)
    sizes = costing.sizes(conn, row["flavor_id"], made)
    share = _whole(keep, 40, 1, 95)
    picked = next((one for one in sizes if str(one.id) == size), None)
    tried = None
    if picked and price:
        cents = money.parse(price)
        if not cents:
            raise Problem("The price has to be more than nothing.")
        # One bag sold by itself has no case box. A case does.
        tried = costing.sale(picked.name, cents, picked.bag)
    return core.page(
        request, "office/recipe.html", tab="recipes", recipe=row, made=made, sizes=sizes,
        batches=_whole(batches, 1, 1, MOST_BATCHES), most=MOST_BATCHES, share=share,
        goals=[(one, costing.price_to_keep(one.case, share)) for one in sizes],
        picked=picked, price=price, tried=tried, cents=costing.cents, tidy=measure.tidy,
        rounded=lambda amount: measure.tidy(Decimal(amount).quantize(Decimal("0.01"))),
    )  # fmt: skip


# ---- ingredients and packaging


@router.get("/ingredients")
def ingredients(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/ingredients.html", tab="recipes", view="ingredients",
        found=recipes.ingredients(conn, actor), units=measure.UNITS,
    )  # fmt: skip


def _price(conn: db.Conn, actor: Actor, form: FormData, ingredient_id: int) -> None:
    if core.text(form, "price") or core.text(form, "amount"):
        recipes.set_price(
            conn, actor, ingredient_id, money.parse(core.text(form, "price")),
            core.text(form, "amount"), core.text(form, "unit"), clock.today(),
        )  # fmt: skip


@router.post("/ingredients")
def add_ingredient(conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    require(actor, "manage")
    name = core.text(form, "name")
    if any(row["name"].casefold() == name.casefold() for row in recipes.ingredients(conn, actor)):
        raise Problem("That ingredient is already here.")
    with db.tx(conn):
        _price(conn, actor, form, recipes.named(conn, actor, name))
    return core.go("/office/ingredients", "Added.")


@router.post("/ingredients/{ingredient_id}")
def save_ingredient(
    conn: ConnDep, actor: OfficeDep, form: OfficeForm, ingredient_id: int
) -> Response:
    require(actor, "manage")
    with db.tx(conn):
        recipes.change_ingredient(
            conn, actor, ingredient_id, core.text(form, "name"), core.text(form, "cup_grams")
        )
        _price(conn, actor, form, ingredient_id)
    return core.go("/office/ingredients", "Saved. Every recipe that uses it is up to date.")


@router.post("/ingredients/{ingredient_id}/remove")
def remove_ingredient(
    conn: ConnDep, actor: OfficeDep, _form: OfficeForm, ingredient_id: int
) -> Response:
    recipes.remove_ingredient(conn, actor, ingredient_id)
    return core.go("/office/ingredients", "Removed.")


@router.get("/packaging")
def packaging(request: Request, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/packaging.html", tab="recipes", view="packaging",
        sizes=recipes.packaging(conn, actor),
    )  # fmt: skip


@router.post("/packaging/{size_id}")
def save_packaging(conn: ConnDep, actor: OfficeDep, form: OfficeForm, size_id: int) -> Response:
    parts = [money.parse(core.text(form, part) or "0") for part in ("bag", "labels", "box")]
    recipes.set_packaging(conn, actor, size_id, *parts)
    return core.go("/office/packaging", "Saved.")


# ---- receipts


@router.get("/receipts")
def all_receipts(request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep) -> Response:
    return core.page(
        request, "office/receipts.html", tab="recipes", view="receipts",
        found=receipts.listing(conn, actor), reads=portal.reader.on,
    )  # fmt: skip


@router.post("/receipts")
def add_receipt(portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm) -> Response:
    folder = portal.config.data_dir
    receipt_id = receipts.add(conn, actor, folder, _upload(form, receipts.MAX_BYTES))
    receipts.read(conn, actor, folder, portal.reader, receipt_id)
    return core.go(f"/office/receipts/{receipt_id}")


@router.post("/receipts/{receipt_id}/read")
def read_again(
    portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, receipt_id: int
) -> Response:
    receipts.read(conn, actor, portal.config.data_dir, portal.reader, receipt_id)
    return core.go(f"/office/receipts/{receipt_id}")


def _receipt_page(
    request: Request, conn: db.Conn, actor: Actor, receipt_id: int,
    typed: dict[str, object] | None = None, problem: str = "",
) -> Response:  # fmt: skip
    row = receipts.get(conn, actor, receipt_id)
    shown = typed or {
        "shop": row["shop"], "bought_on": row["bought_on"],
        "lines": receipts.lines(conn, receipt_id),
    }  # fmt: skip
    return core.page(
        request, "office/receipt.html", 422 if problem else 200, tab="recipes", receipt=row,
        typed=shown, problem=problem, units=measure.UNITS, today=clock.today(),
        reads=core.portal(request).reader.on, most=receipts.MOST_LINES,
        known=recipes.ingredients(conn, actor),
    )  # fmt: skip


@router.get("/receipts/{receipt_id}")
def one_receipt(request: Request, conn: ConnDep, actor: OfficeDep, receipt_id: int) -> Response:
    return _receipt_page(request, conn, actor, receipt_id)


@router.get("/receipts/{receipt_id}/file")
def receipt_file(portal: PortalDep, conn: ConnDep, actor: OfficeDep, receipt_id: int) -> Response:
    path, mime = receipts.file(conn, actor, portal.config.data_dir, receipt_id)
    name = f"Receipt {receipt_id}{Path(path).suffix}"
    return FileResponse(path, media_type=mime, filename=name, content_disposition_type="inline")


@router.post("/receipts/{receipt_id}")
def finish(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, receipt_id: int
) -> Response:
    parts = ("label", "ing", "price", "amount", "unit")
    typed = [
        receipts.Bought(*(core.text(form, f"{part}{n}")[:80] for part in parts))
        for n in range(receipts.MOST_LINES)
    ]
    lines = [line for line in typed if line.label or line.ingredient or line.price]
    shop = core.text(form, "shop")
    try:
        changed = receipts.finish(
            conn, actor, receipt_id, shop, core.a_day(form, "bought_on"), lines
        )
    except Problem as problem:
        shown: dict[str, object] = {
            "shop": shop,
            "bought_on": core.text(form, "bought_on"),
            "lines": lines,
        }
        return _receipt_page(request, conn, actor, receipt_id, shown, str(problem))
    words = "1 price changed." if changed == 1 else f"{changed or 'No'} prices changed."
    return core.go(f"/office/receipts/{receipt_id}", f"Saved. {words}")


@router.post("/receipts/{receipt_id}/remove")
def remove_receipt(
    portal: PortalDep, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, receipt_id: int
) -> Response:
    receipts.remove(conn, actor, portal.config.data_dir, receipt_id)
    return core.go("/office/receipts", "Removed. The prices from it stay.")
