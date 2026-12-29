"""Setup, backup and restore."""

import csv
import io
import json
import os
import shutil
import zipfile
from dataclasses import replace

import httpx
import pytest
from conftest import HERE, Browser

from app import db, demo, loading, manage, saving, serve, trial
from app.actors import Problem
from app.integrations.books import BooksError
from app.integrations.quickbooks import Access, QuickBooks
from app.services import people


@pytest.fixture
def env(monkeypatch, tmp_path, settings):
    monkeypatch.setenv("WF_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("WF_SECRET", "s" * 40)
    monkeypatch.setenv("WF_DATA_DIR", str(settings.data_dir))
    return monkeypatch


def test_backup_and_restore(world, env, tmp_path, capsys):
    world.billed()
    people.start_office(world.conn, 1)
    (world.settings.data_dir / "photos" / "maple.jpg").write_bytes(b"picture")
    saved = manage.backup(tmp_path / "backups")
    env.setenv("WF_DATA_DIR", str(tmp_path / "new"))
    assert manage.main(["restore", str(saved)]) == 0
    assert "1 orders" in capsys.readouterr().out
    conn = db.connect(tmp_path / "new" / "portal.db")
    assert db.value(conn, "SELECT total_cents FROM invoices") == 8200
    assert db.value(conn, "SELECT COUNT(*) FROM sessions") == 0
    assert (tmp_path / "new" / "photos" / "maple.jpg").read_bytes() == b"picture"
    assert manage.main(["restore", str(saved)]) == 1  # never over a portal that's there


def test_restore_refuses_other_zips(env, tmp_path):
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as archive:
        archive.writestr("../evil.txt", "x")
    env.setenv("WF_DATA_DIR", str(tmp_path / "other"))
    assert manage.main(["restore", str(bad)]) == 1
    assert not (tmp_path / "evil.txt").exists()


def test_adding_the_owner_prints_a_link(world, env, capsys):
    assert manage.main(["add-user", "New", "new@wildflower.example"]) == 0
    token = capsys.readouterr().out.strip().rsplit("/", 1)[-1]
    assert people.invited(world.conn, token)["role"] == "owner"
    assert manage.main(["new-link", "nobody@wildflower.example"]) == 1


def test_the_demo_command_needs_demo_mode(env):
    assert manage.main(["demo"]) == 1


def test_setup_is_all_or_nothing(app, settings, tmp_path):
    folder = tmp_path / "pack"
    shutil.copytree(HERE / "demo", folder)
    rows = list(csv.reader((folder / "stores.csv").open(encoding="utf-8")))
    rows[3][5] = "not an email"
    rows[3][4] = "nope"
    with (folder / "stores.csv").open("w", newline="", encoding="utf-8") as file:
        csv.writer(file).writerows(rows)
    conn = db.connect(settings.db_path)
    with pytest.raises(Problem, match="line 4"):
        loading.load(conn, folder, settings.data_dir)
    assert db.value(conn, "SELECT COUNT(*) FROM sizes") == 0
    shutil.copyfile(HERE / "demo" / "stores.csv", folder / "stores.csv")
    loading.load(conn, folder, settings.data_dir)
    with pytest.raises(Problem, match="already set up"):
        loading.load(conn, folder, settings.data_dir)


def test_the_demo_fills_itself(app, settings, monkeypatch):
    conn = db.connect(settings.db_path)
    demo.fill(conn, settings)
    assert db.value(conn, "SELECT COUNT(*) FROM orders") > 25
    assert db.value(conn, "SELECT COUNT(*) FROM jobs WHERE state != 'done'") == 0


def test_demo_data_is_made_up():
    json.loads((HERE / "demo" / "setup.json").read_text())
    with (HERE / "demo" / "stores.csv").open(encoding="utf-8") as file:
        for row in csv.DictReader(file):
            assert not row["email"] or row["email"].endswith(".example")


def test_the_quickbooks_check_only_touches_a_sandbox(world, env):
    assert manage.main(["check-books"]) == 1


def test_the_quickbooks_check(world, env, capsys, monkeypatch):
    env.setenv("WF_QBO_ENV", "sandbox")
    env.setenv("WF_QBO_CLIENT_ID", "id")
    env.setenv("WF_QBO_CLIENT_SECRET", "secret")
    monkeypatch.setattr(manage.Connection, "books", lambda self, conn: world.books)
    assert manage.main(["check-books"]) == 0
    assert "NO" not in capsys.readouterr().out
    monkeypatch.setattr(world.books, "pay_link", lambda books_id: "")
    assert manage.main(["check-books"]) == 1


@pytest.fixture
def practice_keys(monkeypatch, tmp_path):
    for name in [name for name in os.environ if name.startswith("WF_")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr("builtins.input", lambda _: " an-id ")
    monkeypatch.setattr("getpass.getpass", lambda _: "hush-hush")
    before = dict(os.environ)
    yield tmp_path / "trial"
    for name in set(os.environ) - set(before):
        del os.environ[name]


def test_practice_keys_are_asked_once_and_kept_private(practice_keys, monkeypatch, capsys):
    found = trial.keys(practice_keys)
    assert found["client_id"] == "an-id"
    assert (practice_keys / "keys.json").stat().st_mode & 0o077 == 0
    assert "hush" not in capsys.readouterr().out
    monkeypatch.setattr("getpass.getpass", lambda _: "")
    assert trial.keys(practice_keys) == found
    with pytest.raises(Problem, match="Both"):
        trial.keys(practice_keys, ask_again=True)


def test_the_practice_run_only_ever_uses_a_sandbox(practice_keys, monkeypatch):
    monkeypatch.setenv("WF_QBO_ENV", "production")
    link = trial.prepare(practice_keys, trial.keys(practice_keys))
    assert os.environ["WF_QBO_ENV"] == "sandbox"
    assert "/office/join/" in link
    assert "/office/join/" in trial.prepare(practice_keys, trial.keys(practice_keys))


def test_made_up_products_never_reach_a_real_company():
    real = QuickBooks("production", lambda fresh: Access("1", "t"))
    with pytest.raises(BooksError, match="practice"):
        real.add_practice_product("MAPLE", "Maple")


def test_adding_made_up_products_to_a_sandbox():
    sent = []

    def answer(request):
        sent.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"Item": {"Id": "9"}})
        kind = "Item" if "from Item" in request.url.params["query"] else "Account"
        rows = [] if kind == "Item" else [{"Id": "79"}]
        return httpx.Response(200, json={"QueryResponse": {kind: rows} if rows else {}})

    http = httpx.Client(transport=httpx.MockTransport(answer))
    books = QuickBooks("sandbox", lambda fresh: Access("1", "t"), http)
    assert books.add_practice_product("MAPLE", "Maple")
    made = json.loads(sent[-1].content)
    assert (made["Sku"], made["IncomeAccountRef"]) == ("MAPLE", {"value": "79"})
    assert sent[-1].url.host == "sandbox-quickbooks.api.intuit.com"


def test_the_first_owners_link(app, settings, capsys):
    real = replace(settings, demo=False)
    link = serve.first_owner(real, "Olive", "olive@wildflower.example")
    conn = db.connect(settings.db_path)
    old = link.rsplit("/", 1)[-1]
    assert people.invited(conn, old)["role"] == "owner"
    again = serve.first_owner(real, "Olive", "olive@wildflower.example").rsplit("/", 1)[-1]
    assert people.invited(conn, again) and not people.invited(conn, old)
    assert db.value(conn, "SELECT COUNT(*) FROM users") == 1
    db.insert(
        conn, "passkeys", user_id=1, credential_id=b"x", public_key=b"x", sign_count=0,
        created_at="2027",
    )  # fmt: skip
    assert serve.first_owner(real, "Olive", "olive@wildflower.example") == ""
    assert serve.first_owner(settings, "Olive", "") == ""


def test_root_is_only_given_up_in_a_container(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda path, *_a, **_k: calls.append(path.name))
    for name in ("setgroups", "setgid", "setuid"):
        monkeypatch.setattr(os, name, lambda value, name=name: calls.append((name, value)))
    monkeypatch.delenv("WF_CONTAINER", raising=False)
    serve.give_up_root(tmp_path)
    assert not calls
    monkeypatch.setenv("WF_CONTAINER", "1")
    (tmp_path / "portal.db").touch()
    serve.give_up_root(tmp_path)
    assert calls == [
        tmp_path.name, "portal.db", ("setgroups", []), ("setgid", 10001), ("setuid", 10001),
    ]  # fmt: skip


def zipped(folder, inside=""):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, inside + path.relative_to(folder).as_posix())
    return out.getvalue()


@pytest.fixture
def new_portal(app, settings):
    conn = db.connect(settings.db_path)
    people.add_user(conn, people.SYSTEM_SETUP, "Olive", "o@wildflower.example", "owner")
    return conn, Browser(app, "wf_office", people.start_office(conn, 1))


FILES = "/office/settings/files"


def send(browser, content):
    form = {"csrf": browser.csrf(FILES)}
    return browser.http.post(f"{FILES}/load", data=form, files={"file": ("a.zip", content)})


def test_loading_the_setup_file_on_screen(new_portal):
    conn, browser = new_portal
    assert "Load your products" in browser.get("/office").text
    for bad in (b"", b"not a zip", zipped(HERE / "scripts")):
        send(browser, bad)
        assert db.value(conn, "SELECT COUNT(*) FROM sizes") == 0
    content = zipped(HERE / "demo", "Setup folder/")  # the way a Mac zips a folder
    assert send(browser, content).headers["location"] == "/office"
    assert db.value(conn, "SELECT COUNT(*) FROM companies") == 5
    assert "Load your products" not in browser.get("/office").text
    send(browser, content)
    assert db.value(conn, "SELECT COUNT(*) FROM companies") == 5


def test_a_setup_file_stays_in_its_folder(world, settings, tmp_path):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("../evil.txt", "x")
    with pytest.raises(Problem, match="evil"):
        saving.load_setup(world.conn, world.owner, settings, out.getvalue())
    folder = tmp_path / "pack"
    folder.mkdir()
    (tmp_path / "secret").write_text("x")
    with pytest.raises(Problem, match="isn’t in"):
        loading._file(folder, "../secret")


def test_only_the_owner_downloads_a_backup(world, office, helper):
    page = "/office"
    assert helper.post(f"{FILES}/backup", page).status_code == 403
    reply = office.post(f"{FILES}/backup", FILES)
    with zipfile.ZipFile(io.BytesIO(reply.content)) as saved:
        assert "portal.db" in saved.namelist()
    assert db.one(world.conn, "SELECT 1 FROM audit_log WHERE action = 'downloaded'")
