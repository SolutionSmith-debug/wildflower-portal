"""Shop receipts. Once a person has checked one, its prices become the ingredient prices."""

from __future__ import annotations

import hashlib
import io
import secrets
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from PIL import Image, ImageOps

from app import audit, clock, db, money
from app.actors import Actor, NotFound, Problem, require
from app.integrations import receipt_reader
from app.integrations.receipt_reader import Reader, ReaderError
from app.services import measure, recipes

MAX_BYTES = 15 * 1024 * 1024
MOST_LINES = 60
LONGEST = 2500  # pixels: plenty to read small print, and a fraction of what a phone takes
MOST_PIXELS = 60_000_000


@dataclass(frozen=True)
class Bought:
    """One line of a receipt as the person checked it. With no ingredient, it's left alone."""

    label: str
    ingredient: str
    price: str
    amount: str
    unit: str


def listing(conn: db.Conn, actor: Actor) -> list[db.Row]:
    require(actor, "manage")
    return db.rows(conn, "SELECT * FROM receipts ORDER BY state = 'done', id DESC LIMIT 100")


def get(conn: db.Conn, actor: Actor, receipt_id: int) -> db.Row:
    require(actor, "manage")
    row = db.one(conn, "SELECT * FROM receipts WHERE id = ?", receipt_id)
    if not row:
        raise NotFound
    return row


def lines(conn: db.Conn, receipt_id: int) -> list[db.Row]:
    return db.rows(conn, "SELECT * FROM receipt_lines WHERE receipt_id = ? ORDER BY id", receipt_id)


def file(conn: db.Conn, actor: Actor, data_dir: Path, receipt_id: int) -> tuple[Path, str]:
    row = get(conn, actor, receipt_id)
    path = data_dir / "receipts" / row["stored_as"]
    if not path.is_file():
        raise NotFound
    return path, row["mime"]


def _tidy_picture(content: bytes) -> bytes:
    """Turn it the right way up, make it smaller, and drop hidden details such as the location."""
    try:
        with Image.open(io.BytesIO(content), formats=("JPEG", "PNG")) as picture:
            if picture.width * picture.height > MOST_PIXELS:
                raise Problem("That picture is too big. Take it again a little farther away.")
            upright = ImageOps.exif_transpose(picture).convert("RGB")
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as error:
        if isinstance(error, Problem):
            raise
        raise Problem("Pick a photo (JPG or PNG) or a PDF, under 15 MB.") from error
    upright.thumbnail((LONGEST, LONGEST))
    clean = Image.new("RGB", upright.size)
    clean.paste(upright)
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=85)
    return out.getvalue()


def add(conn: db.Conn, actor: Actor, data_dir: Path, content: bytes) -> int:
    """Keep the receipt. Nothing is read and no price changes yet."""
    require(actor, "manage")
    if not content or len(content) > MAX_BYTES:
        raise Problem("Pick a photo (JPG or PNG) or a PDF, under 15 MB.")
    fingerprint = hashlib.sha256(content).hexdigest()
    if db.one(conn, "SELECT 1 FROM receipts WHERE fingerprint = ?", fingerprint):
        raise Problem("That receipt is already here.")
    is_pdf = content.startswith(b"%PDF-")
    kept = content if is_pdf else _tidy_picture(content)
    folder = data_dir / "receipts"
    folder.mkdir(parents=True, exist_ok=True)
    stored_as = f"{secrets.token_hex(16)}{'.pdf' if is_pdf else '.jpg'}"
    (folder / stored_as).write_bytes(kept)
    with db.tx(conn):
        receipt_id = db.insert(
            conn, "receipts", stored_as=stored_as, fingerprint=fingerprint, added_by=actor.name,
            mime="application/pdf" if is_pdf else "image/jpeg", created_at=clock.stamp(),
        )  # fmt: skip
        audit.write(conn, actor, "added", "receipt", receipt_id, "Receipt added")
    return receipt_id


def read(conn: db.Conn, actor: Actor, data_dir: Path, reader: Reader, receipt_id: int) -> None:
    """Fill in a first draft. If it can't be read, the page says why and prices are typed in."""
    if get(conn, actor, receipt_id)["state"] == "done":
        raise Problem("That receipt is already saved.")
    path, mime = file(conn, actor, data_dir, receipt_id)
    names = [row["name"] for row in recipes.ingredients(conn, actor)]
    try:
        found = reader.read(path.read_bytes(), mime, names)
    except ReaderError as error:
        db.update(conn, "receipts", receipt_id, problem=str(error))
        return
    with db.tx(conn):
        db.update(
            conn, "receipts", receipt_id, problem="" if found.items else "Nothing was found on it.",
            shop=found.shop.strip()[:80], bought_on=receipt_reader.day(found.bought_on),
        )  # fmt: skip
        conn.execute("DELETE FROM receipt_lines WHERE receipt_id = ?", (receipt_id,))
        for item in found.items[:MOST_LINES]:
            _draft(conn, receipt_id, item, names)


def _draft(conn: db.Conn, receipt_id: int, item: receipt_reader.Item, names: list[str]) -> None:
    """What a person said this line was last time beats what the reader thinks it is."""
    label = " ".join(item.label.split())[:80]
    before = db.one(
        conn, "SELECT i.name, l.amount, l.unit FROM receipt_lines l"
        " JOIN receipts r ON r.id = l.receipt_id JOIN ingredients i ON i.id = l.ingredient_id"
        " WHERE r.state = 'done' AND l.label = ? COLLATE NOCASE AND l.label != ''"
        " ORDER BY l.id DESC", label,
    )  # fmt: skip
    ingredient = item.ingredient if item.ingredient in names else ""
    amount, unit = item.pack_amount.strip()[:12], item.pack_unit
    if not amount or not unit:
        amount, unit = "", ""
    db.insert(
        conn, "receipt_lines", receipt_id=receipt_id, label=label,
        ingredient=before["name"] if before else ingredient, price=item.price.strip()[:12],
        amount=amount or (before["amount"] if before else ""),
        unit=unit or (before["unit"] if before else ""),
    )  # fmt: skip


def finish(
    conn: db.Conn, actor: Actor, receipt_id: int, shop: str, bought_on: date, bought: list[Bought]
) -> int:
    """Save what the person checked and update the prices. Gives back how many changed."""
    require(actor, "manage")
    if bought_on > clock.today():
        raise Problem("The receipt can’t be from a day that hasn’t come yet.")
    if not any(line.ingredient for line in bought):
        raise Problem("Say which ingredient at least one line is.")
    with db.tx(conn):
        if get(conn, actor, receipt_id)["state"] == "done":
            raise Problem("That receipt is already saved.")
        conn.execute("DELETE FROM receipt_lines WHERE receipt_id = ?", (receipt_id,))
        changed = sum(
            _buy(conn, actor, receipt_id, line, bought_on) for line in bought[:MOST_LINES]
        )
        db.update(
            conn, "receipts", receipt_id, state="done", problem="", shop=shop.strip()[:80],
            bought_on=bought_on.isoformat(),
        )  # fmt: skip
        audit.write(
            conn, actor, "saved", "receipt", receipt_id,
            f"Receipt from {shop.strip()[:80] or 'a shop'} saved, prices changed: {changed}",
        )  # fmt: skip
    return changed


def _buy(conn: db.Conn, actor: Actor, receipt_id: int, line: Bought, on: date) -> bool:
    ingredient_id, outcome, changed = None, "", False
    if line.ingredient:
        try:
            cents = money.parse(line.price)
        except money.BadAmount as error:
            raise Problem(f"{line.ingredient}: type what one pack cost.") from error
        try:
            size, unit = (
                measure.number(line.amount, "how much is in a pack"),
                measure.unit(line.unit),
            )
        except Problem as problem:
            raise Problem(f"{line.ingredient}: {problem}") from problem
        ingredient_id = recipes.named(conn, actor, line.ingredient)
        old = db.one(conn, "SELECT * FROM ingredients WHERE id = ?", ingredient_id)
        assert old is not None
        if (old["priced_on"] or "") > on.isoformat():
            outcome = "A newer price was already here, so this one wasn’t used"
        else:
            percent = recipes.unit_change(old, cents, size, unit)
            changed = percent is None or round(percent) != 0
            outcome = "New price"
            if percent is not None:
                way = "Up" if percent > 0 else "Down"
                outcome = f"{way} {abs(percent):.0f}%" if round(percent) else "Same price"
            recipes.set_price(conn, actor, ingredient_id, cents, line.amount, unit, on)
    db.insert(
        conn, "receipt_lines", receipt_id=receipt_id, label=" ".join(line.label.split())[:80],
        ingredient=line.ingredient, ingredient_id=ingredient_id, price=line.price[:12],
        amount=line.amount[:12], unit=line.unit[:8], outcome=outcome,
    )  # fmt: skip
    return changed


def remove(conn: db.Conn, actor: Actor, data_dir: Path, receipt_id: int) -> None:
    """Take a receipt away. Prices that came from it stay."""
    row = get(conn, actor, receipt_id)
    with db.tx(conn):
        conn.execute("DELETE FROM receipt_lines WHERE receipt_id = ?", (receipt_id,))
        conn.execute("DELETE FROM receipts WHERE id = ?", (receipt_id,))
        audit.write(conn, actor, "removed", "receipt", receipt_id, "Receipt removed")
    (data_dir / "receipts" / row["stored_as"]).unlink(missing_ok=True)
