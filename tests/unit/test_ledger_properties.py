"""Property tests for the ledger's search contract.

These are not example tests: they generate inputs and assert the contract that
the implementation *claims* in its docstrings. The first property already found a
real counterexample (2026-12-05): '（约 3 分钟）' existed in an active unit, but the
2-character term '（约' was routed to the CJK bigram index, which can never contain
a bracket, so the empty candidate set was answered as []. The fix is the routing
predicate in ``_term_path``; these tests keep it from regressing.

The properties:
  1. Any unique substring of the *indexed* text is found (recall is authoritative,
     never worse than a full scan).
  2. ``search`` never raises outside its documented ``ValueError`` codes, for any
     string a caller can pass.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hypothesis import assume, given, settings, strategies as st

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool.ledger import schema  # noqa: E402
from memory_tool.ledger.store import (  # noqa: E402
    Ledger,
    searchable_text,
)

SETTINGS = settings(max_examples=40, deadline=None)


def open_ledger(path: Path) -> tuple[object, Ledger]:
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


@SETTINGS
@given(
    body=st.text(min_size=10, max_size=80),
    start=st.integers(min_value=0, max_value=40),
    width=st.integers(min_value=4, max_value=8),
)
def test_any_unique_substring_of_the_indexed_text_is_found(
    tmp_path_factory, body: str, start: int, width: int
) -> None:
    """A literal that exists in the indexed text must be returned by search.

    The query is taken from ``searchable_text`` (not the raw content), so program
    tokens such as ``[id:…]`` are out of scope by design. The generated body can
    contain punctuation, whitespace and CJK; those are exactly the cases the
    trigram/bigram routing used to lose.
    """
    path = tmp_path_factory.mktemp("ledger-prop") / "ledger.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        content = f"property probe {body}"
        # NUL is a separate, recorded counterexample (see the xfail below): FTS5
        # truncates the indexed text at NUL, so no routing predicate can fix it.
        assume("\x00" not in content)
        indexed = searchable_text(content)
        assume(len(indexed) >= start + width)
        query = indexed[start : start + width].strip()
        assume(len(query) >= 2)
        assume(not any(ch in query for ch in "\n\r\t"))
        with ledger.transaction():
            unit = ledger.add("memory", content, dedupe=False)
        result = ledger.search(query, limit=50)
        assert unit["id"] in {hit["id"] for hit in result["results"]}, (
            f"query {query!r} occurs in the indexed text but was not returned "
            f"(meta={result['meta']})"
        )
    finally:
        conn.close()


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Known counterexample (2026-12-05): FTS5's trigram index truncates text at "
        "NUL, so an empty candidate set is returned for content that exists after "
        "the NUL and the empty-candidate shortcut answers []. Fixing it needs a "
        "stored normalised search_text column plus a SQL scan fallback (a full "
        "Python re-parse costs ~140 ms/query today). Remove this marker when that "
        "lands."
    ),
)
def test_content_after_a_nul_is_searchable(tmp_path: Path) -> None:
    conn, ledger = open_ledger(tmp_path / "s.sqlite3")
    try:
        with ledger.transaction():
            unit = ledger.add("memory", "property probe \x00000000000", dedupe=False)
        result = ledger.search("0000", limit=50)
        assert unit["id"] in {hit["id"] for hit in result["results"]}
    finally:
        conn.close()


@SETTINGS
@given(query=st.text(max_size=300))
def test_search_never_raises_outside_its_documented_codes(tmp_path_factory, query: str) -> None:
    """No caller-supplied text may raise anything but ``empty_query``/``query_too_long``.

    This is the property behind the historical FTS-syntax bug: punctuation used to
    surface raw ``sqlite3.OperationalError``. A fuzzer with quotes, brackets and
    operators is the regression test.
    """
    path = tmp_path_factory.mktemp("ledger-prop") / "ledger.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        with ledger.transaction():
            ledger.add("memory", "网关端口 10090", dedupe=False)
        try:
            ledger.search(query)
        except ValueError as exc:
            assert str(exc) in {"empty_query", "query_too_long"}, str(exc)
    finally:
        conn.close()
