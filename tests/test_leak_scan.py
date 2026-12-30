import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "leak_scan.py"
spec = importlib.util.spec_from_file_location("leak_scan", SCRIPT)
assert spec and spec.loader
leak_scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leak_scan)

AT = "@"  # Kept apart, so the scan doesn't find these in this file.


@pytest.mark.parametrize("domain", ["shop.test", "mail.shop.test", "github.com", "noreply.test"])
def test_a_real_address_is_found_but_not_printed(domain):
    [line] = leak_scan.problems("a.txt", f"someone{AT}{domain}".encode(), [])
    assert "a real email address" in line
    assert "someone" not in line


@pytest.mark.parametrize(
    "address",
    [
        f"123+someone{AT}users.noreply.github.com",
        f"noreply{AT}anthropic.com",
        f"orders{AT}cafe.example",
    ],
)
def test_addresses_that_give_nothing_away_are_fine(address):
    assert leak_scan.problems("a.txt", address.encode(), []) == []
