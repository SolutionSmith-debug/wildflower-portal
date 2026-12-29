"""Asking for an account, the owner's answer, and changing accounts afterward."""

import pytest
from conftest import Browser

from app import db
from app.actors import NotAllowed, Problem
from app.services import accounts, catalog, people, reports, rules, stores

FORM = {
    "store": "Daisy Corner", "contact": "Quinn", "email": "Quinn@daisy.example",
    "phone": "555-0111", "address": "5 Pretend Place", "cert_number": "T-9", "cert_year": "2027",
    "message": "We’d love <b>maple</b>",
}  # fmt: skip
OK = {
    "method": "hand",
    "price_list": 1,
    "terms": 14,
    "c1": "own",
    "a1": "38.50",
    "c2": "list",
    "c3": "hidden",
}


@pytest.fixture
def visitor(app, world):
    return Browser(app)


def asked(world):
    return db.rows(world.conn, "SELECT * FROM account_requests")


def test_from_asking_to_ordering(world, visitor, office):
    reply = visitor.http.post("/store/ask", data=FORM)
    assert reply.headers["location"] == "/store/asked"
    assert world.mail.sent[-1].to == ["owner@wildflower.example"]
    assert "Daisy Corner" in office.get("/office").text
    at = "/office/stores/asked/1"
    page = office.get(at).text
    assert "&lt;b&gt;maple" in page and "<b>maple" not in page
    visitor.http.post("/store/sign-in", data={"email": FORM["email"]})
    assert len(world.mail.sent) == 1  # nobody signs in before the owner says yes
    done = office.post(f"{at}/approve", at, **FORM, **OK)
    shop = world.id("Daisy Corner")
    assert done.headers["location"] == f"/office/stores/{shop}"
    assert world.mail.sent[-1].to == ["quinn@daisy.example"]
    assert "/store/sign-in" in world.mail.sent[-1].html
    assert catalog.prices_for(world.conn, shop) == {1: 3850, 2: 4700}
    assert world.order("Daisy Corner")
    office.post(f"{at}/approve", f"/office/stores/{shop}", **FORM, **OK)  # pressed twice
    assert db.value(world.conn, "SELECT COUNT(*) FROM companies") == 6


def test_a_mistake_while_approving_changes_nothing(world, visitor, office):
    visitor.http.post("/store/ask", data=FORM)
    at = "/office/stores/asked/1"
    for wrong in (
        {"a1": ""},
        {"a1": "lots"},
        {"store": "Marigold Market"},
        {"terms": "999"},
        {"method": ""},
    ):
        reply = office.post(f"{at}/approve", at, **{**FORM, **OK, **wrong})
        assert reply.status_code == 422, wrong
    assert asked(world)[0]["status"] == "new"
    assert db.value(world.conn, "SELECT COUNT(*) FROM companies") == 5
    assert len(world.mail.sent) == 1


@pytest.mark.parametrize(("tell", "mails"), [("", 1), ("1", 2)])
def test_declining(world, visitor, office, tell, mails):
    visitor.http.post("/store/ask", data=FORM)
    office.post("/office/stores/asked/1/decline", "/office/stores/asked/1", tell_them=tell)
    assert asked(world)[0]["status"] == "declined"
    assert len(world.mail.sent) == mails
    assert not reports.needs_you(world.conn, world.owner)


def test_the_answer_never_gives_an_account_away(world, visitor):
    known = visitor.http.post("/store/ask", data={**FORM, "email": "robin@marigold.example"})
    fresh = visitor.http.post("/store/ask", data=FORM)
    again = visitor.http.post("/store/ask", data=FORM)
    robot = visitor.http.post("/store/ask", data={**FORM, "website": "x", "email": "z@z.example"})
    assert len({r.headers["location"] for r in (known, fresh, again, robot)}) == 1
    assert len(asked(world)) == 1


def test_asking_is_limited_and_checked(world, visitor):
    bad = visitor.http.post("/store/ask", data={**FORM, "email": "nope"})
    assert bad.status_code == 422 and "Daisy Corner" in bad.text
    assert visitor.http.post("/store/ask", data={}).status_code == 422
    for number in range(9):
        visitor.http.post("/store/ask", data={**FORM, "email": f"q{number}@daisy.example"})
    assert len(asked(world)) == 5
    evil = {"origin": "https://evil.example"}
    assert visitor.http.post("/store/ask", data=FORM, headers=evil).status_code == 403


def test_only_the_owner_answers(world, visitor, helper):
    visitor.http.post("/store/ask", data=FORM)
    assert helper.get("/office/stores/asked/1").status_code == 403
    for who in (world.staff, world.operator):
        with pytest.raises(NotAllowed):
            accounts.decline(world.conn, who, 1, tell_them=False)
    assert "Asking for" not in helper.get("/office/stores").text


def test_renaming_a_store_and_changing_a_person(app, world, office, shop):
    at = "/office/stores/1"
    office.post(f"{at}/details", at, name="Marigold & Co", active="1")
    assert world.id("Marigold & Co") == 1
    person = world.buyer("Marigold & Co").id
    form = {"name": "Robin B", "email": "robin@marigold.example", "phone": "555-0199",
            "can_sign_in": "1", "gets_invoices": "1"}  # fmt: skip
    office.post(f"{at}/people/{person}", at, **form)
    assert shop.get("/store").status_code == 200
    office.post(f"{at}/people/{person}", at, **{**form, "email": "new@marigold.example"})
    assert shop.get("/store").status_code == 303  # a new address signs the old one out
    fresh = Browser(app, "wf_store", people.start_store(world.conn, person))
    assert fresh.get("/store").status_code == 200
    office.post(f"{at}/people/{person}", at, **{**form, "can_sign_in": ""})
    assert fresh.get("/store").status_code == 303


def test_people_stay_in_their_own_store(world, office):
    theirs = world.buyer("Foxglove Hotel").id
    at = "/office/stores/1"
    data = {"name": "X", "email": "x@x.example"}
    assert office.post(f"{at}/people/{theirs}", at, **data).status_code == 404
    assert office.post(f"{at}/people/{theirs}/invite", at).status_code == 404
    with pytest.raises(Problem, match="already belongs"):
        stores.change_contact(
            world.conn, world.owner, 1, world.buyer().id, name="R", email="jordan@foxglove.example",
            phone="", can_sign_in=True, gets_invoices=True,
        )  # fmt: skip


def test_inviting_once_a_day(world, office):
    at, person = "/office/stores/1", world.buyer().id
    for _ in range(2):
        office.post(f"{at}/people/{person}/invite", at)
    assert len(world.mail.sent) == 1


def test_a_far_away_store_waits_for_shipping(world, visitor, office):
    rules.save(world.conn, world.owner, {"delivery_area": "Sampletown to Faraway"})
    assert "Sampletown to Faraway" in visitor.get("/store/ask").text
    visitor.http.post("/store/ask", data=FORM)
    at = "/office/stores/asked/1"
    assert "Sampletown to Faraway" in office.get(at).text
    office.post(f"{at}/approve", at, **{**FORM, **OK, "method": "ship"})
    order = world.order("Daisy Corner")
    row = db.one(world.conn, "SELECT * FROM orders WHERE id = ?", order)
    assert (row["status"], row["wait_reason"]) == ("submitted", "Shipping needs to be added first")


def test_certificates_only_show_when_they_are_used(world, visitor, office):
    pages = (visitor, "/store/ask"), (office, "/office/stores"), (office, "/office/stores/4")
    for who, page in pages:
        assert "ertificate" not in who.get(page).text, page
    rules.save(world.conn, world.owner, {"auto_certificate": "ask"})
    for who, page in pages:
        assert "ertificate" in who.get(page).text, page
