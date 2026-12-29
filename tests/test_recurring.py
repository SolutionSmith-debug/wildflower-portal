"""Recurring orders. It's Monday, March 1, and the cutoff for Friday is Thursday."""

import re
from datetime import date

import pytest
from conftest import FRIDAY, Browser

from app import db
from app.actors import NotAllowed, NotFound, Problem
from app.services import autopilot, catalog, orders, people, recurring, reports, rules, stores

NEXT = date(2027, 3, 12)


def plan(world, name="Marigold Market", cart=None, **changes):
    values = {
        "name": "Main shop weekly",
        "location_id": stores.locations(world.conn, world.owner, world.id(name))[0]["id"],
        "every_weeks": 1,
        "next_on": FRIDAY,
        "cart": {world.product(c): n for c, n in (cart or {"MAPLE-SMALL": 2}).items()},
        **changes,
    }
    return recurring.Plan(**values)


def set_up(world, name="Marigold Market", *, alone=False, **changes):
    buyer = world.buyer(name)
    found = recurring.set_up(world.conn, buyer, plan(world, name, **changes))
    if alone:
        cents = look(world, found, name).quote.cents
        recurring.let_go_alone(world.conn, buyer, found, True, cents)
    return found


def look(world, found, name="Marigold Market"):
    return recurring.look(world.conn, recurring.get(world.conn, world.buyer(name), found))


def tick(world):
    autopilot.daily(world.conn, world.tools)
    world.work()


def asks(world):
    return [subject for subject in world.mail.subjects() if "approve by" in subject]


def count(world):
    return db.value(world.conn, "SELECT COUNT(*) FROM orders")


def test_it_asks_once_and_goes_when_approved(world):
    found = set_up(world)
    tick(world)
    tick(world)
    assert asks(world) == ["Your order for March 5: approve by March 4"]
    assert count(world) == 0
    first = recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8200)
    assert recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8200) == first
    order = orders.get(world.conn, world.owner, first)
    assert (order["deliver_on"], order["source"], order["status"], order["recurring_id"]) == (
        "2027-03-05",
        "store",
        "approved",
        found,
    )
    assert (count(world), look(world, found).day) == (1, NEXT)


def test_not_approved_in_time_does_not_go(world):
    found = set_up(world)
    world.clock.forward(days=3, hours=8)  # Thursday, 6 pm
    tick(world)
    assert look(world, found).day == FRIDAY
    world.clock.forward(hours=7)  # Friday, 1 am
    tick(world)
    assert (count(world), look(world, found).day) == (0, NEXT)
    [missed] = recurring.last_missed(world.conn, world.buyer(), 1)
    assert missed["deliver_on"] == "2027-03-05"
    with pytest.raises(Problem, match="settled"):
        recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8200)


def test_the_red_button_lets_it_go_alone_at_the_cutoff(world):
    found = set_up(world, alone=True)
    world.clock.forward(days=3, hours=7)  # Thursday, 5 pm
    tick(world)
    assert count(world) == 0 and not asks(world)
    world.clock.forward(hours=1)
    tick(world)
    tick(world)
    assert (count(world), look(world, found).day) == (1, NEXT)
    world.clock.forward(days=7)
    tick(world)
    assert count(world) == 2 and not asks(world)


def test_going_alone_still_follows_the_office_rules(world):
    set_up(world, "Poppy Lane Deli", alone=True)
    world.every_order_waits()
    world.clock.forward(days=3, hours=8)
    tick(world)
    order = db.one(world.conn, "SELECT * FROM orders")
    assert (order["status"], order["wait_reason"]) == ("submitted", "Every order waits for your OK")


def test_a_higher_price_or_a_missing_flavor_asks_first(world):
    found = set_up(world, alone=True, cart={"MAPLE-SMALL": 2, "COCOA-SMALL": 1})
    maple = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    stores.set_own_price(world.conn, world.owner, 1, maple, "own", 4200)
    tick(world)
    assert len(asks(world)) == 1
    world.clock.forward(days=3, hours=8)
    tick(world)
    assert count(world) == 0
    recurring.approve(world.conn, world.buyer(), found, FRIDAY, 3 * 4200)
    assert look(world, found).goes_alone  # they've seen the new price now
    cocoa = db.value(world.conn, "SELECT id FROM flavors WHERE code = 'COCOA'")
    catalog.switch_flavor(world.conn, world.owner, cocoa, False)
    assert not look(world, found).goes_alone


def test_a_lower_price_goes_alone(world):
    set_up(world, alone=True)
    small = db.value(world.conn, "SELECT id FROM sizes WHERE code = 'SMALL'")
    stores.set_own_price(world.conn, world.owner, 1, small, "own", 4000)
    world.clock.forward(days=3, hours=8)
    tick(world)
    assert db.value(world.conn, "SELECT total_cents FROM invoices") == 8000


def test_approving_needs_the_total_that_was_on_screen(world):
    found = set_up(world)
    with pytest.raises(Problem, match="just changed"):
        recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8100)
    with pytest.raises(Problem, match="just changed"):
        recurring.let_go_alone(world.conn, world.buyer(), found, True, 8100)


def test_changing_one_delivery_only(world):
    found = set_up(world)
    maple, cocoa = world.product("MAPLE-SMALL"), world.product("COCOA-SMALL")
    recurring.change_once(world.conn, world.buyer(), found, FRIDAY, {maple: 1, cocoa: 4})
    order = recurring.approve(world.conn, world.buyer(), found, FRIDAY, 5 * 4100)
    assert orders.cart_of(world.conn, order) == {maple: 1, cocoa: 4}
    assert recurring.cart(world.conn, found) == {maple: 2}


def test_skipping_pausing_and_stopping(world):
    found, buyer = set_up(world), world.buyer()
    assert recurring.skip(world.conn, buyer, found, FRIDAY) == NEXT
    with pytest.raises(Problem):
        recurring.skip(world.conn, buyer, found, FRIDAY)  # an old page can't skip the next one
    recurring.pause(world.conn, buyer, found, False)
    world.clock.forward(days=30)
    tick(world)
    assert count(world) == 0 and not asks(world)
    recurring.pause(world.conn, buyer, found, True)
    assert look(world, found).day == date(2027, 4, 2)
    recurring.stop(world.conn, buyer, found)
    with pytest.raises(NotFound):
        look(world, found)


def test_pausing_does_not_bring_back_a_skipped_day(world):
    found, buyer = set_up(world), world.buyer()
    recurring.skip(world.conn, buyer, found, FRIDAY)
    recurring.pause(world.conn, buyer, found, False)
    recurring.pause(world.conn, buyer, found, True)
    assert look(world, found).day == NEXT


def test_days_off_and_every_other_week(world):
    found = set_up(world, every_weeks=2)
    rules.save(world.conn, world.owner, {"skip_dates": ["2027-03-19"]})
    recurring.skip(world.conn, world.buyer(), found, FRIDAY)
    assert look(world, found).day == date(2027, 3, 26)


def test_a_server_that_was_off_catches_up(world):
    found = set_up(world, alone=True)
    world.clock.forward(days=3, hours=20)  # Friday, 6 am: the cutoff passed while it was off
    tick(world)
    assert count(world) == 0  # it's delivery day already, so it's too late
    assert look(world, found).day == NEXT


def test_what_can_repeat(world):
    batch = world.post_spice()
    with pytest.raises(Problem, match="Seasonal"):
        set_up(world, cart={"SPICE-SMALL": 2})
    with pytest.raises(Problem, match="smallest"):
        set_up(world, cart={"MAPLE-SMALL": 1})
    with pytest.raises(Problem, match="how often"):
        set_up(world, every_weeks=3)
    with pytest.raises(Problem, match="locations"):
        set_up(world, location_id=stores.locations(world.conn, world.owner, 2)[0]["id"])
    assert batch


def test_only_the_store_itself_decides(world):
    found = set_up(world)
    other = world.buyer("Poppy Lane Deli")
    for who in (other, world.owner, world.staff):
        with pytest.raises(NotFound):
            recurring.approve(world.conn, who, found, FRIDAY, 8200)
        with pytest.raises(NotFound):
            recurring.let_go_alone(world.conn, who, found, True, 8200)
    with pytest.raises(NotFound):
        recurring.listing(world.conn, other, 1)
    with pytest.raises(NotAllowed):
        recurring.listing(world.conn, other)


def test_nobody_can_use_up_another_stores_delivery(world):
    found = set_up(world)
    key = f"recurring-{found}-2027-03-05"
    with pytest.raises(Problem):
        world.order("Poppy Lane Deli", submit_key=key)
    assert recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8200)


def test_reminding_once_a_day(world):
    found = set_up(world)
    recurring.remind(world.conn, world.owner, found, "http://localhost")
    with pytest.raises(Problem, match="already"):
        recurring.remind(world.conn, world.owner, found, "http://localhost")
    with pytest.raises(NotAllowed):
        recurring.remind(world.conn, world.staff, found, "http://localhost")
    recurring.approve(world.conn, world.buyer(), found, FRIDAY, 8200)
    with pytest.raises(Problem, match="waiting"):
        recurring.remind(world.conn, world.owner, found, "http://localhost")
    world.work()
    assert not asks(world)  # approved before the reminder went out, so it was dropped


def test_a_location_in_use_cannot_be_removed(world):
    set_up(world)
    place = stores.locations(world.conn, world.owner, 1)[0]["id"]
    with pytest.raises(Problem, match="recurring"):
        stores.change_location(world.conn, world.owner, 1, place, active=0)


def test_a_paused_store_gets_nothing(world):
    set_up(world, alone=True)
    stores.change(world.conn, world.owner, 1, active=0)
    world.clock.forward(days=3, hours=8)
    tick(world)
    assert count(world) == 0 and not asks(world)


def test_the_kitchen_sees_what_is_coming(world):
    set_up(world)
    set_up(world, "Poppy Lane Deli", alone=True, every_weeks=2)
    week = reports.ahead(world.conn)
    assert [(day.hoped, day.alone) for day in week] == [(160, 160), (160, 0), (160, 160), (160, 0)]
    rows = dict(reports.morning(world.conn))
    assert rows["Recurring orders waiting on stores"] == "1"


def fields(page):
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page))


def test_the_whole_thing_on_screen(world, shop, office):
    form = {
        f"p{world.product('MAPLE-SMALL')}": 2, "location": 1, "deliver_on": "2027-03-05",
        "every": 1, "name": "Weekly <b>",
    }  # fmt: skip
    bad = shop.post("/store/recurring/new", "/store/recurring/new", **{**form, "name": ""})
    assert bad.status_code == 422 and 'value="2"' in bad.text
    reply = shop.post("/store/recurring/new", "/store/recurring/new", **form, alone="1")
    assert reply.headers["location"] == "/store/recurring/1/alone"
    assert not look(world, 1).row["goes_alone"]  # not until it's confirmed
    page = shop.get("/store/recurring/1/alone").text
    assert "Weekly &lt;b&gt;" in page and "$82.00" in page
    shop.post("/store/recurring/1/alone", "/store/recurring/1/alone", seen=8200)
    assert "Goes by itself" in shop.get("/store/recurring").text
    shop.post("/store/recurring/1/ask", "/store/recurring")
    assert "Needs your OK" in shop.get("/store/recurring/1").text
    assert "Remind them" in office.get("/office/orders/recurring").text
    office.post("/office/orders/recurring/1/remind", "/office/orders/recurring")
    assert "Recurring orders" in office.get("/office/stores/1").text
    once = {f"p{world.product('MAPLE-SMALL')}": 3, "day": "2027-03-05"}
    shop.post("/store/recurring/1/once", "/store/recurring/1/once", **once)
    assert "March 5" in shop.get("/store").text
    seen = fields(shop.get("/store").text)["seen"]
    assert seen == "12300"
    done = shop.post("/store/recurring/1/approve", "/store", day="2027-03-05", seen=seen)
    assert done.headers["location"] == "/store/orders/1"
    change = {**form, "deliver_on": "2027-03-12", "every": 2}
    shop.post("/store/recurring/1/change", "/store/recurring/1/change", **change)
    assert look(world, 1).row["every_weeks"] == 2
    shop.post("/store/recurring/1/skip", "/store/recurring", day="2027-03-12")
    shop.post("/store/recurring/1/pause", "/store/recurring", on="0")
    assert "Paused" in shop.get("/store/recurring").text
    shop.post("/store/recurring/1/pause", "/store/recurring", on="1")
    shop.post("/store/recurring/1/stop", "/store/recurring")
    assert "have one yet" in shop.get("/store/recurring").text


def test_another_store_gets_nowhere(app, world):
    set_up(world)
    other = Browser(
        app, "wf_store", people.start_store(world.conn, world.buyer("Poppy Lane Deli").id)
    )
    for page in ("", "/change", "/once", "/alone"):
        assert other.get(f"/store/recurring/1{page}").status_code == 404
    data = {"day": "2027-03-05", "seen": "8200", "on": "0"}
    for step in ("approve", "skip", "alone", "ask", "pause", "stop"):
        reply = other.post(f"/store/recurring/1/{step}", "/store/order", **data)
        assert reply.status_code == 404, step
    order = world.order()
    assert other.get(f"/store/recurring/new?order={order}").status_code == 404


def test_making_an_old_order_repeat(world, shop):
    world.post_spice()
    order = world.order(cart={"MAPLE-SMALL": 2, "SPICE-SMALL": 1})
    page = shop.get(f"/store/recurring/new?order={order}").text
    assert "Harvest Spice" not in page and "Main shop order" in page


def test_there_is_a_most(world, monkeypatch):
    monkeypatch.setattr(recurring, "MOST", 1)
    found = set_up(world)
    with pytest.raises(Problem, match="most"):
        set_up(world)
    recurring.stop(world.conn, world.buyer(), found)
    set_up(world)
