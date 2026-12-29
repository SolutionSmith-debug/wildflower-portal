"""The Send invoice button: nothing leaves until the owner presses it."""

import pytest

from app import clock, db
from app.actors import NotAllowed, NotFound, Problem
from app.services import invoices, orders, reports, rules


@pytest.fixture
def asking(world):
    rules.save(world.conn, world.owner, {"auto_invoice": "ask"})
    return world


def test_an_approved_order_waits_for_the_button(asking):
    bill = asking.billed()
    assert (bill["status"], bill["released_at"]) == ("queued", None)
    assert not asking.mail.sent and not asking.books._data["invoices"]
    [need] = reports.needs_you(asking.conn, asking.owner)
    assert need.link == f"/office/money/{bill['id']}"
    asking.clock.forward(days=3)
    assert invoices.send(asking.conn, asking.owner, [bill["id"]]) == 1
    assert invoices.send(asking.conn, asking.owner, [bill["id"]]) == 0
    asking.work()
    sent = asking.invoice(bill["order_id"])
    assert (sent["status"], sent["issued_on"], sent["due_on"]) == (
        "open",
        "2027-03-04",
        "2027-03-18",
    )
    assert len(asking.mail.sent) == 1
    assert not reports.needs_you(asking.conn, asking.owner)


def test_only_the_owner_sends(asking):
    bill = asking.billed()
    for who in (asking.staff, asking.operator):
        with pytest.raises(NotAllowed):
            invoices.send(asking.conn, who, [bill["id"]])


def test_a_store_never_sees_an_unsent_invoice(asking, shop):
    bill = asking.billed()
    assert not invoices.for_store(asking.conn, asking.buyer(), bill["company_id"])
    assert shop.get(f"/store/invoices/{bill['id']}").status_code == 404
    assert shop.get(f"/store/invoices/{bill['id']}.pdf").status_code == 404
    assert "will come by email" in shop.get(f"/store/orders/{bill['order_id']}").text


def test_canceling_before_it_was_sent(asking):
    bill = asking.billed()
    orders.cancel(asking.conn, asking.owner, bill["order_id"])
    asking.work()
    assert not asking.books._data["invoices"]
    with pytest.raises(Problem):
        invoices.send(asking.conn, asking.owner, [bill["id"]])


def test_unsent_invoices_are_not_owed(asking):
    asking.billed()
    assert reports.owed(asking.conn, asking.owner)["total"] == 0
    assert not invoices.open_list(asking.conn, asking.owner)


def test_sending_several_and_holding_one_back(asking, office):
    bills = [asking.billed(name) for name in ("Marigold Market", "Foxglove Hotel", "Bluebell Café")]
    page = office.get("/office/money/send").text
    assert all(f'name="i{bill["id"]}"' in page for bill in bills)
    data = {f"i{bill['id']}": "1" for bill in bills[:2]}
    office.post("/office/money/send", "/office/money/send", **data)
    assert len(asking.mail.sent) == 2
    assert [row["id"] for row in invoices.unsent(asking.conn, asking.owner)] == [bills[2]["id"]]
    reply = office.post("/office/money/send", "/office/money/send")
    assert reply.status_code == 303 and len(asking.mail.sent) == 2


def test_send_again_ignores_a_second_press(asking, office):
    bill = asking.billed()
    at = f"/office/money/{bill['id']}"
    assert "What they’ll get" in office.get(at).text
    look = office.get(f"{at}/look")
    assert "Marigold Market" in look.text and "sandbox" in look.headers["content-security-policy"]
    office.post(f"{at}/send", at)
    assert len(asking.mail.sent) == 1
    for _ in range(2):
        office.post(f"{at}/send", at, key="a" * 24)
    assert len(asking.mail.sent) == 2


def test_automatic_still_works(world):
    bill = world.billed()
    assert bill["status"] == "open" and len(world.mail.sent) == 1


def test_a_store_pays_from_its_invoices_page(world, shop):
    bill = world.billed()
    page = shop.get(f"/store/invoices/{bill['id']}").text
    assert bill["pay_link"] in page and "Pay now" in page
    assert bill["pay_link"] in shop.get("/store/invoices").text
    assert bill["pay_link"] in shop.get("/store").text
    world.books.pay(bill["books_id"], 8200, "Card", clock.today())
    world.sync()
    assert "all paid up" in shop.get("/store").text
    assert "Receipt" in shop.get(f"/store/invoices/{bill['id']}").text


def test_one_store_cannot_open_another_stores_invoice(world, shop):
    bill = world.billed("Poppy Lane Deli")
    assert shop.get(f"/store/invoices/{bill['id']}").status_code == 404
    with pytest.raises(NotFound):
        invoices.for_store(world.conn, world.buyer(), bill["company_id"])
    assert db.value(world.conn, "SELECT COUNT(*) FROM invoices") == 1
