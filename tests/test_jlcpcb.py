"""Tests for the JLCPCB client. Answers are shaped like the live API's (Dec 2026)."""

import http.client
import io
import json
import urllib.error
import urllib.parse

import pytest

from kicad_mcp import jlcpcb, server


def component(lcsc, mfr, description, category="", subcategory="", stock=1000, **extra):
    return {
        "lcsc": lcsc, "mfr": mfr, "package": "0603", "description": description, "stock": stock,
        "price": "1-999:0.0052,1000-4999:0.0043,5000-:0.0035", "category": category,
        "subcategory": subcategory, "is_basic": False, "is_preferred": False, **extra,
    }


RESISTOR = component(25804, "0603WAF1002T5E", "10k\u03a9 Thick Film Resistor \u00b11% 0603",
                     "Resistors", "Chip Resistor - Surface Mount", is_basic=True)
UNLABELLED = component(22369937, "RCA0310KJLF", "10k\u03a9 Chip Resistor - Surface Mount ROHS")
THERMISTOR = component(1, "NTC", "10k\u03a9 for use with a resistor", "Sensors",
                       "NTC Thermistors")
CATEGORIES = [
    {"category": "Connectors", "subcategory": "AC Power Connector"},
    {"category": "Sensors", "subcategory": "Accelerometers"},
]


class FakeApi:
    """Stands in for urlopen. Like the live service it ignores unknown parameters."""

    def __init__(self):
        self.components = []
        self.subcategories = {}
        self.requests = []
        self.failures = []

    def __call__(self, request, timeout):
        url = urllib.parse.urlparse(request.full_url)
        params = dict(urllib.parse.parse_qsl(url.query))
        self.requests.append((url.path, params))
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, bytes):
                return io.BytesIO(failure)
            raise failure
        if url.path == "/categories/list.json":
            body = {"categories": CATEGORIES}
        elif url.path == "/components/list.json":
            name = params.get("subcategory_name")
            body = {"components": self.components if name is None
                    else self.subcategories.get(name, [])}
        else:
            raise http_error(404, {"error": {"message": "Not Found"}})
        return io.BytesIO(json.dumps(body).encode())


def http_error(code, body=None):
    data = b"<html>" if body is None else json.dumps(body).encode()
    return urllib.error.HTTPError("https://x", code, "error", {}, io.BytesIO(data))


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(jlcpcb.urllib.request, "urlopen", fake)
    monkeypatch.setattr(jlcpcb, "_RETRY_DELAY_S", 0)
    jlcpcb._category_names.cache_clear()
    yield fake
    jlcpcb._category_names.cache_clear()


def test_part_type_searches_and_filters(api):
    """The query must reach an endpoint that honours it: /resistors does not."""
    api.components = [RESISTOR, UNLABELLED, THERMISTOR]
    parts = jlcpcb.search_parts("10k", "Resistors")
    assert [p.lcsc for p in parts] == [25804, 22369937]
    assert api.requests == [
        ("/components/list.json", {"search": "10k resistor", "in_stock": "true"})]


def test_part_type_word_is_not_repeated(api):
    jlcpcb.search_parts("10k Resistor", "resistor")
    assert api.requests[0][1]["search"] == "10k Resistor"


def test_listed_category_filters_by_name(api):
    api.components = [RESISTOR, THERMISTOR]
    assert [p.lcsc for p in jlcpcb.search_parts("10k", "sensors")] == [1]


def test_exact_subcategory_is_passed_on(api):
    api.subcategories["Buzzers"] = [component(96102, "HNB09A03", "Buzzers ROHS")]
    assert [p.lcsc for p in jlcpcb.search_parts("9mm", "Buzzers")] == [96102]
    assert api.requests[-1][1]["subcategory_name"] == "Buzzers"


def test_unknown_category_is_an_error(api):
    api.components = [RESISTOR]
    with pytest.raises(ValueError, match="Unknown JLCPCB category 'Resistorz'. Try resistors"):
        jlcpcb.search_parts("10k", "Resistorz")


def test_part_fields(api):
    api.components = [RESISTOR]
    part = jlcpcb.get_part("C25804")
    assert part.is_basic is True and part.is_preferred is False
    assert part.price == [
        {"min_qty": 1, "max_qty": 999, "price": 0.0052},
        {"min_qty": 1000, "max_qty": 4999, "price": 0.0043},
        {"min_qty": 5000, "max_qty": None, "price": 0.0035},
    ]
    assert jlcpcb.get_part("25805") is None


def test_null_fields_are_tolerated(api):
    api.components = [{**RESISTOR, "description": None, "price": None, "category": None,
                       "is_basic": None}]
    part = jlcpcb.search_parts("x")[0]
    assert (part.description, part.price, part.category, part.is_basic) == ("", [], "", False)


@pytest.mark.parametrize("bad", ["", "C", "R0603", "C12x", "CC12"])
def test_malformed_part_number(api, bad):
    with pytest.raises(ValueError, match="not an LCSC part number"):
        jlcpcb.get_part(bad)
    assert api.requests == []


def test_stock_and_limit(api):
    api.components = [RESISTOR, {**UNLABELLED, "stock": 0}, THERMISTOR]
    assert len(jlcpcb.search_parts("10k")) == 2
    assert len(jlcpcb.search_parts("10k", in_stock=False)) == 3
    assert "in_stock" not in api.requests[-1][1]
    result = server.search_jlcpcb_parts("10k", limit=1)
    assert (result["count"], result["truncated"]) == (1, True)
    assert server.search_jlcpcb_parts("10k")["truncated"] is False
    api.components = [RESISTOR] * jlcpcb.API_MAX_PARTS
    assert server.search_jlcpcb_parts("10k", limit=100)["truncated"] is True
    with pytest.raises(ValueError, match="limit"):
        jlcpcb.search_parts("10k", limit=0)


@pytest.mark.parametrize("failure, message", [
    (urllib.error.URLError("Name or service not known"), "Cannot reach.*Name or service"),
    (TimeoutError("timed out"), "Cannot reach.*timed out"),
    (http.client.RemoteDisconnected("closed"), "Cannot reach.*closed"),
    (http.client.IncompleteRead(b"{"), "Cannot reach"),
    (http_error(400, {"error_code": "invalid_search", "message": "Add another search term"}),
     "HTTP 400.*Add another search term"),
    (http_error(429), "HTTP 429.*wait before retrying"),
    (b"<html>maintenance</html>", "other than JSON"),
    (b"\xff\xfe", "other than JSON"),
    (b"[]", "Unexpected answer"),
    (b'{"ok": false}', "no valid 'components' list"),
    (b'{"components": ["x"]}', "no valid 'components' list"),
])
def test_failures_are_explained(api, failure, message):
    api.failures = [failure]
    with pytest.raises(jlcpcb.JlcpcbError, match=message):
        jlcpcb.search_parts("10k")
    assert len(api.requests) == 1


def test_server_errors_are_retried_once(api):
    api.components = [RESISTOR]
    api.failures = [http_error(503)]
    assert len(jlcpcb.search_parts("10k")) == 1
    api.failures = [http_error(503), http_error(500)]
    with pytest.raises(jlcpcb.JlcpcbError, match="HTTP 500"):
        jlcpcb.search_parts("10k")


def test_package_and_library_type_are_applied_by_the_service(api):
    """Filtering here instead would only see the first 100 parts."""
    api.components = [RESISTOR]
    server.search_jlcpcb_parts("10k", "resistors", package=" 0603 ", library_type="basic")
    assert api.requests[-1][1] == {
        "search": "10k resistor", "in_stock": "true", "package": "0603", "is_basic": "true"}
    server.search_jlcpcb_parts("10k", library_type="preferred")
    assert api.requests[-1][1] == {"search": "10k", "in_stock": "true", "is_preferred": "true"}
    with pytest.raises(ValueError, match="basic, preferred"):
        server.search_jlcpcb_parts("10k", library_type="extended")
