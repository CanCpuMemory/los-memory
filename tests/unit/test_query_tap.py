"""The query tap: one event per real question, and never a reason a search fails.

Every rule has a measured failure behind it (see the module docstring): a retry is
not a second question, a tap that raises would turn a search into an error, and
an unbounded file grows forever in the state directory.
"""
from __future__ import annotations

import json
from pathlib import Path

from memory_tool.ledger import tap


def tap_path(tmp_path: Path) -> Path:
    return tmp_path / "query-tap.jsonl"


def test_record_writes_one_event(tmp_path: Path) -> None:
    row = tap.record("网关 超时", db_path=tmp_path / "s.sqlite3", now=1000.0,
                     hits=3, mode="index+filter", track="key")

    assert row is not None
    assert row["form"] == "short_cjk"
    assert row["source"] == "cli"
    rows = tap.read(db_path=tmp_path / "s.sqlite3")
    assert len(rows) == 1
    assert rows[0]["query"] == "网关 超时"
    assert rows[0]["hits"] == 3
    assert rows[0]["mode"] == "index+filter"
    assert (tap_path(tmp_path).stat().st_mode & 0o777) == 0o600


def test_a_retry_within_the_window_is_one_event(tmp_path: Path) -> None:
    assert tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0) is not None
    assert tap.record("网关", db_path=tmp_path / "s.sqlite3",
                      now=1000.0 + tap.DEDUPE_WINDOW_SECONDS - 1) is None

    assert len(tap.read(db_path=tmp_path / "s.sqlite3")) == 1


def test_a_repeat_after_the_window_is_a_new_event(tmp_path: Path) -> None:
    tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0)
    assert tap.record("网关", db_path=tmp_path / "s.sqlite3",
                      now=1000.0 + tap.DEDUPE_WINDOW_SECONDS + 1) is not None

    assert len(tap.read(db_path=tmp_path / "s.sqlite3")) == 2


def test_the_same_query_from_two_sources_counts_twice(tmp_path: Path) -> None:
    tap.record("网关", source="cli", db_path=tmp_path / "s.sqlite3", now=1000.0)
    tap.record("网关", source="dsh", db_path=tmp_path / "s.sqlite3", now=1000.0)

    rows = tap.read(db_path=tmp_path / "s.sqlite3")
    assert sorted(row["source"] for row in rows) == ["cli", "dsh"]


def test_the_source_env_marks_the_caller(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(tap.SOURCE_ENV, "dsh")

    row = tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert row is not None and row["source"] == "dsh"


def test_switched_off_by_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(tap.TAP_ENV, "off")

    assert tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0) is None
    assert not tap_path(tmp_path).exists()


def test_a_path_in_the_env_redirects_the_tap(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "elsewhere" / "tap.jsonl"
    monkeypatch.setenv(tap.TAP_ENV, str(target))

    tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert target.exists()
    assert not tap_path(tmp_path).exists()


def test_transient_source_marks_the_caller(tmp_path: Path) -> None:
    row = tap.record("网关", source="probe", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert row is not None and row["source"] == "probe"


def test_the_cap_drops_the_oldest_half(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(tap, "CAP_BYTES", 400)
    for index in range(20):
        tap.record(f"query-{index}", db_path=tmp_path / "s.sqlite3",
                   now=1000.0 + index * (tap.DEDUPE_WINDOW_SECONDS + 1))

    rows = tap.read(db_path=tmp_path / "s.sqlite3")
    assert rows, "the cap must keep the newest rows, not empty the file"
    assert rows[-1]["query"] == "query-19"
    assert tap_path(tmp_path).stat().st_size <= 800


def test_an_unwritable_target_is_swallowed(tmp_path: Path) -> None:
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")

    assert tap.record("网关", path=blocker / "tap.jsonl", now=1000.0) is None


def test_corrupt_tail_lines_do_not_block_recording(tmp_path: Path) -> None:
    tap_path(tmp_path).write_text("{not json\n", encoding="utf-8")

    row = tap.record("网关", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert row is not None
    assert [item["query"] for item in tap.read(db_path=tmp_path / "s.sqlite3")] == ["网关"]


def test_summarize_reports_the_gap_to_the_gate() -> None:
    rows = ([{"form": "literal_anchor", "source": "cli"}] * 29
            + [{"form": "short_cjk", "source": "cli"}] * 30
            + [{"form": "conceptual", "source": "dsh"}] * 31)

    report = tap.summarize(rows, threshold=30)

    assert report["satisfied"] is False
    assert report["dsh_satisfied"] is False
    assert report["gap_total"] == 60
    assert report["by_form"]["literal_anchor"] == {
        "total": 29, "client_total": 0, "dsh": 0, "by_source": {"cli": 29},
        "gap": 30, "satisfied": False, "dsh_satisfied": False,
        "hits_known": 0, "zero_hits": 0, "missing_hits": 29,
        "last_seen": None, "zero_rate": None, "last_seen_iso": None}
    assert report["by_form"]["conceptual"]["by_source"] == {"dsh": 31}
    assert report["by_form"]["conceptual"]["client_total"] == 31
    assert report["sources"] == {"cli": 59, "dsh": 31}


def test_cli_probes_never_satisfy_the_gate() -> None:
    """A gate a few shell commands can satisfy is not measuring usage."""
    rows = [{"form": form, "source": "cli"} for form in tap.FORMS for _ in range(30)]

    report = tap.summarize(rows, threshold=30)

    assert report["satisfied"] is False
    assert report["gap_total"] == 90


def test_client_queries_satisfy_it_and_dsh_is_reported_separately() -> None:
    rows = ([{"form": form, "source": "os-seams"} for form in tap.FORMS for _ in range(30)])

    report = tap.summarize(rows, threshold=30)

    assert report["satisfied"] is True
    assert report["dsh_satisfied"] is False


def test_dsh_queries_satisfy_both_readings() -> None:
    rows = [{"form": form, "source": "dsh"} for form in tap.FORMS for _ in range(30)]

    report = tap.summarize(rows, threshold=30)

    assert report["satisfied"] is True
    assert report["dsh_satisfied"] is True


def test_summarize_counts_unclassifiable_rows_separately() -> None:
    report = tap.summarize([{"form": None, "source": "cli"},
                            {"form": "literal_anchor", "source": "cli"}])

    assert report["unknown_form"] == 1
    assert report["events"] == 2


def test_credential_shaped_text_is_redacted_but_the_form_is_kept(tmp_path: Path) -> None:
    row = tap.record("ghp_0123456789abcdef 报错", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert row is not None
    assert "ghp_" not in row["query"]
    assert "<redacted>" in row["query"]
    assert row["redacted"] is True
    assert row["form"] == "literal_anchor"


def test_ordinary_text_is_not_marked_redacted(tmp_path: Path) -> None:
    row = tap.record("网关 超时", db_path=tmp_path / "s.sqlite3", now=1000.0)

    assert row is not None and row["redacted"] is False


def test_a_search_that_finds_nothing_still_counts(tmp_path: Path) -> None:
    row = tap.record("完全不存在的词", db_path=tmp_path / "s.sqlite3", now=1000.0, hits=0)

    assert row is not None and row["hits"] == 0


def test_empty_queries_are_not_events(tmp_path: Path) -> None:
    assert tap.record("   ", db_path=tmp_path / "s.sqlite3", now=1000.0) is None
    assert tap.read(db_path=tmp_path / "s.sqlite3") == []


def test_read_ignores_rows_with_a_bad_timestamp(tmp_path: Path) -> None:
    tap_path(tmp_path).write_text(
        json.dumps({"ts": "nope", "form": "conceptual", "source": "cli"}) + "\n"
        + json.dumps({"ts": 2.0, "form": "conceptual", "source": "cli"}) + "\n",
        encoding="utf-8")

    assert [row["ts"] for row in tap.read(db_path=tmp_path / "s.sqlite3")] == [2.0]


def test_summarize_counts_zero_results_missing_hits_and_last_seen() -> None:
    """`hits` drives a quality column; a row without it is evidence debt.

    Both are counted so the zero-result ratio cannot silently treat a missing
    count as a healthy result (the B6 report prints `zero/total`).
    """
    rows = [
        {"form": "short_cjk", "source": "mcp", "query": "a", "hits": 0, "ts": 1.0},
        {"form": "short_cjk", "source": "mcp", "query": "b", "hits": 3, "ts": 5.0},
        {"form": "short_cjk", "source": "mcp", "query": "c", "ts": 9.0},
    ]

    entry = tap.summarize(rows, threshold=30)["by_form"]["short_cjk"]

    assert entry["hits_known"] == 2
    assert entry["zero_hits"] == 1
    assert entry["missing_hits"] == 1
    assert entry["zero_rate"] == 0.5
    assert entry["last_seen"] == 9.0
    assert entry["last_seen_iso"].endswith("+00:00")
