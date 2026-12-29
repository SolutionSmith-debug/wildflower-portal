"""Bringing in stores from QuickBooks. It reads, and never emails or doubles anyone."""

import json
from datetime import date

import httpx
import pytest

from app import db
from app.actors import NotAllowed, NotFound, Problem
from app.integrations.quickbooks import Access, QuickBooks
from app.services import bring_in, stores

CLOVER = "C-Clover Corner"


def new(**changes):
    values = {
        "books_id": CLOVER, "name": "Clover Corner", "contact": "Avery",
        "email": "avery@clover.example", "bill_emails": "bills@clover.example", "phone": "",
        "address": "5 Invented Way", "billing_address": "PO Box 5", "price_list_id": 1,
        "terms_days": 30, "method": "ship",
    }  # fmt: skip
    return bring_in.New(**{**values, **changes})


def companies(world):
    return db.value(world.conn, "SELECT COUNT(*) FROM companies")


def test_recent_customers_come_first(world):
    found = bring_in.waiting(world.conn, world.owner, world.books)
    assert found[-1].name == "Old Mill Shop" and found[-1].last_invoice is None
    assert bring_in.namesakes(world.conn, found) == {
        "C-Marigold Market": world.id("Marigold Market")
    }


def test_adding_one_keeps_its_terms_and_emails_nobody(world):
    assert bring_in.add(world.conn, world.owner, world.books, [new()]) == 1
    row = db.one(world.conn, "SELECT * FROM companies WHERE name = 'Clover Corner'")
    assert (row["qbo_customer_id"], row["terms_days"]) == (CLOVER, 30)
    assert row["billing_address"] == "PO Box 5"
    [place] = stores.locations(world.conn, world.owner, row["id"])
    assert (place["address"], place["method"]) == ("5 Invented Way", "ship")
    people = stores.contacts(world.conn, world.owner, row["id"])
    assert [(p["email"], p["can_sign_in"]) for p in people] == [
        ("avery@clover.example", 1),
        ("bills@clover.example", 0),
    ]
    world.work()
    assert not world.mail.sent
    names = [one.name for one in bring_in.waiting(world.conn, world.owner, world.books)]
    assert "Clover Corner" not in names


def test_its_first_invoice_goes_to_the_same_customer(world):
    bring_in.add(world.conn, world.owner, world.books, [new(method="hand")])
    world.billed("Clover Corner")
    [saved] = world.books._data["invoices"].values()
    assert saved["customer"] == CLOVER


@pytest.mark.parametrize(
    "wrong", [{"email": "nope"}, {"address": " "}, {"contact": ""}, {"terms_days": 500},
              {"email": "robin@marigold.example"}, {"method": "fly"}, {"bill_emails": "x"}],
)  # fmt: skip
def test_one_mistake_adds_none(world, wrong):
    before = companies(world)
    good = new(books_id="C-Old Mill Shop", name="Old Mill Shop", email="q@oldmill.example",
               bill_emails="")  # fmt: skip
    with pytest.raises(Problem, match="Clover Corner"):
        bring_in.add(world.conn, world.owner, world.books, [good, new(**wrong)])
    assert companies(world) == before


def test_only_customers_the_books_really_have(world):
    with pytest.raises(NotFound):
        bring_in.add(world.conn, world.owner, world.books, [new(books_id="C-Made Up")])
    bring_in.add(world.conn, world.owner, world.books, [new()])
    with pytest.raises(NotFound):  # pressing the button twice
        bring_in.add(world.conn, world.owner, world.books, [new()])


def test_staff_cannot(world, helper):
    with pytest.raises(NotAllowed):
        bring_in.waiting(world.conn, world.staff, world.books)
    assert helper.get("/office/bring-in").status_code == 403


def test_a_store_already_here_is_tied_and_not_doubled(world, office):
    before, marigold = companies(world), world.id("Marigold Market")
    page = "/office/bring-in"
    office.post(f"{page}/tie/{marigold}", page, books_id=CLOVER)
    assert not stores.get(world.conn, world.owner, marigold)["qbo_customer_id"]
    assert office.post(f"{page}/tie/{marigold}", page, books_id="C-Marigold Market").is_redirect
    row = stores.get(world.conn, world.owner, marigold)
    assert row["qbo_customer_id"] == "C-Marigold Market" and companies(world) == before
    with pytest.raises(Problem):
        bring_in.tie(world.conn, world.owner, marigold, "another")


def test_the_pages(world, office):
    page = "/office/bring-in"
    assert "needs an email" in office.get(page).text
    office.post(f"{page}/check", page)
    assert "Pick at least one store." in office.get(page).text
    shown = office.post(f"{page}/check", page, b0=CLOVER, b1="C-Thistle Café").text
    assert 'value="avery@clover.example"' in shown and 'value="bills@clover.example"' in shown
    values = {
        "b0": CLOVER, "name0": "Clover Corner", "contact0": "Avery Typed", "email0": "bad",
        "address0": "5 Invented Way", "price_list0": "1", "terms0": "30", "method0": "ship",
    }  # fmt: skip
    again = office.post(f"{page}/add", page, **values)
    assert again.status_code == 422 and "Avery Typed" in again.text
    done = office.post(f"{page}/add", page, **{**values, "email0": "avery@clover.example"})
    assert done.is_redirect and world.id("Clover Corner")


def test_reading_quickbooks():
    asked = []

    def answer(request):
        assert request.method == "GET"  # it must never write there
        query = request.url.params["query"]
        asked.append(query)
        if "from Invoice" in query:
            days = ["2027-01-05", "2026-11-01"]
            rows = {"Invoice": [{"CustomerRef": {"value": "7"}, "TxnDate": day} for day in days]}
        elif "from Term" in query:
            rows = {"Term": [{"Id": "3", "DueDays": 30}, {"Id": "4", "DayOfMonthDue": 1}]}
        elif "startposition 1 " in query:
            filler = [{"Id": str(n), "DisplayName": f"Shop {n}"} for n in range(100, 1099)]
            rows = {"Customer": [CUSTOMER, *filler]}
        else:
            rows = {"Customer": [{"Id": "2000", "DisplayName": "Last", "SalesTermRef": {"value": "4"}}]}  # fmt: skip
        return httpx.Response(200, content=json.dumps({"QueryResponse": rows}))

    http = httpx.Client(transport=httpx.MockTransport(answer))
    found = QuickBooks("sandbox", lambda _: Access("99", "t"), http).customers(date(2026, 3, 1))
    assert len(found) == 1001 and "startposition 1001" in asked[-1]
    first = found[0]
    assert first.emails == ["a@shop.example", "b@shop.example"]
    assert (first.contact, first.terms_days, first.phone) == ("Ann Lee", 30, "555-0101")
    assert first.address == "1 Sample St, Sampletown, FL 00001" == first.billing_address
    assert first.last_invoice == date(2027, 1, 5)
    assert found[-1].terms_days is None and found[-1].address == ""


CUSTOMER = {
    "Id": "7", "DisplayName": "Ann's", "GivenName": "Ann", "FamilyName": "Lee",
    "PrimaryEmailAddr": {"Address": "a@shop.example, b@shop.example"},
    "Mobile": {"FreeFormNumber": "555-0101"}, "SalesTermRef": {"value": "3"},
    "BillAddr": {"Line1": "1 Sample St", "City": "Sampletown", "CountrySubDivisionCode": "FL",
                 "PostalCode": "00001"},
}  # fmt: skip


def test_checking_for_a_payment_by_hand(world, office):
    bill = world.billed()
    page = f"/office/money/{bill['id']}"
    assert bill["pay_link"] in office.get(page).text
    office.post(f"{page}/check", page)
    assert world.invoice(bill["order_id"])["status"] == "open"
    world.books.pay(bill["books_id"], bill["total_cents"], "Card", date(2027, 3, 1))
    office.post(f"{page}/check", page)
    office.post(f"{page}/check", "/office/bring-in")
    assert world.invoice(bill["order_id"])["status"] == "paid"
    world.work()
    assert len([s for s in world.mail.subjects() if "eceipt" in s]) == 1
