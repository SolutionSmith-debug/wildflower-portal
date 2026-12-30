"""Receipts: reading them, checking them, and what they do to prices."""

import io
import json
from datetime import date

import anthropic
import httpx2
import pytest
from PIL import Image

from app import db
from app.actors import NotAllowed, Problem
from app.integrations.receipt_reader import (
    ClaudeReader,
    Item,
    NoReader,
    PracticeReader,
    ReaderError,
    Reading,
)  # fmt: skip
from app.services import receipts
from app.services.receipts import Bought

TODAY = date(2027, 3, 1)


def photo(color="white", size=(40, 60), **extra):
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG", **extra)
    return out.getvalue()


def oats(world):
    return db.one(world.conn, "SELECT * FROM ingredients WHERE name = 'Oats'")


def add(world, content=None, reader=None):
    folder = world.settings.data_dir
    receipt = receipts.add(world.conn, world.owner, folder, content or photo())
    if reader:
        receipts.read(world.conn, world.owner, folder, reader, receipt)
    return receipt


def save(world, receipt, *lines, on=TODAY):
    bought = [Bought(*line) for line in lines]
    return receipts.finish(world.conn, world.owner, receipt, "Corner Shop", on, bought)


def test_a_receipt_changes_prices_only_once_it_is_checked(world):
    receipt = add(world, reader=PracticeReader())
    assert [row["ingredient"] for row in receipts.lines(world.conn, receipt)] == [
        "Oats",
        "Honey",
        "",
    ]
    assert oats(world)["pack_cents"] == 3000
    changed = save(
        world, receipt, ("ROLLED OATS", "Oats", "33.00", "25", "lb"),
        ("CLOVER HONEY", "Honey", "$20", "5", "lb"), ("TOWELS", "", "8.99", "", ""),
    )  # fmt: skip
    assert changed == 1
    assert (oats(world)["pack_cents"], oats(world)["priced_on"]) == (3300, "2027-03-01")
    assert [row["outcome"] for row in receipts.lines(world.conn, receipt)] == [
        "Up 10%", "Same price", "",
    ]  # fmt: skip
    with pytest.raises(Problem, match="already saved"):
        save(world, receipt, ("ROLLED OATS", "Oats", "1.00", "25", "lb"))
    assert oats(world)["pack_cents"] == 3300


def test_an_older_receipt_does_not_undo_a_newer_price(world):
    save(world, add(world, photo("red")), ("A", "Oats", "40", "25", "lb"))
    old = add(world, photo("blue"))
    assert save(world, old, ("A", "Oats", "20", "25", "lb"), on=date(2027, 1, 5)) == 0
    assert oats(world)["pack_cents"] == 4000
    assert "newer price" in receipts.lines(world.conn, old)[0]["outcome"]


def test_a_different_pack_size_is_compared_fairly(world):
    receipt = add(world)
    save(world, receipt, ("A", "Oats", "66", "50", "lb"))
    assert receipts.lines(world.conn, receipt)[0]["outcome"] == "Up 10%"


def test_mistakes_change_nothing(world):
    receipt = add(world)
    good = ("A", "Oats", "33", "25", "lb")
    for bad in (("B", "Honey", "", "5", "lb"), ("B", "Honey", "0", "5", "lb"),
                ("B", "Honey", "9", "", "lb"), ("B", "Honey", "9", "5", "")):  # fmt: skip
        with pytest.raises(Problem):
            save(world, receipt, good, bad)
    with pytest.raises(Problem, match="hasn’t come"):
        save(world, receipt, good, on=date(2027, 3, 2))
    with pytest.raises(Problem, match="at least one"):
        save(world, receipt, ("TOWELS", "", "9", "", ""))
    assert oats(world)["pack_cents"] == 3000
    assert receipts.get(world.conn, world.owner, receipt)["state"] == "new"


class Says:
    on = True

    def __init__(self, *items):
        self.items = items

    def read(self, content, mime, ingredients):
        made = [Item(**dict(zip(Item.model_fields, item, strict=True))) for item in self.items]
        return Reading(shop="Corner Shop", bought_on="2027-02-30", items=made)


def test_it_remembers_what_a_line_was(world):
    save(world, add(world), ("GV OT 25", "Oats", "33", "25", "lb"))
    reader = Says(("gv ot 25", "Honey", "34", "", ""), ("??", "Not one of ours", "1", "2", ""))
    receipt = add(world, photo("red"), reader)
    first, second = receipts.lines(world.conn, receipt)
    assert (first["ingredient"], first["amount"], first["unit"]) == ("Oats", "25", "lb")
    assert (second["ingredient"], second["amount"], second["unit"]) == ("", "", "")
    assert receipts.get(world.conn, world.owner, receipt)["bought_on"] == ""  # no such day


def test_pictures_are_cleaned_and_other_files_refused(world):
    exif = Image.Exif()
    exif[0x010E] = "taken at a secret address"
    receipt = add(world, photo(size=(6000, 3000), exif=exif))
    path, mime = receipts.file(world.conn, world.owner, world.settings.data_dir, receipt)
    with Image.open(path) as kept:
        assert max(kept.size) == receipts.LONGEST and not kept.getexif()
    assert mime == "image/jpeg" and b"secret" not in path.read_bytes()
    with pytest.raises(Problem, match="already here"):
        add(world, photo(size=(6000, 3000), exif=exif))
    for bad in (b"<html>", b"GIF89a", photo()[:80], b"x" * (receipts.MAX_BYTES + 1)):
        with pytest.raises(Problem):
            add(world, bad)
    receipts.remove(world.conn, world.owner, world.settings.data_dir, receipt)
    assert not path.exists()


def test_only_the_owner_side_sees_receipts(world):
    receipt = add(world)
    for person in (world.staff, world.buyer()):
        with pytest.raises(NotAllowed):
            receipts.get(world.conn, person, receipt)
        with pytest.raises(NotAllowed):
            receipts.add(world.conn, person, world.settings.data_dir, photo("red"))


def test_the_whole_thing_on_screen(world, office, helper):
    data = {"csrf": office.csrf("/office/receipts")}
    reply = office.http.post("/office/receipts", data=data, files={"file": ("a.jpg", photo())})
    link = reply.headers["location"]
    page = office.get(link).text
    assert "ROLLED OATS 25LB" in page and 'value="31.50"' in page
    assert office.get(f"{link}/file").headers["content-type"] == "image/jpeg"
    assert helper.get(link).status_code == helper.get(f"{link}/file").status_code == 403
    typed = {"shop": "Corner Shop", "label0": "ROLLED OATS 25LB", "ing0": "Oats",
             "price0": "31.50", "amount0": "25", "unit0": "lb"}  # fmt: skip
    wrong = office.post(link, link, **typed, bought_on="")
    assert wrong.status_code == 422 and "Corner Shop" in wrong.text
    office.post(link, link, **typed, bought_on="2027-03-01")
    assert "1 price changed" in office.get(link).text
    assert oats(world)["pack_cents"] == 3150


def test_with_no_reader_prices_are_typed_in(world):
    receipt = add(world, b"%PDF-1.4 test", NoReader())
    assert "Type the prices" in receipts.get(world.conn, world.owner, receipt)["problem"]
    assert save(world, receipt, ("", "Oats", "33", "25", "lb")) == 1


def claude(answer, status=200):
    seen = []

    def reply(request):
        seen.append(json.loads(request.content))
        return httpx2.Response(status, json=answer)

    client = anthropic.Anthropic(
        api_key="test", max_retries=0,
        http_client=anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(reply)),
    )  # fmt: skip
    return ClaudeReader("", client), seen


def message(text, stop="end_turn"):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "test",
        "content": [{"type": "text", "text": text}], "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }  # fmt: skip


def test_what_claude_is_sent_and_what_comes_back():
    item = {"label": "OATS", "ingredient": "Oats", "price": "31.50", "pack_amount": "25", "pack_unit": "lb"}  # fmt: skip
    answer = json.dumps({"shop": "Corner Shop", "bought_on": "2027-03-01", "items": [item]})
    for mime, kind in (("image/jpeg", "image"), ("application/pdf", "document")):
        reader, seen = claude(message(answer))
        assert reader.read(b"bytes", mime, ["Oats", "Honey"]).items[0].price == "31.50"
        picture, words = seen[0]["messages"][0]["content"]
        assert (picture["type"], picture["source"]["media_type"]) == (kind, mime)
        assert words["text"].endswith("Oats\nHoney")
        assert seen[0]["output_config"]["format"]["type"] == "json_schema"


@pytest.mark.parametrize(
    ("answer", "status"),
    [(message("{"), 200), (message("", "refusal"), 200), ({"error": {}}, 401), ({"error": {}}, 429),
     ({"error": {}}, 500)],
)  # fmt: skip
def test_when_claude_cannot_read_it(world, answer, status):
    reader, _ = claude(answer, status)
    with pytest.raises(ReaderError):
        reader.read(b"bytes", "image/jpeg", [])
    receipt = add(world, reader=reader)
    assert receipts.get(world.conn, world.owner, receipt)["problem"]
    assert receipts.lines(world.conn, receipt) == []
