"""Starts the server: python -m app.serve

The container starts as root only so it can take over the data folder, which some hosts
hand over owned by root. It gives up root before it opens the database or answers anyone.
"""

from __future__ import annotations

import os
from pathlib import Path

import uvicorn

from app import config, db, main
from app.actors import Problem
from app.services import people

PORTAL_USER = 10001


def give_up_root(data_dir: Path) -> None:
    """Become the portal's own user, for good. Does nothing when we aren't root in a container."""
    if os.geteuid() != 0 or os.environ.get("WF_CONTAINER") != "1":
        return
    data_dir.mkdir(parents=True, exist_ok=True)
    for path in (data_dir, *data_dir.rglob("*")):
        os.chown(path, PORTAL_USER, PORTAL_USER, follow_symlinks=False)
    os.setgroups([])
    os.setgid(PORTAL_USER)
    os.setuid(PORTAL_USER)


def first_owner(settings: config.Config, name: str, email: str) -> str:
    """A sign-in link for the first owner, until they've set up a device. Then never again."""
    if not email or settings.demo:
        return ""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = db.connect(settings.db_path)
    try:
        db.migrate(conn)
        if db.one(conn, "SELECT 1 FROM passkeys"):
            return ""
        owner = db.value(conn, "SELECT id FROM users WHERE role = 'owner' AND active")
        if not owner:
            owner = people.add_user(conn, people.SYSTEM_SETUP, name or "Owner", email, "owner")
        # Only the newest link works, so an old log is no use to anyone.
        conn.execute("DELETE FROM enroll_links WHERE user_id = ?", (owner,))
        token = people.invite(conn, people.SYSTEM_SETUP, owner)
        return f"{settings.base_url}/office/join/{token}"
    finally:
        conn.close()


def run() -> None:
    settings = config.load()
    give_up_root(settings.data_dir)
    name, email = (os.environ.get(f"WF_FIRST_OWNER{end}", "") for end in ("", "_EMAIL"))
    try:
        link = first_owner(settings, name, email)
    except Problem as problem:
        link = ""
        print("No sign-in link was made. Check WF_FIRST_OWNER_EMAIL:", problem, flush=True)
    if link:
        print(
            "Open this on the owner’s device. It works once, for 3 days:",
            link,
            sep="\n",
            flush=True,
        )
    # No visitor log: addresses can hold one-time sign-in links.
    uvicorn.run(
        main.create, factory=True, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),  # noqa: S104
        access_log=False, server_header=False, proxy_headers=False,
    )  # fmt: skip


if __name__ == "__main__":
    run()
