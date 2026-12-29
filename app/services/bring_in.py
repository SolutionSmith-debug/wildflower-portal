"""Bringing in stores from QuickBooks. It only reads from there, and it emails nobody."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require
from app.integrations.books import BookCustomer, Books
from app.services import stores

MOST = 20  # at a time, so the page stays short enough to read through
YEAR = timedelta(days=365)


@dataclass(frozen=True)
class New:
    """One store as the owner checked it."""

    books_id: str
    name: str
    contact: str
    email: str
    bill_emails: str  # more people who get invoices, split by commas
    phone: str
    address: str
    billing_address: str
    price_list_id: int
    terms_days: int
    method: str


def since() -> date:
    return clock.today() - YEAR


def waiting(conn: db.Conn, actor: Actor, books: Books) -> list[BookCustomer]:
    """Customers in the books that no store here is tied to. The most recent ones come first."""
    require(actor, "manage")
    tied = {
        row["qbo_customer_id"]
        for row in db.rows(conn, "SELECT qbo_customer_id FROM companies WHERE qbo_customer_id > ''")
    }
    found = [one for one in books.customers(since()) if one.books_id not in tied]
    return sorted(
        found, key=lambda one: (-(one.last_invoice or date.min).toordinal(), one.name.lower())
    )


def namesakes(conn: db.Conn, customers: list[BookCustomer]) -> dict[str, int]:
    """Stores already here under the same name, so they're tied together and not added twice."""
    here = {
        row["name"].casefold(): row["id"]
        for row in db.rows(conn, "SELECT id, name FROM companies WHERE qbo_customer_id IS NULL")
    }
    return {
        one.books_id: here[one.name.casefold()] for one in customers if one.name.casefold() in here
    }


def picked(waiting: list[BookCustomer], books_ids: set[str]) -> list[BookCustomer]:
    if not books_ids:
        raise Problem("Pick at least one store.")
    if len(books_ids) > MOST:
        raise Problem(f"Pick up to {MOST} at a time. You can come back for the rest.")
    return [one for one in waiting if one.books_id in books_ids]


def tie(conn: db.Conn, actor: Actor, company_id: int, books_id: str) -> None:
    """Say which QuickBooks customer a store is. Its invoices go there from now on."""
    require(actor, "manage")
    with db.tx(conn):
        company = stores.get(conn, actor, company_id)
        if company["qbo_customer_id"] == books_id:
            return
        if company["qbo_customer_id"]:
            raise Problem(f"{company['name']} is already tied to another QuickBooks customer.")
        if db.one(conn, "SELECT 1 FROM companies WHERE qbo_customer_id = ?", books_id):
            raise Problem(f"{company['name']}’s QuickBooks customer is already in use.")
        db.update(conn, "companies", company_id, qbo_customer_id=books_id)
        audit.write(
            conn, actor, "tied", "company", company_id,
            f"{company['name']} tied to its QuickBooks customer", company_id=company_id,
        )  # fmt: skip


def add(conn: db.Conn, actor: Actor, books: Books, new: list[New]) -> int:
    """All of them or none, so a mistake in one never leaves half a list behind."""
    require(actor, "manage")
    known = {one.books_id for one in waiting(conn, actor, books)}
    if not {one.books_id for one in new} <= known:
        raise NotFound
    with db.tx(conn):
        for one in new:
            try:
                _add(conn, actor, one)
            except Problem as problem:
                raise Problem(f"{one.name or 'A store'}: {problem}") from problem
    return len(new)


def _add(conn: db.Conn, actor: Actor, one: New) -> None:
    if one.method not in {"hand", "ship"}:
        raise Problem("Say how orders get there.")
    company_id = stores.add(
        conn, actor, name=one.name, contact=one.contact, email=one.email, address=one.address,
        price_list_id=one.price_list_id, terms_days=one.terms_days, phone=one.phone,
    )  # fmt: skip
    if one.billing_address:
        stores.change(conn, actor, company_id, billing_address=one.billing_address)
    [place] = stores.locations(conn, actor, company_id)
    if one.method == "ship":
        stores.change_location(conn, actor, company_id, place["id"], method="ship")
    for email in filter(None, (part.strip() for part in one.bill_emails.split(","))):
        stores.add_contact(
            conn, actor, company_id, "Invoices", email, can_sign_in=False, gets_invoices=True
        )
    tie(conn, actor, company_id, one.books_id)
