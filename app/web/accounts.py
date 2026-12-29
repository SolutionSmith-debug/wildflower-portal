"""Asking for a wholesale account, and the owner's answer."""

from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from starlette.datastructures import FormData

from app import clock, db, money
from app.actors import Problem, require
from app.services import accounts, people, rules, stores
from app.web import core
from app.web.core import ConnDep, OfficeDep, OfficeForm

router = APIRouter()
FIELDS = ("store", "contact", "email", "phone", "address", "cert_number", "cert_year", "message")


def _ask(form: FormData) -> accounts.Ask:
    year = core.text(form, "cert_year")
    return accounts.Ask(
        store=core.text(form, "store"), contact=core.text(form, "contact"),
        email=core.text(form, "email"), phone=core.text(form, "phone"),
        address=core.text(form, "address"), cert_number=core.text(form, "cert_number"),
        cert_year=core.whole(form, "cert_year") if year else None,
        message=core.text(form, "message"),
    )  # fmt: skip


@router.get("/store/ask")
def ask_page(request: Request, conn: ConnDep) -> Response:
    return core.page(request, "store/ask.html", typed={})


@router.post("/store/ask")
async def ask(request: Request, tasks: BackgroundTasks) -> Response:
    """Open to anyone, so it's limited, and it never says whether an address is known."""
    form = await request.form(max_files=0, max_fields=15)
    done = core.go("/store/asked")
    if core.text(form, "website"):  # people can't see this box, but robots fill it in
        return done
    try:
        wanted = accounts.checked(_ask(form))
    except Problem as problem:
        return _again(request, form, str(problem))
    tasks.add_task(_save, core.portal(request), core.client_ip(request), wanted)
    return done


def _again(request: Request, form: FormData, problem: str) -> Response:
    typed = {name: core.text(form, name)[:1000] for name in FIELDS}
    request.state.conn = db.connect(core.portal(request).config.db_path)
    try:
        return core.page(request, "store/ask.html", 422, typed=typed, problem=problem)
    finally:
        request.state.conn.close()


def _save(portal: core.Portal, ip: str, wanted: accounts.Ask) -> None:
    conn = db.connect(portal.config.db_path)
    try:
        people.throttle(conn, f"ask-ip:{ip}", 5, timedelta(hours=1))
        people.throttle(conn, "ask", 60, timedelta(days=1))
        accounts.save(conn, portal.config.base_url, wanted)
    except people.TooMany:
        return
    finally:
        conn.close()
    portal.work()


@router.get("/store/asked")
def asked(request: Request, conn: ConnDep) -> Response:
    return core.page(request, "store/asked.html")


# ---- the owner's side


@router.get("/office/stores/asked/{request_id}")
def look(request: Request, conn: ConnDep, actor: OfficeDep, request_id: int) -> Response:
    row = accounts.get(conn, actor, request_id)
    typed = {name: row[name] if row[name] is not None else "" for name in FIELDS}
    return _page(request, conn, row, typed)


def _page(
    request: Request, conn: db.Conn, row: db.Row, typed: dict[str, object], problem: str = ""
) -> Response:
    lists = db.rows(conn, "SELECT * FROM price_lists ORDER BY is_default DESC, name")
    return core.page(
        request, "office/asked.html", 422 if problem else 200, tab="stores", ask=row, typed=typed,
        problem=problem, lists=lists, terms=rules.get(conn, "default_terms_days"),
        sizes=db.rows(conn, "SELECT * FROM sizes ORDER BY sort"), year=clock.today().year,
        prices={
            (price["price_list_id"], price["size_id"]): price["cents"]
            for price in db.rows(conn, "SELECT * FROM list_prices")
        },
    )  # fmt: skip


@router.post("/office/stores/asked/{request_id}/approve")
def approve(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, request_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    row = accounts.get(conn, actor, request_id)
    require(actor, "approve")
    try:
        with db.tx(conn):
            limit = core.text(form, "limit")
            deal = accounts.Deal(
                price_list_id=core.whole(form, "price_list"), terms_days=core.whole(form, "terms"),
                trusted=core.text(form, "trusted") == "1",
                limit_cents=money.parse(limit) if limit else 0,
            )  # fmt: skip
            company_id = accounts.approve(conn, actor, request_id, _ask(form), deal)
            save_own_prices(conn, actor, form, company_id)
            person = stores.contacts(conn, actor, company_id)[0]
            base = core.portal(request).config.base_url
            accounts.welcome(conn, actor, base, company_id, person["id"])
    except (Problem, money.BadAmount) as problem:
        if row["status"] != "new":
            raise
        typed: dict[str, object] = {name: core.text(form, name) for name in form}
        return _page(request, conn, row, typed, str(problem))
    core.kick(request, tasks)
    return core.go(f"/office/stores/{company_id}", "Approved. They’ve been emailed how to sign in.")


def save_own_prices(conn: db.Conn, actor: OfficeDep, form: FormData, company_id: int) -> None:
    """Each size follows the price list, has a price of its own, or isn't offered."""
    for size in db.rows(conn, "SELECT id, name FROM sizes"):
        choice, amount = core.text(form, f"c{size['id']}"), core.text(form, f"a{size['id']}")
        if choice == "own" and not amount:
            raise Problem(f"Type a price for {size['name']}.")
        cents = money.parse(amount) if choice == "own" else None
        stores.set_own_price(conn, actor, company_id, size["id"], choice, cents)


@router.post("/office/stores/asked/{request_id}/decline")
def decline(
    request: Request, conn: ConnDep, actor: OfficeDep, form: OfficeForm, request_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    tell = core.text(form, "tell_them") == "1"
    accounts.decline(conn, actor, request_id, tell_them=tell)
    core.kick(request, tasks)
    return core.go("/office/stores", "Declined, and emailed." if tell else "Declined.")


@router.post("/office/stores/{company_id}/people/{contact_id}/invite")
def invite(
    request: Request, conn: ConnDep, actor: OfficeDep, _form: OfficeForm, company_id: int,
    contact_id: int, tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    base = core.portal(request).config.base_url
    sent = accounts.welcome(conn, actor, base, company_id, contact_id)
    core.kick(request, tasks)
    words = "Emailed them how to sign in." if sent else "They were already emailed today."
    return core.go(f"/office/stores/{company_id}", words)


@router.post("/office/stores/{company_id}/people/{contact_id}")
def change_person(
    conn: ConnDep, actor: OfficeDep, form: OfficeForm, company_id: int, contact_id: int
) -> Response:
    stores.change_contact(
        conn, actor, company_id, contact_id, name=core.text(form, "name")[:80],
        email=core.text(form, "email"), phone=core.text(form, "phone")[:40],
        can_sign_in=core.text(form, "can_sign_in") == "1",
        gets_invoices=core.text(form, "gets_invoices") == "1",
    )  # fmt: skip
    return core.go(f"/office/stores/{company_id}", "Saved.")
