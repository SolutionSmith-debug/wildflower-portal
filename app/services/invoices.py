"""Invoices. One per order, created in the books only after approval, never edited."""

from __future__ import annotations

from datetime import date, timedelta

from app import audit, clock, db, money
from app.actors import SYSTEM, Actor, NotFound, Problem, require, scope
from app.integrations.books import Bill, BillLine, Books, Posted
from app.services import jobs, letters, mailer, rules, stores


def queue(conn: db.Conn, order: db.Row, total_cents: int) -> int:
    """Called while approving. The database allows one invoice per order."""
    today = clock.today()
    by_itself = rules.mode(conn, "invoice") == rules.AUTO
    invoice_id = db.insert(
        conn,
        "invoices",
        order_id=order["id"],
        company_id=order["company_id"],
        issued_on=today.isoformat(),
        due_on=(today + timedelta(days=order["terms_days"])).isoformat(),
        total_cents=total_cents,
        balance_cents=total_cents,
        created_at=clock.stamp(),
        released_at=clock.stamp() if by_itself else None,
    )
    if by_itself:
        jobs.add(conn, "post_invoice", invoice_id)
    return invoice_id


def send(conn: db.Conn, actor: Actor, invoice_ids: list[int]) -> int:
    """The Send invoice button. The days to pay are counted from today, not from the approval."""
    require(actor, "send")
    sent = 0
    with db.tx(conn):
        for invoice_id in invoice_ids:
            invoice = get(conn, actor, invoice_id)
            if invoice["released_at"]:  # pressed twice
                continue
            if invoice["status"] != "queued":
                raise Problem("This invoice can’t be sent any more.")
            today = clock.today()
            due = today + timedelta(days=invoice["terms_days"])
            db.update(
                conn,
                "invoices",
                invoice_id,
                released_at=clock.stamp(),
                issued_on=today.isoformat(),
                due_on=due.isoformat(),
            )
            jobs.add(conn, "post_invoice", invoice_id)
            audit.write(
                conn,
                actor,
                "sent",
                "invoice",
                invoice_id,
                f"Invoice for {invoice['company']} sent",
                company_id=invoice["company_id"],
            )
            sent += 1
    return sent


def preview(conn: db.Conn, actor: Actor, invoice_id: int) -> letters.Letter:
    """The email as the store will get it. The number comes from the books once it's sent."""
    bill = dict(get(conn, actor, invoice_id))
    if not bill["released_at"]:
        bill["due_on"] = (clock.today() + timedelta(days=bill["terms_days"])).isoformat()
    return letters.invoice(conn, bill, lines(conn, bill["order_id"]))


def send_again(conn: db.Conn, actor: Actor, invoice_id: int, key: str) -> None:
    """Email the same invoice once more. The key stops a double press."""
    require(actor, "send")
    invoice = get(conn, actor, invoice_id)
    if invoice["status"] != "open" or invoice["problem"] or len(key) < 16:
        raise Problem("Only an open invoice can be sent again.")
    with db.tx(conn):
        _email(conn, invoice, f"invoice:{invoice_id}:{key[:40]}")
        audit.write(
            conn,
            actor,
            "sent",
            "invoice",
            invoice_id,
            f"Invoice {invoice['number']} sent again",
            company_id=invoice["company_id"],
        )


def unsent(conn: db.Conn, actor: Actor) -> list[db.Row]:
    """Approved orders whose invoice is waiting for the Send button."""
    require(actor, "see_money")
    return db.rows(
        conn,
        "SELECT i.*, c.name company, c.terms_days, o.deliver_on, o.delivered_at FROM invoices i"
        " JOIN companies c ON c.id = i.company_id JOIN orders o ON o.id = i.order_id"
        " WHERE i.status = 'queued' AND i.released_at IS NULL ORDER BY o.deliver_on, i.id",
    )


def for_store(conn: db.Conn, actor: Actor, company_id: int) -> list[db.Row]:
    """What a store sees: only invoices that have been sent to it and made in the books."""
    scope(actor, company_id)
    return db.rows(
        conn,
        "SELECT i.*, o.deliver_on, l.name location FROM invoices i"
        " JOIN orders o ON o.id = i.order_id JOIN locations l ON l.id = o.location_id"
        " WHERE i.company_id = ? AND i.status IN ('open','paid') AND i.number != ''"
        " ORDER BY i.status = 'paid', i.paid_at DESC, i.due_on, i.id DESC LIMIT 200",
        company_id,
    )


def get(conn: db.Conn, actor: Actor, invoice_id: int) -> db.Row:
    if actor.kind != "store":
        require(actor, "see_money")
    row = db.one(
        conn,
        "SELECT i.*, c.name company, c.billing_address, c.qbo_customer_id, c.terms_days, o.po_number,"
        " o.deliver_on, o.shipping_cents, l.name location, l.address FROM invoices i"
        " JOIN companies c ON c.id = i.company_id JOIN orders o ON o.id = i.order_id"
        " JOIN locations l ON l.id = o.location_id WHERE i.id = ?",
        invoice_id,
    )
    if not row:
        raise NotFound
    scope(actor, row["company_id"])
    return row


def lines(conn: db.Conn, order_id: int) -> list[db.Row]:
    from app.services import orders

    return orders.lines(conn, order_id)


def _bill(conn: db.Conn, invoice: db.Row) -> Bill:
    return Bill(
        marker=f"WF-INV-{invoice['id']}",
        customer_id=invoice["qbo_customer_id"],
        customer_name=invoice["company"],
        emails=stores.invoice_emails(conn, invoice["company_id"]),
        billing_address=invoice["billing_address"],
        lines=[
            BillLine(
                line["code"],
                line["qbo_item_id"],
                f"{line['flavor']}, {line['size']}",
                line["cases"],
                line["case_cents"],
            )
            for line in lines(conn, invoice["order_id"])
        ],
        shipping_cents=invoice["shipping_cents"],
        issued_on=date.fromisoformat(invoice["issued_on"]),
        due_on=date.fromisoformat(invoice["due_on"]),
        po_number=invoice["po_number"],
    )


def post(conn: db.Conn, tools: jobs.Tools, invoice_id: int) -> None:
    """Job: put the invoice in the books, then email it. Every step can be repeated safely."""
    invoice = get(conn, SYSTEM, invoice_id)
    if not invoice["released_at"] or (invoice["status"] == "void" and not invoice["books_id"]):
        return
    if not invoice["books_id"]:
        posted = tools.books.create_invoice(_bill(conn, invoice))
        _save_posted(conn, tools.books, invoice, posted)
        invoice = get(conn, SYSTEM, invoice_id)
    elif invoice["status"] == "open" and not invoice["problem"]:
        _check_again(conn, tools.books, invoice)
        invoice = get(conn, SYSTEM, invoice_id)
    if invoice["status"] == "open" and not invoice["problem"]:
        _email(conn, invoice, f"invoice:{invoice_id}")


def _check_again(conn: db.Conn, books: Books, invoice: db.Row) -> None:
    """Before emailing an invoice that had a problem, make sure the problem is really gone."""
    link = invoice["pay_link"] or books.pay_link(invoice["books_id"])
    states = books.states([invoice["books_id"]])
    total = states[0].total_cents if states else 0
    if total != _bill(conn, invoice).total_cents:
        problem = _wrong_total(books, total, _bill(conn, invoice).total_cents)
    elif not link and not invoice["no_link_ok"]:
        problem = _no_link(books)
    else:
        problem = ""
    db.update(conn, "invoices", invoice["id"], pay_link=link, problem=problem)


def _wrong_total(books: Books, theirs: int, ours: int) -> str:
    return (
        f"{books.name} has this invoice at {money.show(theirs)}, but the order comes to"
        f" {money.show(ours)}. It wasn’t emailed."
    )


def _no_link(books: Books) -> str:
    return f"{books.name} didn’t give a payment link, so this invoice wasn’t emailed."


def _save_posted(conn: db.Conn, books: Books, invoice: db.Row, posted: Posted) -> None:
    problem = ""
    if posted.total_cents != invoice["total_cents"]:
        problem = _wrong_total(books, posted.total_cents, invoice["total_cents"])
    elif not posted.pay_link:
        problem = _no_link(books)
    with db.tx(conn):
        now = get(conn, SYSTEM, invoice["id"])
        canceled = now["status"] == "void"
        db.update(
            conn,
            "invoices",
            invoice["id"],
            books_id=posted.books_id,
            number=posted.number,
            pay_link=posted.pay_link,
            status="void" if canceled else "open",
            problem="" if canceled else problem,
        )
        if posted.customer_id != now["qbo_customer_id"]:
            db.update(conn, "companies", invoice["company_id"], qbo_customer_id=posted.customer_id)
        if canceled:
            jobs.add(conn, "void_invoice", invoice["id"])
        audit.write(
            conn,
            SYSTEM,
            "invoiced",
            "invoice",
            invoice["id"],
            f"Invoice {posted.number} made for {invoice['company']}",
            company_id=invoice["company_id"],
            books_id=posted.books_id,
            total=posted.total_cents,
        )


def _email(conn: db.Conn, invoice: db.Row, key: str) -> None:
    letter = letters.invoice(conn, invoice, lines(conn, invoice["order_id"]))
    mailer.queue(
        conn,
        key,
        "invoice",
        letter,
        company_id=invoice["company_id"],
        invoice_id=invoice["id"],
    )


def send_without_link(conn: db.Conn, actor: Actor, invoice_id: int) -> None:
    """The owner's way out when QuickBooks gives no pay link."""
    require(actor, "approve")
    with db.tx(conn):
        invoice = get(conn, actor, invoice_id)
        if invoice["status"] != "open" or invoice["pay_link"]:
            raise Problem("This invoice doesn’t need that.")
        db.update(conn, "invoices", invoice_id, no_link_ok=1, problem="")
        jobs.add(conn, "post_invoice", invoice_id)
        audit.write(
            conn,
            actor,
            "allowed",
            "invoice",
            invoice_id,
            f"Invoice {invoice['number']} sent without a Pay button",
            company_id=invoice["company_id"],
        )


def void(conn: db.Conn, actor: Actor, invoice_id: int) -> None:
    require(actor, "approve")
    with db.tx(conn):
        invoice = get(conn, actor, invoice_id)
        if invoice["status"] == "void":
            return
        waiting = db.value(
            conn,
            "SELECT COUNT(*) FROM payments WHERE invoice_id = ? AND removed_at IS NULL",
            invoice_id,
        )
        if waiting or invoice["balance_cents"] != invoice["total_cents"]:
            raise Problem("Money has already come in for this invoice. Sort that out in the books.")
        db.update(conn, "invoices", invoice_id, status="void", balance_cents=0, problem="")
        mailer.drop_for_invoice(conn, invoice_id)
        if invoice["books_id"]:
            jobs.add(conn, "void_invoice", invoice_id)
        audit.write(
            conn,
            actor,
            "voided",
            "invoice",
            invoice_id,
            f"Invoice {invoice['number'] or 'for ' + invoice['company']} voided",
            company_id=invoice["company_id"],
        )


def post_void(conn: db.Conn, tools: jobs.Tools, invoice_id: int) -> None:
    """Job: void it in the books too."""
    invoice = get(conn, SYSTEM, invoice_id)
    if invoice["books_id"]:
        tools.books.void_invoice(invoice["books_id"], f"WF-VOID-{invoice_id}")


def open_list(conn: db.Conn, actor: Actor) -> list[db.Row]:
    """Unpaid invoices, oldest due date first."""
    require(actor, "see_money")
    return db.rows(
        conn,
        "SELECT i.*, c.name company, CAST(julianday(?) - julianday(i.due_on) AS INTEGER) days_late,"
        " (SELECT MAX(sent_at) FROM emails e WHERE e.invoice_id = i.id AND e.state = 'sent'"
        "   AND e.kind LIKE 'reminder%') reminded_at,"
        " (SELECT SUM(cents) FROM payments p WHERE p.invoice_id = i.id AND p.books_id IS NULL"
        "   AND p.removed_at IS NULL) recording"
        " FROM invoices i JOIN companies c ON c.id = i.company_id"
        " WHERE i.status IN ('queued','open') AND i.released_at IS NOT NULL ORDER BY i.due_on, i.id",
        clock.today().isoformat(),
    )


def days_late(conn: db.Conn, company_id: int) -> int:
    """How late this company's oldest unpaid invoice is. Nothing late gives zero."""
    row = db.one(
        conn,
        "SELECT MIN(due_on) due FROM invoices WHERE company_id = ? AND status = 'open'"
        " AND balance_cents > 0",
        company_id,
    )
    if not row or not row["due"]:
        return 0
    return max(0, (clock.today() - date.fromisoformat(row["due"])).days)


def look_again(conn: db.Conn, actor: Actor, invoice_id: int) -> None:
    """Clear a problem once it's been dealt with, and carry on from where it stopped."""
    require(actor, "manage")
    with db.tx(conn):
        invoice = get(conn, actor, invoice_id)
        if invoice["status"] == "void":
            raise Problem("This invoice is void.")
        if not invoice["released_at"]:
            raise Problem("Send this invoice first.")
        db.update(conn, "invoices", invoice_id, problem="")
        jobs.add(conn, "post_invoice", invoice_id)
        audit.write(
            conn,
            actor,
            "checked",
            "invoice",
            invoice_id,
            f"Invoice for {invoice['company']} checked again",
            company_id=invoice["company_id"],
        )
