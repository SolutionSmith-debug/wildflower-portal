"""Try the portal with a practice company from Intuit, on your own computer.

It asks for the development keys once, without showing the secret, and keeps them in a private
folder that only you can read and git ignores. It can't be pointed at a real company.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path

import uvicorn

from app import config, db, demo, loading, main
from app.actors import Problem
from app.integrations.books import BooksError
from app.integrations.quickbooks import QuickBooks
from app.services import people
from app.services.connection import Connection

HERE = Path(__file__).parent.parent
FOLDER = HERE / "private" / "quickbooks-test"
ADDRESS = "http://localhost:8000"


def keys(folder: Path, *, ask_again: bool = False) -> dict[str, str]:
    file = folder / "keys.json"
    if file.exists() and not ask_again:
        saved: dict[str, str] = json.loads(file.read_text())
        return saved
    print("In Intuit’s developer site, open your app, then Keys and credentials, Development.")
    print(f"Its redirect address must be {ADDRESS}/office/quickbooks/return\n")
    found = {
        "client_id": input("Paste the Client ID: ").strip(),
        "client_secret": getpass.getpass("Paste the Client secret (nothing will show): ").strip(),
        "secret": secrets.token_urlsafe(48),
    }
    if not all(found.values()):
        raise Problem("Both keys are needed. Nothing was saved.")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    file.unlink(missing_ok=True)
    with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(found, out)
    print("Saved on this computer only.\n")
    return found


def prepare(folder: Path, found: dict[str, str]) -> str:
    """Point this run at the practice company, and make a portal with made-up stores."""
    for name in [name for name in os.environ if name.startswith("WF_")]:
        del os.environ[name]
    os.environ.update(
        {
            "WF_BASE_URL": ADDRESS,
            "WF_DATA_DIR": str(folder / "data"),
            "WF_SECRET": found["secret"],
            "WF_QBO_ENV": "sandbox",
            "WF_QBO_CLIENT_ID": found["client_id"],
            "WF_QBO_CLIENT_SECRET": found["client_secret"],
            "WF_MAIL_MODE": "file",
        }
    )
    settings = config.load()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    if not db.one(conn, "SELECT 1 FROM sizes"):
        loading.load(conn, demo.HERE / "demo", settings.data_dir)
    owner = db.value(conn, "SELECT id FROM users WHERE role = 'owner'") or people.add_user(
        conn, people.SYSTEM_SETUP, "Practice Owner", "owner@wildflower.example", "owner"
    )
    if db.one(conn, "SELECT 1 FROM passkeys WHERE user_id = ?", owner):
        return f"{ADDRESS}/office/settings/connections"
    return f"{ADDRESS}/office/join/{people.invite(conn, people.SYSTEM_SETUP, owner)}"


def add_products(conn: db.Conn, books: QuickBooks) -> int:
    """Give the practice company the made-up products, so whole orders can be billed."""
    added = 0
    for row in db.rows(
        conn,
        "SELECT p.code, f.name || ', ' || s.name label FROM products p"
        " JOIN flavors f ON f.id = p.flavor_id JOIN sizes s ON s.id = p.size_id WHERE p.active",
    ):
        added += books.add_practice_product(row["code"], row["label"])
    return added


def _watch(check: Callable[[], None]) -> None:
    """Wait for the owner to connect and confirm the company, then run the check."""
    settings = config.load()
    conn = db.connect(settings.db_path)
    while not db.value(conn, "SELECT confirmed FROM books_connection"):
        time.sleep(1)
    try:
        books = Connection(settings).books(conn)
        assert isinstance(books, QuickBooks)
        print(f"\nConnected. Added {add_products(conn, books)} made-up products to QuickBooks.")
        check()
        print("\nEverything passed. You can now place an order and pay it, all with pretend money.")
    except (Problem, BooksError) as problem:
        print(f"\n{problem}")
    print("Press Control and C here when you’re finished.")


def run(check: Callable[[], None], *, new_keys: bool = False) -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its own words are enough
    link = prepare(FOLDER, keys(FOLDER, ask_again=new_keys))
    print(f"Opening {ADDRESS}. Set up this device if it asks, then choose Settings,")
    print("Connected tools, Connect QuickBooks. The check runs by itself after that.\n")
    threading.Thread(target=_watch, args=(check,), daemon=True).start()
    threading.Timer(2, webbrowser.open, (link,)).start()
    uvicorn.run(main.create, factory=True, host="127.0.0.1", port=8000, log_level="warning")
