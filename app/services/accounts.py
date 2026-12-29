"""Stores asking for a wholesale account. Nobody can order until the owner approves them."""

from __future__ import annotations

from dataclasses import dataclass

from app import audit, clock, db
from app.actors import Actor, NotFound, Problem, require
from app.services import letters, mailer, rules, stores


@dataclass(frozen=True)
class Ask:
    """What a store types on the public form. Nothing in it is trusted."""

    store: str
    contact: str
    email: str
    phone: str
    address: str
    cert_number: str = ""
    cert_year: int | None = None
    message: str = ""


@dataclass(frozen=True)
class Deal:
    """What the owner decides when approving."""

    price_list_id: int
    terms_days: int
    method: str = "hand"  # or ship, when it's too far to deliver


def checked(ask: Ask) -> Ask:
    """Tidy what was typed, or say what's missing."""
    needed = {
        "store’s name": ask.store,
        "name": ask.contact,
        "phone number": ask.phone,
        "delivery address": ask.address,
    }
    for words, value in needed.items():
        if not value.strip():
            raise Problem(f"Please add your {words}.")
    if ask.cert_year is not None and not 2000 <= ask.cert_year <= 2100:
        raise Problem("The certificate year should look like 2027.")
    return Ask(
        store=" ".join(ask.store.split())[:100],
        contact=" ".join(ask.contact.split())[:80],
        email=stores.clean_email(ask.email),
        phone=" ".join(ask.phone.split())[:40],
        address=ask.address.strip()[:300],
        cert_number=ask.cert_number.strip()[:40],
        cert_year=ask.cert_year,
        message=ask.message.strip()[:1000],
    )


def save(conn: db.Conn, base_url: str, ask: Ask) -> None:
    """Keep a request once. The page says the same thing whether or not we know the address."""
    with db.tx(conn):
        known = db.one(conn, "SELECT 1 FROM contacts WHERE email = ? AND active", ask.email)
        waiting = db.one(
            conn, "SELECT 1 FROM account_requests WHERE email = ? AND status = 'new'", ask.email
        )
        if known or waiting:
            return
        request_id = db.insert(
            conn,
            "account_requests",
            store=ask.store,
            contact=ask.contact,
            email=ask.email,
            phone=ask.phone,
            address=ask.address,
            cert_number=ask.cert_number,
            cert_year=ask.cert_year,
            message=ask.message,
            created_at=clock.stamp(),
        )
        owners = [
            row["email"]
            for row in db.rows(conn, "SELECT email FROM users WHERE role = 'owner' AND active")
        ]
        if owners and rules.mode(conn, "request") != rules.OFF:
            letter = letters.account_asked(conn, base_url, ask.store, request_id)
            mailer.queue(conn, f"request:{request_id}", "request", letter, to=owners)


def waiting(conn: db.Conn, actor: Actor) -> list[db.Row]:
    require(actor, "manage")
    return db.rows(conn, "SELECT * FROM account_requests WHERE status = 'new' ORDER BY id")


def get(conn: db.Conn, actor: Actor, request_id: int) -> db.Row:
    require(actor, "manage")
    row = db.one(conn, "SELECT * FROM account_requests WHERE id = ?", request_id)
    if not row:
        raise NotFound
    return row


def _new(conn: db.Conn, actor: Actor, request_id: int) -> db.Row:
    require(actor, "approve")
    row = get(conn, actor, request_id)
    if row["status"] != "new":
        raise Problem("This request was already handled.")
    return row


def approve(conn: db.Conn, actor: Actor, request_id: int, ask: Ask, deal: Deal) -> int:
    """Turn a request into a store. Call `welcome` once its own prices are set."""
    with db.tx(conn):
        _new(conn, actor, request_id)
        ask = checked(ask)
        if deal.method not in {"hand", "ship"}:
            raise Problem("Say how orders get there.")
        company_id = stores.add(
            conn,
            actor,
            name=ask.store,
            contact=ask.contact,
            email=ask.email,
            address=ask.address,
            price_list_id=deal.price_list_id,
            terms_days=deal.terms_days,
            phone=ask.phone,
        )
        stores.change(
            conn,
            actor,
            company_id,
            cert_number=ask.cert_number,
            cert_year=ask.cert_year,
        )
        [place] = stores.locations(conn, actor, company_id)
        stores.change_location(conn, actor, company_id, place["id"], method=deal.method)
        _handled(conn, request_id, "approved", company_id)
    return company_id


def decline(conn: db.Conn, actor: Actor, request_id: int, *, tell_them: bool) -> None:
    with db.tx(conn):
        row = _new(conn, actor, request_id)
        _handled(conn, request_id, "declined", None)
        if tell_them:
            letter = letters.account_declined(conn, row["store"])
            mailer.queue(conn, f"declined:{request_id}", "declined", letter, to=[row["email"]])
        audit.write(
            conn, actor, "declined", "request", request_id, f"{row['store']}’s request declined"
        )


def _handled(conn: db.Conn, request_id: int, status: str, company_id: int | None) -> None:
    db.update(
        conn,
        "account_requests",
        request_id,
        status=status,
        company_id=company_id,
        handled_at=clock.stamp(),
    )


def welcome(conn: db.Conn, actor: Actor, base_url: str, company_id: int, contact_id: int) -> bool:
    """Email someone how to sign in. At most once a day. False if it already went out today."""
    require(actor, "send")
    with db.tx(conn):
        company = stores.get(conn, actor, company_id)
        person = stores.contact(conn, actor, company_id, contact_id)
        if not person["can_sign_in"] or not company["active"]:
            raise Problem("Let this person sign in first, then invite them.")
        sent = mailer.queue(
            conn,
            f"welcome:{contact_id}:{clock.today()}",
            "welcome",
            letters.welcome(conn, base_url, company["name"], person["name"], person["email"]),
            to=[person["email"]],
            company_id=company_id,
        )
        if sent:
            audit.write(
                conn,
                actor,
                "invited",
                "contact",
                contact_id,
                f"{person['name']} at {company['name']} invited",
                company_id=company_id,
            )
    return sent is not None
