import io
import threading
import zipfile

import httpx
import pytest

from pinproof.errors import PackageNotFound, PinproofError, UnsupportedPackage
from pinproof.indexer import build_index
from pinproof.model import Verdict
from pinproof.pypi import PyPIClient, unpack_sources
from pinproof.requirements import parse_pins
from pinproof.store import Library


@pytest.mark.parametrize(
    ("path", "verdict"),
    [
        ("shop.Cart.add_item", Verdict.EXISTS),
        ("shop.Cart.nope", Verdict.MISSING),
        ("shop.lazy.served_lazily", Verdict.UNKNOWN),
        ("shop.lazy.never_spelled", Verdict.MISSING),
        ("shop.magic.Foreign.nope", Verdict.UNKNOWN),
        ("shop.magic.Text.upper", Verdict.EXISTS),
        ("other.thing", Verdict.MISSING),
    ],
)
def test_lookup_knows_what_it_does_not_know(service, path, verdict):
    assert service.library.open("shop", "2.0").lookup(path).verdict is verdict


def test_search_matches_words_inside_identifiers(service):
    hits = service.search("read cart from disk", "shop", "2.0")["hits"]
    assert hits[0]["path"] == "shop.load_cart"


@pytest.mark.parametrize("query", ['"', "a OR NOT (", "name:*", "'; DROP TABLE docs; --", "()"])
def test_search_survives_query_syntax(service, query):
    assert isinstance(service.search(query, "shop", "2.0")["hits"], list)


def test_compare_versions(service):
    diff = service.compare("shop", "1.0", "2.0")
    assert diff["removed"] == ["shop.Cart.old_total"]
    assert set(diff["added"]) == {"shop.Cart.sum", "shop.Cart.total"}
    assert diff["changed_parameters"]["shop.load_cart"] == {"removed": ["strict"], "added": []}


def test_index_is_built_once_under_concurrency(tmp_path, client):
    builds = []

    def builder(*args):
        builds.append(1)
        return build_index(*args)

    library = Library(tmp_path, client, builder)
    threads = [threading.Thread(target=library.open, args=("shop", "2.0")) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(builds) == 1
    assert not list(tmp_path.rglob("*.tmp"))


def test_requirements_formats(client):
    text = "# comment\nshop==1.0  # pinned\n-r other.txt\n"
    assert parse_pins(text, client) == {"shop": "1.0"}
    assert parse_pins("shop>=1", client) == {"shop": "2.0"}  # 9.0 is yanked
    assert parse_pins('[[package]]\nname = "Shop"\nversion = "1.0"', client) == {"shop": "1.0"}
    with pytest.raises(PackageNotFound):
        parse_pins("shop>5", client)
    with pytest.raises(PinproofError, match="line 1"):
        parse_pins("not a requirement!!", client)
    with pytest.raises(PinproofError, match="URL"):
        parse_pins("shop @ https://evil.test/x.whl", client)


def test_tampered_wheel_is_refused():
    def handler(request):
        if request.url.path.endswith("json"):
            file = {"packagetype": "bdist_wheel", "filename": "a-1-py3-none-any.whl", "size": 3,
                    "url": "https://files.test/a", "digests": {"sha256": "0" * 64}}  # fmt: skip
            return httpx.Response(200, json={"urls": [file]})
        return httpx.Response(200, content=b"bad")

    with pytest.raises(PinproofError, match="Hash mismatch"):
        PyPIClient(httpx.Client(transport=httpx.MockTransport(handler))).download_wheel("a", "1")


def test_unpacking_ignores_escaping_paths(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../evil.py", "x = 1")
        archive.writestr("/abs/evil.py", "x = 1")
        archive.writestr("ok/__init__.py", "x = 1")
        archive.writestr("ok/fast.cpython-311.so", b"\x7fELF")
    out = tmp_path / "out"
    unpacked = unpack_sources(buffer.getvalue(), out)
    assert unpacked.import_names == ["ok"]
    assert unpacked.compiled_modules == ["ok.fast"]
    assert [p.name for p in tmp_path.rglob("*.py")] == ["__init__.py"]


def test_wheel_without_python_is_refused(tmp_path):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("data/readme.txt", "hi")
    with pytest.raises(UnsupportedPackage):
        unpack_sources(buffer.getvalue(), tmp_path)
