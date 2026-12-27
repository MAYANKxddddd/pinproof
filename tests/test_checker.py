import pytest


def findings(service, code, version="2.0"):
    report = service.check(code, f"shop=={version}")
    return [(f["severity"], f["code"], f["line"]) for f in report["findings"]]


@pytest.mark.parametrize(
    ("code", "version", "expected"),
    [
        ("from shop import Cart\nCart('a').old_total()", "1.0", []),
        ("from shop import Cart\nCart('a').old_total()", "2.0", [("error", "missing-name", 2)]),
        ("from shop import Cart\nCart('a').total()", "1.0", [("error", "missing-name", 2)]),
        ("import shop\nshop.load_cart('x', strict=True)", "1.0", []),
        ("import shop\nshop.load_cart('x', strict=True)", "2.0", [("error", "bad-argument", 2)]),
        ("import shop\nshop.Cart('a', 5)", "2.0", [("error", "bad-argument", 2)]),
        ("import shop\nshop.Cart()", "2.0", [("error", "bad-argument", 2)]),
        ("import shop\nshop.Cart(*args)", "2.0", []),
        ("import shop\nshop.Cart('a').sum()", "2.0", [("warning", "deprecated", 2)]),
        ("from shop.nope import x", "2.0", [("error", "missing-name", 1)]),
    ],
)
def test_version_differences(service, code, version, expected):
    assert findings(service, code, version) == expected


def test_follows_annotated_return_types(service):
    code = "import shop\ncart = shop.load_cart('x').add_item('pen')\ncart.gone()"
    assert findings(service, code) == [("error", "missing-name", 3)]


def test_annotated_function_arguments_are_checked(service):
    code = "from shop import Cart\ndef f(cart: Cart):\n    return cart.gone()"
    assert findings(service, code) == [("error", "missing-name", 3)]


def test_suggests_close_names(service):
    report = service.check("import shop\nshop.Cart('a').add_itm('x')", "shop==2.0")
    assert report["findings"][0]["suggestions"] == ["shop.Cart.add_item"]


@pytest.mark.parametrize(
    "code",
    [
        # Rebinding, branches that disagree and unknown values must not be judged.
        "from shop import Cart\nCart = object\nCart.gone",
        "from shop import Cart\nif x:\n    c = Cart('a')\nelse:\n    c = other()\nc.gone()",
        "from shop import Cart\nfor c in things:\n    c.gone()",
        "from shop import Cart\nwith Cart('a') as c:\n    c.gone()",
        "from shop import Cart\nclass Mine(Cart):\n    def gone(self): ...\nMine('a').gone()",
        "from shop import Cart\nc = Cart('a')\nc.note = 1",
        # A version fallback is deliberate.
        "try:\n    from shop import Basket\nexcept ImportError:\n    Basket = None",
        # Classes whose members cannot all be seen.
        "from shop.magic import Foreign\nForeign().gone()",
        "from shop.magic import Decorated\nDecorated.decorate",
        "from shop.magic import Text\nText('a').upper()",
        "import json\njson.gone()",
    ],
)
def test_stays_quiet_when_unsure_or_fine(service, code):
    assert findings(service, code) == []


def test_dynamic_attribute_is_a_warning_only_when_called(service):
    head = "from shop.magic import Loose\nx = Loose()\n"
    assert findings(service, head + "x.column") == []
    assert findings(service, head + "x.gone()") == [("warning", "probably-missing", 3)]


def test_type_checking_imports_do_not_exist_at_runtime(service):
    assert findings(service, "from shop import OnlyForTypes")[0][:2] == ("error", "missing-name")


def test_star_import_respects_all(service):
    assert findings(service, "from shop import tax\ntax(5)") == []
    assert findings(service, "from shop import hidden") == [("error", "missing-name", 1)]


def test_syntax_error_and_unpinned_package(service):
    assert findings(service, "def (") == [("error", "syntax", 1)]
    report = service.check("import shop, numpy", "shop==2.0")
    assert report["unverified"] == ["numpy (no pinned version given)"]
