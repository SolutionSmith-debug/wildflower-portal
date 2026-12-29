"""Recurring orders. A store approves each one, unless it has chosen to let them go alone.

The store's choice only covers the store's own approval. Every order still goes through the
same rules as any other, so the office can still be asked to look at it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta

from app import audit, clock, db
from app.actors import SYSTEM, Actor, NotFound, Problem, require, scope
from app.services import calendar, catalog, jobs, letters, mailer, orders, rules, stores

MOST = 20  # recurring orders for one store
EVERY = {1: "Every week", 2: "Every 2 weeks", 4: "Every 4 weeks"}
GOES_AT = 18  # 6 pm on the last day to order


@dataclass(frozen=True)
class Plan:
    """What a store wants each time."""

    name: str
    location_id: int
    every_weeks: int
    next_on: date
    cart: Mapping[int, int]
    po_number: str = ""


@dataclass(frozen=True)
class Next:
    """The coming delivery of one recurring order, at today's prices."""

    row: db.Row
    quote: orders.Quote
    order_by: date
    changed_once: bool
    asking: bool
    dearer: bool

    @property
    def day(self) -> date:
        return date.fromisoformat(self.row["next_on"])

    @property
    def ounces(self) -> int:
        return sum(line.offer.ounces_per_case * line.cases for line in self.quote.lines)

    @property
    def goes_alone(self) -> bool:
        """The store must have seen these prices, and everything has to be available."""
        return bool(self.row["goes_alone"]) and not (
            self.quote.missing or self.dearer or self.row["problem"]
        )


def _buyer(actor: Actor) -> int:
    """Only the store itself decides about its recurring orders."""
    if actor.kind != "store" or actor.company_id is None:
        raise NotFound
    return actor.company_id


def get(conn: db.Conn, actor: Actor, recurring_id: int) -> db.Row:
    row = db.one(
        conn,
        "SELECT r.*, c.name company, c.active company_active, l.name location, l.address"
        " FROM recurring r JOIN companies c ON c.id = r.company_id"
        " JOIN locations l ON l.id = r.location_id WHERE r.id = ? AND r.status != 'stopped'",
        recurring_id,
    )
    if not row:
        raise NotFound
    if actor.kind not in {"store", "system"}:
        require(actor, "enter_orders")
    scope(actor, row["company_id"])
    return row


def cart(conn: db.Conn, recurring_id: int, *, usual: bool = False) -> dict[int, int]:
    """The change made for the next delivery, if there is one. Otherwise the usual order."""
    found = _lines(conn, recurring_id, 0 if usual else 1) or _lines(conn, recurring_id, 0)
    return {row["product_id"]: row["cases"] for row in found}


def _lines(conn: db.Conn, recurring_id: int, just_once: int) -> list[db.Row]:
    return db.rows(
        conn,
        "SELECT * FROM recurring_lines WHERE recurring_id = ? AND just_once = ?",
        recurring_id,
        just_once,
    )


def look(conn: db.Conn, row: db.Row) -> Next:
    once = _lines(conn, row["id"], 1)
    lines = once or _lines(conn, row["id"], 0)
    quote = orders.quote(
        conn, row["company_id"], {line["product_id"]: line["cases"] for line in lines}
    )
    seen = {line["product_id"]: line["case_cents"] for line in lines}
    order_by = calendar.order_by(conn, date.fromisoformat(row["next_on"]))
    ahead = timedelta(days=int(rules.get(conn, "recurring_ask_days")))
    return Next(
        row=row,
        quote=quote,
        order_by=order_by,
        changed_once=bool(once),
        asking=row["status"] == "on" and order_by - ahead <= clock.today() <= order_by,
        dearer=any(line.offer.cents > seen[line.offer.product_id] for line in quote.lines),
    )


def listing(conn: db.Conn, actor: Actor, company_id: int | None = None) -> list[Next]:
    """Every recurring order the actor may see, the soonest first."""
    if company_id is None:
        require(actor, "enter_orders")
    else:
        scope(actor, company_id)
    return [
        look(conn, row)
        for row in db.rows(
            conn,
            "SELECT r.*, c.name company, c.active company_active, l.name location, l.address"
            " FROM recurring r JOIN companies c ON c.id = r.company_id"
            " JOIN locations l ON l.id = r.location_id"
            " WHERE r.status != 'stopped' AND (?1 IS NULL OR r.company_id = ?1)"
            " ORDER BY r.status = 'paused', r.next_on, c.name, r.id",
            company_id,
        )
    ]


def waiting(found: list[Next]) -> list[Next]:
    """The ones that won't go unless the store approves them."""
    return [one for one in found if one.asking and not one.goes_alone]


def last_missed(conn: db.Conn, actor: Actor, company_id: int) -> list[db.Row]:
    scope(actor, company_id)
    since = (clock.today() - timedelta(days=7)).isoformat()
    return db.rows(
        conn,
        "SELECT d.deliver_on, r.name FROM recurring_days d JOIN recurring r"
        " ON r.id = d.recurring_id WHERE r.company_id = ? AND d.outcome = 'missed'"
        " AND d.deliver_on >= ? ORDER BY d.deliver_on",
        company_id,
        since,
    )


def coming(conn: db.Conn, one: Next, last: date) -> list[tuple[date, int, bool]]:
    """Each delivery up to `last`: the day, its ounces, and whether it goes by itself."""
    found, day, ounces, alone = [], one.day, one.ounces, one.goes_alone
    usual = orders.quote(conn, one.row["company_id"], cart(conn, one.row["id"], usual=True))
    while day <= last:
        found.append((day, ounces, alone))
        ounces = sum(line.offer.ounces_per_case * line.cases for line in usual.lines)
        day = calendar.on_or_after(conn, day + timedelta(weeks=one.row["every_weeks"]))
    return found


def later_days(conn: db.Conn, one: Next, count: int = 3) -> list[date]:
    days, day = [], one.day
    for _ in range(count):
        day = calendar.on_or_after(conn, day + timedelta(weeks=one.row["every_weeks"]))
        days.append(day)
    return days


# ---- what a store can do


def _check(conn: db.Conn, actor: Actor, company_id: int, wanted: Mapping[int, int]) -> orders.Quote:
    if not stores.get(conn, actor, company_id)["active"]:
        raise Problem("This store’s account is paused. Please get in touch.")
    quote = orders.quote(conn, company_id, wanted)
    seasonal = [line.offer.flavor for line in quote.lines if line.offer.batch_id]
    if seasonal:
        raise Problem(f"Seasonal flavors can’t repeat: {', '.join(sorted(set(seasonal)))}.")
    if quote.missing:
        raise Problem(f"Not available right now: {', '.join(quote.missing)}.")
    orders.check_minimum(conn, quote)
    return quote


def _save_lines(conn: db.Conn, recurring_id: int, quote: orders.Quote, just_once: int) -> None:
    conn.execute(
        "DELETE FROM recurring_lines WHERE recurring_id = ? AND just_once = ?",
        (recurring_id, just_once),
    )
    for line in quote.lines:
        db.insert(
            conn,
            "recurring_lines",
            recurring_id=recurring_id,
            just_once=just_once,
            product_id=line.offer.product_id,
            cases=line.cases,
            case_cents=line.offer.cents,
        )


def _fields(conn: db.Conn, actor: Actor, company_id: int, plan: Plan) -> dict[str, object]:
    if not plan.name.strip():
        raise Problem("Give this order a name, such as Main shop weekly.")
    if plan.every_weeks not in EVERY:
        raise Problem("Pick how often it goes.")
    if plan.location_id not in {row["id"] for row in stores.locations(conn, actor, company_id)}:
        raise Problem("Pick one of this store’s delivery locations.")
    calendar.check(conn, plan.next_on)
    return {
        "name": plan.name.strip()[:60],
        "location_id": plan.location_id,
        "every_weeks": plan.every_weeks,
        "next_on": plan.next_on.isoformat(),
        "po_number": plan.po_number.strip()[:60],
    }


def _log(conn: db.Conn, actor: Actor, row: db.Row, action: str, words: str) -> None:
    audit.write(conn, actor, action, "recurring", row["id"], words, company_id=row["company_id"])


def set_up(conn: db.Conn, actor: Actor, plan: Plan) -> int:
    """Always starts by asking. Letting it go alone is a separate, confirmed step."""
    company_id = _buyer(actor)
    with db.tx(conn):
        have = "SELECT COUNT(*) FROM recurring WHERE company_id = ? AND status != 'stopped'"
        if db.value(conn, have, company_id) >= MOST:
            raise Problem(f"{MOST} is the most you can have. Stop one first.")
        fields = _fields(conn, actor, company_id, plan)
        quote = _check(conn, actor, company_id, plan.cart)
        recurring_id = db.insert(
            conn,
            "recurring",
            company_id=company_id,
            created_by=actor.name,
            created_at=clock.stamp(),
            **fields,
        )
        _save_lines(conn, recurring_id, quote, 0)
        row = get(conn, actor, recurring_id)
        _log(conn, actor, row, "set_up", f"{row['company']} set up a recurring order")
    return recurring_id


def change(conn: db.Conn, actor: Actor, recurring_id: int, plan: Plan) -> None:
    """Change every order from now on. A change made for one delivery is dropped."""
    company_id = _buyer(actor)
    with db.tx(conn):
        row = get(conn, actor, recurring_id)
        quote = _check(conn, actor, company_id, plan.cart)
        fields = _fields(conn, actor, company_id, plan)
        if db.one(
            conn,
            "SELECT 1 FROM recurring_days WHERE recurring_id = ? AND deliver_on = ?",
            recurring_id,
            fields["next_on"],
        ):
            raise Problem("That delivery is already settled. Pick a later day.")
        db.update(conn, "recurring", recurring_id, problem="", **fields)
        _save_lines(conn, recurring_id, quote, 0)
        _save_lines(conn, recurring_id, orders.Quote(), 1)
        _log(conn, actor, row, "changed", f"{row['company']} changed a recurring order")


def _still_open(conn: db.Conn, actor: Actor, recurring_id: int, day: date) -> Next:
    """The page names the delivery it's about, so an old page can't act on the next one."""
    one = look(conn, get(conn, actor, recurring_id))
    if one.row["status"] != "on":
        raise Problem("This recurring order is paused. Start it again first.")
    if one.day != day:
        raise Problem("That delivery is already settled. Here’s the next one.")
    if clock.today() > one.order_by:
        raise Problem("The cutoff for that delivery has passed.")
    return one


def change_once(
    conn: db.Conn, actor: Actor, recurring_id: int, day: date, wanted: Mapping[int, int]
) -> None:
    company_id = _buyer(actor)
    with db.tx(conn):
        one = _still_open(conn, actor, recurring_id, day)
        _save_lines(conn, recurring_id, _check(conn, actor, company_id, wanted), 1)
        db.update(conn, "recurring", recurring_id, problem="")
        _log(conn, actor, one.row, "changed", f"{one.row['company']} changed one delivery")


def approve(conn: db.Conn, actor: Actor, recurring_id: int, day: date, seen_cents: int) -> int:
    """Send this delivery's order. It has to come to the total the store was looking at."""
    _buyer(actor)
    with db.tx(conn):
        settled = db.one(
            conn,
            "SELECT order_id FROM recurring_days WHERE recurring_id = ? AND deliver_on = ?"
            " AND order_id IS NOT NULL",
            get(conn, actor, recurring_id)["id"],
            day.isoformat(),
        )
        if settled:  # pressed twice
            return int(settled["order_id"])
        one = _still_open(conn, actor, recurring_id, day)
        if one.quote.cents != seen_cents:
            raise Problem("The price or what’s available just changed. Check it again.")
        order_id = _place(conn, actor, one)
        _remember_prices(conn, one)
        _settle(conn, one, "approved", order_id)
        _log(conn, actor, one.row, "approved", f"{one.row['company']} approved a recurring order")
    return order_id


def _place(conn: db.Conn, actor: Actor, one: Next) -> int:
    return orders.place(
        conn,
        actor,
        orders.Request(
            company_id=one.row["company_id"],
            location_id=one.row["location_id"],
            deliver_on=one.day,
            cart={line.offer.product_id: line.cases for line in one.quote.lines},
            submit_key=f"recurring-{one.row['id']}-{one.row['next_on']}",
            po_number=one.row["po_number"],
        ),
        recurring_id=one.row["id"],
    )


def _remember_prices(conn: db.Conn, one: Next) -> None:
    for line in one.quote.lines:
        conn.execute(
            "UPDATE recurring_lines SET case_cents = ? WHERE recurring_id = ? AND product_id = ?",
            (line.offer.cents, one.row["id"], line.offer.product_id),
        )


def _settle(conn: db.Conn, one: Next, outcome: str, order_id: int | None = None) -> None:
    """Write down what happened to this delivery, and move on to the next."""
    db.insert(
        conn,
        "recurring_days",
        recurring_id=one.row["id"],
        deliver_on=one.row["next_on"],
        outcome=outcome,
        order_id=order_id,
        created_at=clock.stamp(),
    )
    following = calendar.on_or_after(conn, one.day + timedelta(weeks=one.row["every_weeks"]))
    db.update(conn, "recurring", one.row["id"], next_on=following.isoformat(), problem="")
    _save_lines(conn, one.row["id"], orders.Quote(), 1)
    conn.execute(
        "UPDATE emails SET state = 'dropped' WHERE key LIKE ? AND state IN ('held','queued')",
        (f"recurring:{one.row['id']}:{one.row['next_on']}%",),
    )


def skip(conn: db.Conn, actor: Actor, recurring_id: int, day: date) -> date:
    """Skip one delivery. Gives back the next day."""
    _buyer(actor)
    with db.tx(conn):
        one = _still_open(conn, actor, recurring_id, day)
        _settle(conn, one, "skipped")
        _log(conn, actor, one.row, "skipped", f"{one.row['company']} skipped a recurring order")
        return date.fromisoformat(get(conn, actor, recurring_id)["next_on"])


def let_go_alone(
    conn: db.Conn, actor: Actor, recurring_id: int, alone: bool, seen_cents: int = 0
) -> None:
    """The red button. The store has just been shown the order, its price and how often it goes."""
    company_id = _buyer(actor)
    with db.tx(conn):
        row = get(conn, actor, recurring_id)
        if alone:
            usual = _check(conn, actor, company_id, cart(conn, recurring_id, usual=True))
            if usual.cents != seen_cents:
                raise Problem("The price just changed. Check it again.")
            _save_lines(conn, recurring_id, usual, 0)
        db.update(conn, "recurring", recurring_id, goes_alone=int(alone), problem="")
        words = "turned approvals off for" if alone else "turned approvals back on for"
        action = "approvals_off" if alone else "approvals_on"
        _log(conn, actor, row, action, f"{row['company']} {words} a recurring order")


def pause(conn: db.Conn, actor: Actor, recurring_id: int, on: bool) -> None:
    _buyer(actor)
    with db.tx(conn):
        row = get(conn, actor, recurring_id)
        fields: dict[str, object] = {"status": "on" if on else "paused", "problem": ""}
        if on:
            first = calendar.upcoming(conn, 1)[0].day
            later = max(date.fromisoformat(row["next_on"]), first)
            fields["next_on"] = _free_day(conn, recurring_id, later).isoformat()
        db.update(conn, "recurring", recurring_id, **fields)
        word = "started" if on else "paused"
        _log(conn, actor, row, word, f"{row['company']} {word} a recurring order")


def _free_day(conn: db.Conn, recurring_id: int, day: date) -> date:
    """The first delivery day from here on that hasn't been settled yet."""
    day = calendar.on_or_after(conn, day)
    while db.one(
        conn,
        "SELECT 1 FROM recurring_days WHERE recurring_id = ? AND deliver_on = ?",
        recurring_id,
        day.isoformat(),
    ):
        day = calendar.on_or_after(conn, day + timedelta(days=1))
    return day


def stop(conn: db.Conn, actor: Actor, recurring_id: int) -> None:
    _buyer(actor)
    with db.tx(conn):
        row = get(conn, actor, recurring_id)
        db.update(conn, "recurring", recurring_id, status="stopped")
        _log(conn, actor, row, "stopped", f"{row['company']} stopped a recurring order")


# ---- what the office can do


def remind(conn: db.Conn, actor: Actor, recurring_id: int, base_url: str) -> None:
    """Nudge a store that hasn't approved yet, at most once a day."""
    require(actor, "send")
    with db.tx(conn):
        one = look(conn, get(conn, actor, recurring_id))
        if one not in waiting([one]):
            raise Problem("This one isn’t waiting on the store.")
        sent = _ask(conn, one, base_url, f":nudge:{clock.today()}", nudge=True)
        if sent is None:
            raise Problem("You already reminded them today.")
        _log(conn, actor, one.row, "reminded", f"{one.row['company']} reminded to approve")


def reminded_on(conn: db.Conn, one: Next) -> str | None:
    row = db.one(
        conn,
        "SELECT MAX(created_at) at FROM emails WHERE key LIKE ? AND state != 'dropped'",
        f"recurring:{one.row['id']}:{one.row['next_on']}:nudge:%",
    )
    return row["at"] if row else None


def _ask(
    conn: db.Conn,
    one: Next,
    base_url: str,
    suffix: str = "",
    *,
    nudge: bool = False,
    held: bool = False,
) -> int | None:
    key = f"recurring:{one.row['id']}:{one.row['next_on']}{suffix}"
    if db.one(conn, "SELECT 1 FROM emails WHERE key = ?", key):
        return None
    people = [
        person["email"]
        for person in stores.contacts(conn, SYSTEM, one.row["company_id"])
        if person["can_sign_in"]
    ]
    return mailer.queue(
        conn,
        key,
        "recurring",
        letters.recurring(conn, base_url, one.row, one.quote, one.order_by, nudge=nudge),
        held=held,
        to=people,
        company_id=one.row["company_id"],
    )


# ---- what happens by itself


def tick(conn: db.Conn, tools: jobs.Tools) -> None:
    """Ask stores to approve, send what goes alone, and move past what was missed."""
    for found in db.rows(
        conn,
        "SELECT r.id FROM recurring r JOIN companies c ON c.id = r.company_id"
        " WHERE r.status = 'on' AND c.active ORDER BY r.id",
    ):
        for _ in range(60):  # catches up after the server was off, one delivery at a time
            if not _step(conn, tools, found["id"]):
                break


def _step(conn: db.Conn, tools: jobs.Tools, recurring_id: int) -> bool:
    """Returns True when this delivery was settled and the next one should be looked at."""
    with db.tx(conn):
        row = get(conn, SYSTEM, recurring_id)
        if row["status"] != "on":
            return False
        real_day = _free_day(conn, recurring_id, date.fromisoformat(row["next_on"]))
        if real_day.isoformat() != row["next_on"]:  # that day was turned into a day off
            db.update(conn, "recurring", recurring_id, next_on=real_day.isoformat())
            row = get(conn, SYSTEM, recurring_id)
        one = look(conn, row)
        today = clock.today()
        due = today > one.order_by or (today == one.order_by and clock.local_now().hour >= GOES_AT)
        if one.goes_alone and due and today < one.day:
            return _go_alone(conn, one)
        if today > one.order_by:
            _settle(conn, one, "missed")
            _log(conn, SYSTEM, row, "missed", f"{row['company']} didn’t approve its order in time")
            return True
        mode = rules.mode(conn, "recurring")
        if one in waiting([one]) and mode != rules.OFF:
            _ask(conn, one, tools.config.base_url, held=mode == rules.ASK)
        return False


def _go_alone(conn: db.Conn, one: Next) -> bool:
    conn.execute("SAVEPOINT alone")
    try:
        order_id = _place(conn, SYSTEM, one)
    except Problem as problem:
        conn.execute("ROLLBACK TO alone")
        conn.execute("RELEASE alone")
        db.update(conn, "recurring", one.row["id"], problem=str(problem))
        return False
    conn.execute("RELEASE alone")
    _settle(conn, one, "alone", order_id)
    _log(conn, SYSTEM, one.row, "sent", f"{one.row['company']}’s recurring order went by itself")
    return True


def seasonal_left_out(conn: db.Conn, company_id: int, wanted: Mapping[int, int]) -> dict[int, int]:
    """The part of an order that can repeat."""
    offers = catalog.offers(conn, company_id)
    return {
        product_id: cases
        for product_id, cases in wanted.items()
        if product_id in offers and offers[product_id].batch_id is None and cases
    }
