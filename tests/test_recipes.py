"""Recipe costs, checked by hand against made-up prices."""

import json
from decimal import Decimal

import pytest

from app import db
from app.actors import NotAllowed, Problem
from app.services import costing, measure, recipes
from app.services.recipes import Draft, Used


def ingredient(world, name):
    return db.one(world.conn, "SELECT * FROM ingredients WHERE name = ?", name)


def maple(world):
    return db.value(world.conn, "SELECT id FROM recipes WHERE name = 'Maple Crunch'")


def draft(lines, **changes):
    values = {"name": "Test", "flavor_id": None, "pounds": "10", "labor_cents": 0, "note": ""}
    return Draft(**{**values, **changes}, lines=[Used(*line) for line in lines])


@pytest.mark.parametrize(
    ("typed", "value"),
    [("2", "2"), ("1.5", "1.5"), (".25", "0.25"), ("1/2", "0.5"), ("1 1/2", "1.5"), ("1,000", "1000")],
)  # fmt: skip
def test_amounts_people_type(typed, value):
    assert measure.number(typed) == Decimal(value)


@pytest.mark.parametrize("typed", ["", "0", "-1", "1/0", "two", "1e9", "NaN", "٣", "1.5.2"])
def test_amounts_that_make_no_sense(typed):
    with pytest.raises(Problem):
        measure.number(typed)


def test_packs_used():
    def packs(amount, unit, size, pack_unit, cup=None):
        found = measure.packs(Decimal(amount), unit, Decimal(size), pack_unit, cup)
        return None if found is None else round(found, 4)

    assert packs(8, "oz", 2, "lb") == Decimal("0.25")
    assert packs(1, "qt", 1, "gal") == Decimal("0.25")
    assert packs(3, "each", 12, "each") == Decimal("0.25")
    assert packs(2, "cup", 1000, "g", Decimal(250)) == Decimal("0.5")
    assert packs(2, "cup", 1, "lb") is None
    assert packs(1, "each", 1, "lb", Decimal(100)) is None


def test_the_cost_of_a_batch_a_bag_and_a_case(world):
    made = costing.cost(world.conn, world.owner, maple(world))
    # 15 of 25 lb of oats, 1 of 2 quarts of syrup, and 8 oz from a 2 lb bag of coconut
    assert [costing.cents(line.cents) for line in made.lines] == [1800, 1200, 200]
    assert made.batch == 3200 + 1800
    assert made.pound == 250
    flavor = costing.recipe(world.conn, world.owner, maple(world))["flavor_id"]
    small, large, bulk = costing.sizes(world.conn, flavor, made)
    # A small bag is 4 oz: 62.5¢ of granola and 22¢ of bag and labels. Then $1 for the box.
    assert (small.bag, small.case, small.batch_makes) == (Decimal("84.5"), 1790, 80)
    assert small.sales[0] == costing.Sale("Shops", 4100, 2310, 56)
    assert (large.case, large.packed) == (2900, True)
    assert (bulk.case, bulk.packed) == (2500, False)


def test_a_missing_price_never_looks_like_a_cheap_recipe(world):
    honey = db.value(world.conn, "SELECT id FROM recipes WHERE name = 'Honey Oat'")
    made = costing.cost(world.conn, world.owner, honey)
    assert made.missing == ["Cinnamon needs a price"]
    assert made.batch is None and made.pound is None
    assert costing.sizes(world.conn, None, made) == []
    cinnamon = ingredient(world, "Cinnamon")["id"]
    recipes.set_price(world.conn, world.owner, cinnamon, 600, "1", "lb", None)
    made = costing.cost(world.conn, world.owner, honey)
    assert made.missing == ["Cinnamon needs the weight of a cup"]


def test_the_price_that_keeps_a_share():
    assert costing.price_to_keep(Decimal(600), 40) == 1000
    assert costing.price_to_keep(Decimal("600.01"), 40) == 1001  # never a cent short
    assert costing.sale("x", 1000, Decimal(1200)).keep == -200


def test_one_price_change_reaches_every_recipe(world):
    before = costing.cost(world.conn, world.owner, maple(world)).batch
    oats = ingredient(world, "Oats")["id"]
    recipes.set_price(world.conn, world.owner, oats, 6000, "25", "lb", world.clock.now.date())
    made = costing.cost(world.conn, world.owner, maple(world))
    assert made.batch == before + 1800
    assert "Oats" not in made.unchecked and "Coconut" in made.unchecked
    log = db.one(world.conn, "SELECT * FROM audit_log WHERE action = 'priced' ORDER BY id DESC")
    assert json.loads(log["detail"])["before"] == [3000, "25", "lb"]


def test_saving_is_all_or_nothing(world):
    count = db.value(world.conn, "SELECT COUNT(*) FROM ingredients")
    bad = draft([("Brand new", "1", "lb"), ("Oats", "none", "lb")])
    for wrong in (bad, draft([]), draft([("Oats", "1", "stone")]), draft([("Oats", "1", "lb")], name="maple crunch")):  # fmt: skip
        with pytest.raises(Problem):
            recipes.save(world.conn, world.owner, wrong)
    assert db.value(world.conn, "SELECT COUNT(*) FROM ingredients") == count
    assert db.value(world.conn, "SELECT COUNT(*) FROM recipes") == 2


def test_an_ingredient_in_use_stays(world):
    with pytest.raises(Problem, match="in a recipe"):
        recipes.remove_ingredient(world.conn, world.owner, ingredient(world, "Oats")["id"])
    recipes.remove_ingredient(world.conn, world.owner, ingredient(world, "Peanut butter")["id"])
    assert not ingredient(world, "Peanut butter")


def test_only_the_owner_side_sees_recipes(world, shop):
    for person in (world.staff, world.buyer()):
        for look in (recipes.listing, recipes.ingredients, recipes.packaging):
            with pytest.raises(NotAllowed):
                look(world.conn, person)
        with pytest.raises(NotAllowed):
            costing.cost(world.conn, person, maple(world))
    assert shop.get(f"/office/recipes/{maple(world)}").status_code == 303
    assert "Honey Oat needs" not in shop.get("/store").text


def test_typing_in_a_recipe(world, office):
    typed = {"name": "Berry Test", "pounds": "10", "labor": "5", "flavor": "", "ing0": "Oats",
             "amount0": "5", "unit0": "lb", "note0": "2 scoops", "ing3": "Dried berries",
             "amount3": "1 1/2", "unit3": "lb"}  # fmt: skip
    wrong = office.post("/office/recipes/new", "/office/recipes/new", **{**typed, "pounds": ""})
    assert wrong.status_code == 422 and "Dried berries" in wrong.text
    reply = office.post("/office/recipes/new", "/office/recipes/new", **typed)
    page = office.get(reply.headers["location"]).text
    assert "Dried berries needs a price" in page and "2 scoops" in page
    link = f"/office/ingredients/{ingredient(world, 'Dried berries')['id']}"
    office.post(link, "/office/ingredients", name="Dried berries", price="8", amount="1", unit="lb")
    page = office.get(reply.headers["location"]).text
    assert "$23.00" in page  # $6 of oats, $12 of berries and $5 of labor
    edit = f"{reply.headers['location']}/edit"
    office.post(edit, edit, **{**typed, "ing3": "", "amount3": ""})
    assert "Dried berries" not in office.get(reply.headers["location"]).text


def test_the_calculator(world, office):
    page = f"/office/recipes/{maple(world)}"
    assert "$150.00" in office.get(f"{page}?batches=3").text
    size = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    assert "keep $1.16 on each" in office.get(f"{page}?size={size}&price=2.00").text
    assert "lose $0.35 on each" in office.get(f"{page}?size={size}&price=0.50").text
    assert "$35.80" in office.get(f"{page}?keep=50").text  # twice the cost of a small case
    for odd in ("batches=-4&keep=100", "batches=9999999999", "size=x&price=1", "keep=٣"):
        assert office.get(f"{page}?{odd}").status_code == 200, odd
    assert office.get(f"{page}?size={size}&price=0").status_code == 400


def test_packaging_form(world, office):
    size = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'BULK'")
    office.post(f"/office/packaging/{size}", "/office/packaging", bag="1", labels="", box="0.50")
    row = db.one(world.conn, "SELECT * FROM packaging WHERE size_id = ?", size)
    assert (row["bag_cents"], row["label_cents"], row["box_cents"]) == (100, 0, 50)


def test_loading_a_recipe_file(world, office):
    plan = {
        "ingredients": [{"name": "Rye", "price": "4.00", "amount": "2", "unit": "lb"}],
        "recipes": [{"name": "Rye Test", "pounds": "2", "lines": [["Rye", "2", "lb"]]}],
    }

    def send(content):
        data = {"csrf": office.csrf("/office/packaging")}
        office.http.post("/office/recipes/load", data=data, files={"file": ("a.json", content)})
        return [row["name"] for row, _ in recipes.listing(world.conn, world.owner)]

    assert send(json.dumps(plan)) == ["Honey Oat", "Maple Crunch"]  # only while it's empty
    for row, _ in recipes.listing(world.conn, world.owner):
        recipes.remove(world.conn, world.owner, row["id"])
    broken = {**plan, "recipes": [*plan["recipes"], {"name": "No lines"}]}
    for content in ("not json", "[]", json.dumps(broken)):
        assert send(content) == []
    assert send(json.dumps(plan)) == ["Rye Test"]
