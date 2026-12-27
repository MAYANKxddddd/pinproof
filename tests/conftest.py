"""A tiny fake library in two versions, served by a fake PyPI. No test here needs the network."""

from __future__ import annotations

import hashlib
import io
import zipfile

import httpx
import pytest

from pinproof.pypi import PyPIClient
from pinproof.service import Service
from pinproof.store import Library

COMMON = {
    "shop/__init__.py": """
from shop.cart import Cart, load_cart
from shop.extra import *
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from shop.cart import OnlyForTypes
""",
    "shop/extra.py": '''
__all__ = ["tax"]
def tax(amount: float, rate: float = 0.18) -> float:
    """Work out the sales tax."""
def hidden(): ...
''',
    "shop/lazy.py": """
def __getattr__(name):
    if name == "served_lazily": return 1
    raise AttributeError(name)
""",
    "shop/magic.py": """
import outside
class Loose:
    def __getattr__(self, name): return 1
    def known(self): ...
class Foreign(outside.Base):
    def known(self): ...
class Text(str):
    def shout(self): ...
def decorate(cls): return cls
@decorate
class Decorated: ...
""",
}
V1 = '''
class OnlyForTypes: ...
class Cart:
    """Holds the items a customer wants to buy."""
    def __init__(self, owner: str, limit: int = 10): self.owner = owner
    def add_item(self, name: str, qty: int = 1) -> "Cart":
        """Put an item in the cart."""
    def old_total(self) -> float: ...
def load_cart(path, *, strict=False) -> Cart:
    """Read a cart from disk."""
'''
V2 = '''
from typing_extensions import deprecated
class OnlyForTypes: ...
class Cart:
    """Holds the items a customer wants to buy."""
    def __init__(self, owner: str, *, limit: int = 10): self.owner = owner
    def add_item(self, name: str, quantity: int = 1) -> "Cart":
        """Put an item in the cart."""
    @deprecated("Use total instead")
    def sum(self): ...
    def total(self) -> float: ...
def load_cart(path) -> Cart:
    """Read a cart from disk."""
'''


def make_wheel(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


WHEELS = {
    "1.0": make_wheel({**COMMON, "shop/cart.py": V1}),
    "2.0": make_wheel({**COMMON, "shop/cart.py": V2}),
}


def fake_pypi(request: httpx.Request) -> httpx.Response:
    parts = request.url.path.strip("/").split("/")
    if parts[0] == "files":
        return httpx.Response(200, content=WHEELS[parts[1]])
    if parts[:2] != ["pypi", "shop"]:
        return httpx.Response(404)
    if parts[2] == "json":
        releases = {v: [{"yanked": False}] for v in WHEELS} | {"9.0": [{"yanked": True}]}
        return httpx.Response(200, json={"releases": releases})
    if parts[2] not in WHEELS:
        return httpx.Response(404)
    blob = WHEELS[parts[2]]
    file = {
        "packagetype": "bdist_wheel",
        "filename": f"shop-{parts[2]}-py3-none-any.whl",
        "size": len(blob),
        "url": f"https://files.test/files/{parts[2]}",
        "digests": {"sha256": hashlib.sha256(blob).hexdigest()},
    }
    return httpx.Response(200, json={"urls": [file]})


@pytest.fixture
def client() -> PyPIClient:
    return PyPIClient(httpx.Client(transport=httpx.MockTransport(fake_pypi)))


@pytest.fixture
def service(tmp_path, client) -> Service:
    return Service(Library(tmp_path, client))
