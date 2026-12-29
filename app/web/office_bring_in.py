"""Bringing in stores from QuickBooks: pick them, check them, add them."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.datastructures import FormData

from app import db
from app.actors import Actor, Problem, require
from app.integrations.books import BookCustomer, BooksError
from app.services import bring_in, rules
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm, PortalDep

router = APIRouter(prefix="/office/bring-in")
FIELDS = (
    "name", "contact", "email", "bill_emails", "phone", "address", "billing_address",
    "price_list", "terms", "method",
)  # fmt: skip


def _waiting(portal: core.Portal, conn: db.Conn, actor: Actor) -> list[BookCustomer]:
    require(actor, "manage")
    try:
        return bring_in.waiting(conn, actor, portal.connection.books(conn))
    except BooksError as error:
        raise Problem(str(error)) from error


def _ids(form: FormData) -> set[str]:
    """Ticked boxes are named b0, b1 and so on, and each holds a QuickBooks ID."""
    names = [name for name in form if name.startswith("b") and name[1:].isdigit()]
    return {core.text(form, name)[:60] for name in names}


@router.get("")
def pick(request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep) -> Response:
    found = _waiting(portal, conn, actor)
    here = bring_in.namesakes(conn, found)
    return core.page(
        request, "office/bring_in.html", tab="stores", most=bring_in.MOST, since=bring_in.since(),
        same=[(one, here[one.books_id]) for one in found if one.books_id in here],
        recent=[one for one in found if one.last_invoice and one.books_id not in here],
        older=[one for one in found if not one.last_invoice and one.books_id not in here],
    )  # fmt: skip


@router.post("/tie/{company_id}")
def tie(
    portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int
) -> Response:
    here = bring_in.namesakes(conn, _waiting(portal, conn, actor))
    books_id = core.text(form, "books_id")
    if here.get(books_id) != company_id:
        raise Problem("That store changed. Please look again.")
    bring_in.tie(conn, actor, company_id, books_id)
    return core.go("/office/bring-in", "Done. Its invoices go to that QuickBooks customer.")


@router.post("/check")
def check(
    request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm
) -> Response:
    chosen = bring_in.picked(_waiting(portal, conn, actor), _ids(form))
    usual = rules.get(conn, "default_terms_days")
    typed = [
        {
            "books_id": one.books_id, "name": one.name, "contact": one.contact,
            "email": one.emails[0] if one.emails else "", "bill_emails": ", ".join(one.emails[1:]),
            "phone": one.phone, "address": one.address, "billing_address": one.billing_address,
            "terms": usual if one.terms_days is None else one.terms_days, "method": "hand",
        }
        for one in chosen
    ]  # fmt: skip
    return _check_page(request, conn, typed)


def _check_page(
    request: Request, conn: db.Conn, typed: list[dict[str, object]], problem: str = ""
) -> Response:
    return core.page(
        request, "office/bring_in_check.html", 422 if problem else 200, tab="stores",
        typed=typed, problem=problem,
        lists=db.rows(conn, "SELECT * FROM price_lists ORDER BY is_default DESC, name"),
    )  # fmt: skip


@router.post("/add")
def add(
    request: Request, portal: PortalDep, conn: ConnDep, actor: OfficeDep, form: OfficeForm
) -> Response:
    typed: list[dict[str, object]] = []
    for place in range(bring_in.MOST):
        if books_id := core.text(form, f"b{place}")[:60]:
            row = {field: core.text(form, f"{field}{place}")[:500] for field in FIELDS}
            typed.append({"books_id": books_id, **row})
    if not typed:
        raise Problem("Pick at least one store.")
    try:
        new = [_new(row) for row in typed]
        count = bring_in.add(conn, actor, portal.connection.books(conn), new)
    except (Problem, BooksError) as problem:
        return _check_page(request, conn, typed, str(problem))
    words = "1 store added." if count == 1 else f"{count} stores added."
    return core.go("/office/stores", f"{words} Nobody was emailed.")


def _new(row: dict[str, object]) -> bring_in.New:
    values = {key: str(value) for key, value in row.items()}
    if not (values["terms"].isdecimal() and values["price_list"].isdecimal()):
        raise Problem(f"{values['name']}: Pick a price list and the days to pay.")
    return bring_in.New(
        books_id=values["books_id"], name=values["name"][:100], contact=values["contact"][:80],
        email=values["email"], bill_emails=values["bill_emails"], phone=values["phone"][:40],
        address=values["address"], billing_address=values["billing_address"],
        price_list_id=int(values["price_list"][:9]), terms_days=int(values["terms"][:9]),
        method=values["method"],
    )  # fmt: skip
