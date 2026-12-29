"""The wording of every email the portal sends."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app import db, money
from app.services import rules

if TYPE_CHECKING:
    from app.services.orders import Quote

PICTURES = {"logo": "logo.png", "bowl": "email/bowl.jpg", "oats": "email/oats.jpg"}
_pictures: dict[str, str] = {}

_env = Environment(
    loader=FileSystemLoader(Path(__file__).parent.parent / "templates" / "email"),
    autoescape=True,
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass(frozen=True)
class Letter:
    subject: str
    html: str
    text: str


def long_day(value: str | date) -> str:
    day = date.fromisoformat(value) if isinstance(value, str) else value
    return f"{day:%A, %B} {day.day}"


def use_pictures(base_url: str, data_dir: Path) -> None:
    """Emails link to pictures on the portal. A business's own ones stay out of the code."""
    _pictures.clear()
    for name, file in PICTURES.items():
        if (data_dir / file).is_file():
            path = "logo" if name == "logo" else f"email/{name}"
            _pictures[name] = f"{base_url}/brand/{path}"


def _letter(conn: db.Conn, subject: str, heading: str, **parts: Any) -> Letter:
    """One layout for everything. Rows are a name, a detail and a value."""
    values: dict[str, Any] = {
        "kicker": "",
        "amount": "",
        "under": "",
        "button": None,
        "words": [],
        "rows": [],
        "total": None,
        "facts": [],
        "closing": [],
        "photo": False,
        "pictures": _pictures,
        "business": rules.everything(conn),
        "heading": heading,
        "subject": subject,
        **parts,
    }
    return Letter(
        subject,
        _env.get_template("letter.html").render(values).strip(),
        "\n".join(_text(values)).strip() + "\n",
    )


def _text(values: dict[str, Any]) -> list[str]:
    out = [values["kicker"], values["heading"], values["amount"], values["under"]]
    out = [line for line in out if line]
    if values["button"]:
        out += ["", f"{values['button'][0]}: {values['button'][1]}"]
    out += [line for word in values["words"] for line in ("", word)]
    if values["rows"]:
        out.append("")
    for label, detail, value in values["rows"]:
        out.append(f"{label}{', ' + detail if detail else ''}: {value}")
    if values["total"]:
        out.append(": ".join(values["total"]))
    if values["facts"]:
        out += ["", *(f"{name}: {value}" for name, value in values["facts"])]
    out += [line for word in values["closing"] for line in ("", word)]
    business = values["business"]
    return [*out, "", business["business_name"], business["phone"]]


def _due(invoice: db.Row | dict[str, Any]) -> str:
    return f"Due {long_day(invoice['due_on'])}"


def _pay_button(invoice: db.Row | dict[str, Any]) -> tuple[str, str] | None:
    return ("Pay now", invoice["pay_link"]) if invoice["pay_link"] else None


def invoice(conn: db.Conn, bill: db.Row | dict[str, Any], lines: list[db.Row]) -> Letter:
    """Also shown to the owner before it's sent, when it has no number yet."""
    business = rules.get(conn, "business_name")
    name = f"Invoice {bill['number']}".strip()
    rows = [
        (line["flavor"], f"{line['cases']} × {line['size']}", money.show(line["cents"]))
        for line in lines
    ]
    if bill["shipping_cents"]:
        rows.append(("Shipping", "", money.show(bill["shipping_cents"])))
    pay = (
        "Pay by bank or card on QuickBooks’ secure page. A PDF copy is attached."
        if bill["pay_link"] or not bill["books_id"]
        else "Please pay by check. A PDF copy is attached."
    )
    return _letter(
        conn,
        f"{name} from {business}",
        bill["company"],
        kicker=name,
        amount=money.show(bill["balance_cents"]),
        under=_due(bill),
        button=_pay_button(bill),
        words=["Thank you for your order! Here’s your invoice."],
        rows=rows,
        total=("Total due", money.show(bill["balance_cents"])),
        facts=[
            ("Delivery", long_day(bill["deliver_on"])),
            ("Where to", f"{bill['location']}, {bill['address']}"),
        ],
        closing=[pay, "Questions? Just reply to this email."],
        photo=True,
    )


def recurring(
    conn: db.Conn,
    base_url: str,
    row: db.Row,
    quote: Quote,
    order_by: date,
    *,
    nudge: bool = False,
) -> Letter:
    """Asks a store to approve one delivery of its recurring order."""
    day = date.fromisoformat(row["next_on"])
    subject = f"Your order for {day:%B} {day.day}: approve by {order_by:%B} {order_by.day}"
    words = ["Your recurring order is ready. It won’t go out until you approve it."]
    if quote.missing:
        words.append(f"Not available right now: {', '.join(quote.missing)}.")
    return _letter(
        conn,
        f"Reminder: {subject[0].lower()}{subject[1:]}" if nudge else subject,
        f"Your order for {long_day(day)}",
        kicker=row["company"],
        amount=money.show(quote.cents),
        under=f"Approve by {long_day(order_by)}",
        button=("Look and approve", f"{base_url}/store/recurring/{row['id']}"),
        words=words,
        rows=[
            (line.offer.flavor, f"{line.cases} × {line.offer.size}", money.show(line.cents))
            for line in quote.lines
        ],
        total=("Total", money.show(quote.cents)),
        facts=[("Where to", f"{row['location']}, {row['address']}")],
        closing=["Need something different this time? Open the order to change it or skip it."],
        photo=True,
    )


def receipt(conn: db.Conn, bill: db.Row, payment: db.Row) -> Letter:
    paid = money.show(payment["cents"])
    return _letter(
        conn,
        f"Receipt for your {paid} payment",
        f"Thank you, {bill['company']}!",
        kicker="Payment received",
        amount=paid,
        under=f"Paid {long_day(payment['paid_on'])}",
        rows=[(f"Invoice {bill['number']}", f"Paid by {payment['method'].lower()}", paid)],
        total=("Still owed", money.show(payment["balance_after"])),
        closing=["Questions? Just reply to this email."],
    )


def reminder(conn: db.Conn, bill: db.Row, second: bool) -> Letter:
    words = (
        ["This invoice is still open. If something is holding it up, just reply and tell us."]
        if second
        else ["This one may have slipped by. If you’ve already paid, thank you, and ignore this."]
    )
    word = "Second reminder" if second else "Reminder"
    return _letter(
        conn,
        f"{word}: invoice {bill['number']}",
        bill["company"],
        kicker=f"{word} for invoice {bill['number']}",
        amount=money.show(bill["balance_cents"]),
        under=_due(bill),
        words=words,
        button=_pay_button(bill),
    )


def statement(conn: db.Conn, company: db.Row, bills: list[db.Row], today: date) -> Letter:
    owed = money.show(sum(bill["balance_cents"] for bill in bills))
    return _letter(
        conn,
        f"Your {today:%B} statement",
        company["name"],
        kicker=f"{today:%B} statement",
        amount=owed,
        words=["This is what’s open on your account today."],
        rows=[
            (f"Invoice {bill['number']}", _due(bill), money.show(bill["balance_cents"]))
            for bill in bills
        ],
        total=("Total", owed),
    )


def account_asked(conn: db.Conn, base_url: str, store: str, request_id: int) -> Letter:
    return _letter(
        conn,
        f"{store} wants a wholesale account",
        store,
        kicker="A new account request",
        words=["They can’t order until you approve them. Open it to see who they are."],
        button=("Look at it", f"{base_url}/office/stores/asked/{request_id}"),
    )


def welcome(conn: db.Conn, base_url: str, company: str, name: str, email: str) -> Letter:
    business = rules.get(conn, "business_name")
    return _letter(
        conn,
        f"Your {business} wholesale account is ready",
        "Your account is ready",
        kicker=company,
        button=("Sign in and order", f"{base_url}/store/sign-in"),
        words=[
            f"Hello, {name}.",
            "You can order online now, set up orders that repeat, and see and pay your invoices.",
            f"There’s no password. Type {email} and we’ll email you a link each time.",
        ],
        closing=["Questions? Just reply to this email."],
        photo=True,
    )


def account_declined(conn: db.Conn, store: str) -> Letter:
    return _letter(
        conn,
        "About your wholesale request",
        "Thank you for asking",
        kicker=store,
        words=[
            "We can’t open a wholesale account for you right now.",
            "If you think we missed something, just reply to this email.",
        ],
    )


def certificate(conn: db.Conn, company: db.Row, year: int) -> Letter:
    return _letter(
        conn,
        f"Your {year} resale certificate",
        f"Hello, {company['name']}",
        words=[
            f"The resale certificate we have for you is from {company['cert_year']}.",
            f"Please reply with your {year} certificate when you have it.",
        ],
    )


def delivered(conn: db.Conn, order: db.Row) -> Letter:
    return _letter(
        conn,
        "Your granola has arrived",
        f"Delivered to {order['location']}",
        kicker=order["company"],
        words=[f"{order['company']}’s order for {long_day(order['deliver_on'])} is there now."],
    )


def sign_in(conn: db.Conn, name: str, link: str) -> Letter:
    business = rules.get(conn, "business_name")
    return _letter(
        conn,
        f"Your {business} sign-in link",
        f"Hello, {name}",
        words=["Tap the button to sign in. The link works once, for 15 minutes."],
        button=("Sign in", link),
        closing=["If you didn’t ask for this, you can ignore it."],
    )


def summary(conn: db.Conn, base_url: str, rows: list[tuple[str, str]], today: date) -> Letter:
    return _letter(
        conn,
        f"Wholesale for {long_day(today)}",
        f"Good morning. It’s {long_day(today)}.",
        rows=[(label, "", value) for label, value in rows],
        button=("Open the portal", f"{base_url}/office"),
    )


def batch(conn: db.Conn, base_url: str, row: db.Row) -> Letter:
    words = [f"You can order it now. The first delivery is {long_day(row['ready_on'])}."]
    if row["order_by"]:
        words.append(f"Order by {long_day(row['order_by'])}.")
    if row["note"]:
        words.append(row["note"])
    return _letter(
        conn,
        f"{row['flavor']} is back",
        f"{row['flavor']}: {row['label']}",
        words=words,
        button=("Order now", f"{base_url}/store/order"),
    )


def note(conn: db.Conn, subject: str, company: str, body: str) -> Letter:
    words = [part.strip() for part in body.split("\n") if part.strip()]
    return _letter(conn, subject, f"Hello, {company}", words=words)
