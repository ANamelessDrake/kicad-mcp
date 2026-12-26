"""JLCPCB parts search via the JLCSearch public API (jlcsearch.tscircuit.com).

No authentication required. Uses stdlib only.

Everything goes through the /components endpoint. The API also has endpoints
per part type (/resistors, /mosfets...), but those ignore the search text and
return their 100 best-stocked parts whatever was asked for, and /components
ignores a category parameter. So a category is applied here: its word is added
to the search and the answer is filtered.
"""

from __future__ import annotations

import difflib
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from functools import lru_cache

from . import validate

_BASE_URL = "https://jlcsearch.tscircuit.com"
_HEADERS = {"User-Agent": "kicad-mcp/0.1"}
_TIMEOUT_S = 30  # uncached searches can take over 20 s
_RETRY_DELAY_S = 1.0

# The API returns at most this many parts and has no paging.
API_MAX_PARTS = 100

LIBRARY_TYPES = ("basic", "preferred")


class JlcpcbError(RuntimeError):
    """The JLCPCB parts service could not be reached or gave an unusable answer."""


def _http_error_message(exc: urllib.error.HTTPError, path: str) -> str:
    message = f"The JLCPCB parts service answered HTTP {exc.code} for /{path}."
    try:
        detail = json.loads(exc.read().decode("utf-8")).get("message")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        detail = None
    if detail:
        message += f" It says: {detail}"
    if exc.code == 429:
        message += " Too many requests; wait before retrying."
    return message


def _read(req: urllib.request.Request) -> bytes:
    """Fetch a request, trying once more if the server fails (it does so sporadically)."""
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code < 500:
            raise
    time.sleep(_RETRY_DELAY_S)
    with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
        return resp.read()


def _api_get(path: str, params: dict[str, str] | None = None) -> dict:
    """GET a JSON object from the JLCSearch API. Raises JlcpcbError on any failure."""
    url = f"{_BASE_URL}/{path}"
    if params:
        url += f"?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=_HEADERS)
    try:
        body = _read(req)
    except urllib.error.HTTPError as exc:
        raise JlcpcbError(_http_error_message(exc, path)) from exc
    except (OSError, http.client.HTTPException) as exc:  # URLError and timeouts are OSErrors
        reason = getattr(exc, "reason", None) or exc
        raise JlcpcbError(
            f"Cannot reach the JLCPCB parts service at {_BASE_URL}: {reason}"
        ) from exc
    try:
        data = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        raise JlcpcbError(
            f"The JLCPCB parts service returned something other than JSON for /{path}."
        ) from exc
    if not isinstance(data, dict):
        raise JlcpcbError(f"Unexpected answer from the JLCPCB parts service for /{path}.")
    return data


def _api_list(path: str, key: str, params: dict[str, str] | None = None) -> list[dict]:
    """The list of objects under `key` in an API answer."""
    items = _api_get(path, params).get(key)
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise JlcpcbError(
            f"The JLCPCB parts service's answer for /{path} has no valid {key!r} list; "
            "the API may have changed."
        )
    return items


@dataclass
class JLCPart:
    lcsc: int
    mfr: str
    package: str
    description: str
    stock: int
    price: list[dict] = field(default_factory=list)
    category: str = ""
    subcategory: str = ""
    is_basic: bool = False
    is_preferred: bool = False


@dataclass
class SearchResult:
    """Parts found, and whether the API's answer was cut off before filtering."""

    parts: list[JLCPart]
    truncated: bool


# ── Categories ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Category:
    """How to select a category: an extra search word and a pattern to check."""

    search: str
    pattern: str


# JLCPCB spreads a part type over several differently named categories, so
# common types are matched by words in the category, subcategory or description.
_PART_TYPES: dict[str, _Category] = {
    "resistor": _Category("resistor", r"resistor|resistance"),
    "capacitor": _Category("capacitor", r"capacitor"),
    "inductor": _Category("inductor", r"inductor"),
    "diode": _Category("diode", r"diode"),
    "led": _Category("led", r"\bleds?\b|light emitting"),
    "mosfet": _Category("mosfet", r"mosfet"),
    "bjt": _Category("bjt", r"\bbjt\b|bipolar"),
    "transistor": _Category("", r"transistor|mosfet|\bbjt\b|bipolar|igbt"),
    "microcontroller": _Category("", r"microcontroller|\bmcu\b"),
    "connector": _Category("", r"connector|header|terminal|housing"),
    "crystal": _Category("crystal", r"crystal"),
    "fuse": _Category("fuse", r"fuse"),
    "relay": _Category("relay", r"relay"),
    "ldo": _Category("ldo", r"\bldo\b|linear voltage regulator"),
}


def _singular(word: str) -> str:
    return re.sub(r"s$", "", word.strip().lower())


def _category_text(raw: dict) -> str:
    """Text that says what kind of part this is."""
    labels = f"{raw.get('category') or ''} {raw.get('subcategory') or ''}".strip()
    # Many parts have no category, but their description ends with it
    return labels or str(raw.get("description") or "")


@lru_cache(maxsize=1)
def _category_names() -> tuple[str, ...]:
    return tuple(
        str(c["category"]) for c in list_categories() if c.get("category")
    )


def _unknown_category(category: str) -> ValueError:
    part_types = {f"{t}s": f"{t}s" for t in _PART_TYPES}
    names = {n.lower(): n for n in _category_names()} | part_types
    close = difflib.get_close_matches(category.lower(), names, 3, 0.5)
    suggestion = [names[c] for c in close] or part_types
    return ValueError(
        f"Unknown JLCPCB category {category!r}. Try {', '.join(suggestion)}, "
        "a name from list_jlcpcb_categories, or no category."
    )


# ── Search ──────────────────────────────────────────────────────────────────


def _components(search: str, in_stock: bool, **extra: str) -> list[dict]:
    params = {"search": search, **extra}
    if in_stock:
        params["in_stock"] = "true"
    return _api_list("components/list.json", "components", params)


def _fetch(
    query: str, category: str | None, in_stock: bool, filters: dict[str, str]
) -> tuple[list[dict], bool]:
    """Raw parts for a query and category, and whether the API cut its answer.

    filters: further API parameters, applied before it cuts.
    """
    if not category or not category.strip():
        found = _components(query, in_stock, **filters)
        return found, len(found) >= API_MAX_PARTS

    part_type = _PART_TYPES.get(_singular(category))
    if part_type is not None:
        words = query
        if part_type.search and part_type.search not in query.lower():
            words = f"{query} {part_type.search}".strip()
        found = _components(words, in_stock, **filters)
        pattern = re.compile(part_type.pattern, re.IGNORECASE)
        matching = [p for p in found if pattern.search(_category_text(p))]
        return matching, len(found) >= API_MAX_PARTS

    wanted = category.strip().lower()
    if wanted in (name.lower() for name in _category_names()):
        found = _components(query, in_stock, **filters)
        matching = [p for p in found if str(p.get("category") or "").lower() == wanted]
        return matching, len(found) >= API_MAX_PARTS

    # Subcategories can't be listed, but the API filters on an exact name
    subcategory = category.strip()
    found = _components(query, in_stock, subcategory_name=subcategory, **filters)
    if not found and not _components("", False, subcategory_name=subcategory):
        raise _unknown_category(category)
    return found, len(found) >= API_MAX_PARTS


def search(
    query: str, category: str | None = None, in_stock: bool = True, limit: int = 30,
    package: str | None = None, library_type: str | None = None,
) -> SearchResult:
    """Search JLCPCB parts by keywords, most stocked first.

    category is a common part type ("resistors", "MOSFETs"), a category name
    from list_categories, or an exact subcategory name. package is JLCPCB's
    exact name ("0603", "SOT-23-5"); library_type is "basic" or "preferred".
    The service applies these two before it cuts its answer to 100 parts.

    Raises ValueError for an unknown category or bad limit and JlcpcbError
    when the service fails.
    """
    limit = validate.count(limit, "limit")
    filters = {"package": package.strip()} if package and package.strip() else {}
    if library_type is not None:
        if library_type not in LIBRARY_TYPES:
            raise ValueError(f"library_type must be one of {', '.join(LIBRARY_TYPES)}, "
                             f"not {library_type!r}.")
        filters[f"is_{library_type}"] = "true"
    found, cut = _fetch(query, category, in_stock, filters)
    if in_stock:
        found = [p for p in found if _to_int(p.get("stock")) > 0]
    return SearchResult([_parse_part(p) for p in found[:limit]], cut or len(found) > limit)


def search_parts(
    query: str, category: str | None = None, in_stock: bool = True, limit: int = 30
) -> list[JLCPart]:
    """The parts found by search()."""
    return search(query, category, in_stock, limit).parts


def get_part(lcsc_number: int | str) -> JLCPart | None:
    """Get a specific part by LCSC number (e.g., 21190 or "C21190")."""
    match = re.fullmatch(r"[Cc]?0*(\d+)", str(lcsc_number).strip())
    if not match:
        raise ValueError(f"{lcsc_number!r} is not an LCSC part number; expected e.g. 'C21190'.")
    number = match.group(1)
    for raw in _components(f"C{number}", in_stock=False):
        if str(raw.get("lcsc", "")) == number:
            return _parse_part(raw)
    return None


def list_categories() -> list[dict]:
    """JLCPCB's categories, each with one example subcategory."""
    return _api_list("categories/list.json", "categories")


# ── Parsing ─────────────────────────────────────────────────────────────────


def _to_int(value: object) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def _parse_price_tiers(text: str) -> list[dict]:
    """Parse "1-49:0.2712,50-149:0.225,5000-:0.08" into quantity breaks (USD each)."""
    tiers = []
    for tier in text.split(","):
        qty, _, unit = tier.partition(":")
        lo, _, hi = qty.partition("-")
        try:
            tiers.append({"min_qty": int(lo), "max_qty": int(hi) if hi else None,
                          "price": float(unit)})
        except ValueError:
            continue
    return tiers


def _parse_part(raw: dict) -> JLCPart:
    price = raw.get("price")
    return JLCPart(
        lcsc=_to_int(raw.get("lcsc")),
        mfr=raw.get("mfr") or "",
        package=raw.get("package") or "",
        description=raw.get("description") or "",
        stock=_to_int(raw.get("stock")),
        price=_parse_price_tiers(price) if isinstance(price, str) else [],
        category=raw.get("category") or "",
        subcategory=raw.get("subcategory") or "",
        is_basic=bool(raw.get("is_basic")),
        is_preferred=bool(raw.get("is_preferred")),
    )
