"""A store's recurring orders: set one up, approve it, change it, skip it, or let it go alone."""

from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response
from starlette.datastructures import FormData

from app import db
from app.actors import Actor, Problem
from app.services import orders, recurring
from app.web import core, order_form
from app.web.core import ConnDep, StoreDep, StoreForm
from app.web.store import company_of

router = APIRouter(prefix="/store/recurring")


def _md(day: str | date) -> str:
    found = date.fromisoformat(day) if isinstance(day, str) else day
    return f"{found:%B} {found.day}"


def _shown(conn: db.Conn, one: recurring.Next) -> dict[str, Any]:
    """What one recurring order's card needs."""
    usual = recurring.cart(conn, one.row["id"], usual=True)
    return {
        "one": one,
        "usual": orders.quote(conn, one.row["company_id"], usual),
        "later": recurring.later_days(conn, one),
        "every": recurring.EVERY[one.row["every_weeks"]],
    }


@router.get("")
def listing(request: Request, conn: ConnDep, actor: StoreDep) -> Response:
    found = recurring.listing(conn, actor, company_of(actor))
    return core.page(
        request, "store/recurring.html", tab="recurring", cards=[_shown(conn, one) for one in found]
    )


@router.get("/new")
def new_page(request: Request, conn: ConnDep, actor: StoreDep, order: int = 0) -> Response:
    cart, typed = {}, {}
    if order:
        old = orders.get(conn, actor, order)
        cart = recurring.seasonal_left_out(conn, old["company_id"], orders.cart_of(conn, order))
        typed = {"location": str(old["location_id"]), "name": f"{old['location']} order"}
    return _form(request, conn, actor, cart, typed)


def _form(
    request: Request, conn: db.Conn, actor: Actor, cart: dict[int, int], typed: dict[str, str],
    *, row: db.Row | None = None, once: recurring.Next | None = None, problem: str = "",
) -> Response:  # fmt: skip
    values = order_form.values(conn, actor, company_of(actor), cart, typed, seasonal=False)
    return core.page(
        request, "store/recurring_form.html", 422 if problem else 200, tab="recurring",
        row=row, once=once, every=recurring.EVERY, problem=problem, **values,
    )  # fmt: skip


def _plan(form: FormData) -> recurring.Plan:
    return recurring.Plan(
        name=core.text(form, "name"),
        location_id=core.whole(form, "location"),
        every_weeks=core.whole(form, "every"),
        next_on=core.a_day(form, "deliver_on"),
        cart=core.cart(form),
        po_number=core.text(form, "po_number"),
    )


def _typed(form: FormData) -> dict[str, str]:
    return {**order_form.kept(form), "name": core.text(form, "name"),
            "every": core.text(form, "every")}  # fmt: skip


@router.post("/new")
def set_up(request: Request, conn: ConnDep, actor: StoreDep, form: StoreForm) -> Response:
    try:
        recurring_id = recurring.set_up(conn, actor, _plan(form))
    except Problem as problem:
        return _form(request, conn, actor, core.cart(form), _typed(form), problem=str(problem))
    if core.text(form, "alone") == "1":
        return core.go(f"/store/recurring/{recurring_id}/alone")
    return core.go(
        f"/store/recurring/{recurring_id}", "It’s set up. We’ll ask you to approve each one."
    )


@router.get("/{recurring_id}")
def one_page(request: Request, conn: ConnDep, actor: StoreDep, recurring_id: int) -> Response:
    one = recurring.look(conn, recurring.get(conn, actor, recurring_id))
    return core.page(
        request, "store/recurring.html", tab="recurring", cards=[_shown(conn, one)], single=True
    )


@router.get("/{recurring_id}/change")
def change_page(request: Request, conn: ConnDep, actor: StoreDep, recurring_id: int) -> Response:
    row = recurring.get(conn, actor, recurring_id)
    typed = {
        "location": str(row["location_id"]), "deliver_on": row["next_on"], "name": row["name"],
        "every": str(row["every_weeks"]), "po_number": row["po_number"],
    }  # fmt: skip
    cart = recurring.cart(conn, recurring_id, usual=True)
    return _form(request, conn, actor, cart, typed, row=row)


@router.post("/{recurring_id}/change")
def change(
    request: Request, conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int
) -> Response:
    row = recurring.get(conn, actor, recurring_id)
    try:
        recurring.change(conn, actor, recurring_id, _plan(form))
    except Problem as problem:
        return _form(
            request, conn, actor, core.cart(form), _typed(form), row=row, problem=str(problem)
        )
    return core.go(f"/store/recurring/{recurring_id}", "Changed, from the next order on.")


@router.get("/{recurring_id}/once")
def once_page(request: Request, conn: ConnDep, actor: StoreDep, recurring_id: int) -> Response:
    one = recurring.look(conn, recurring.get(conn, actor, recurring_id))
    return _form(
        request, conn, actor, recurring.cart(conn, recurring_id), {}, row=one.row, once=one
    )


@router.post("/{recurring_id}/once")
def once(
    request: Request, conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int
) -> Response:
    day = core.a_day(form, "day")
    try:
        recurring.change_once(conn, actor, recurring_id, day, core.cart(form))
    except Problem as problem:
        one = recurring.look(conn, recurring.get(conn, actor, recurring_id))
        return _form(
            request, conn, actor, core.cart(form), {}, row=one.row, once=one, problem=str(problem)
        )
    return core.go(
        f"/store/recurring/{recurring_id}", f"Changed for {_md(day)} only. It still needs your OK."
        if not recurring.get(conn, actor, recurring_id)["goes_alone"]
        else f"Changed for {_md(day)} only.",
    )  # fmt: skip


@router.post("/{recurring_id}/approve")
def approve(
    request: Request, conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int,
    tasks: BackgroundTasks,
) -> Response:  # fmt: skip
    day = core.a_day(form, "day")
    order_id = recurring.approve(conn, actor, recurring_id, day, core.whole(form, "seen"))
    core.kick(request, tasks)
    return core.go(f"/store/orders/{order_id}", f"Thank you! Your order for {_md(day)} is in.")


@router.post("/{recurring_id}/skip")
def skip(conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int) -> Response:
    day = core.a_day(form, "day")
    following = recurring.skip(conn, actor, recurring_id, day)
    return core.go("/store/recurring", f"{_md(day)} is skipped. Next is {_md(following)}.")


@router.get("/{recurring_id}/alone")
def alone_page(request: Request, conn: ConnDep, actor: StoreDep, recurring_id: int) -> Response:
    """The page behind the red button. It shows exactly what the store is agreeing to."""
    one = recurring.look(conn, recurring.get(conn, actor, recurring_id))
    return core.page(request, "store/alone.html", tab="recurring", **_shown(conn, one))


@router.post("/{recurring_id}/alone")
def alone(conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int) -> Response:
    recurring.let_go_alone(conn, actor, recurring_id, True, core.whole(form, "seen"))
    return core.go(f"/store/recurring/{recurring_id}", "Done. It goes by itself from now on.")


@router.post("/{recurring_id}/ask")
def ask(conn: ConnDep, actor: StoreDep, _form: StoreForm, recurring_id: int) -> Response:
    recurring.let_go_alone(conn, actor, recurring_id, False)
    return core.go(f"/store/recurring/{recurring_id}", "We’ll ask you to approve each one again.")


@router.post("/{recurring_id}/pause")
def pause(conn: ConnDep, actor: StoreDep, form: StoreForm, recurring_id: int) -> Response:
    on = core.text(form, "on") == "1"
    recurring.pause(conn, actor, recurring_id, on)
    return core.go(f"/store/recurring/{recurring_id}", "It’s on again." if on else "Paused.")


@router.post("/{recurring_id}/stop")
def stop(conn: ConnDep, actor: StoreDep, _form: StoreForm, recurring_id: int) -> Response:
    recurring.stop(conn, actor, recurring_id)
    return core.go("/store/recurring", "Stopped. Orders you already approved still come.")
