"""N1-N11 at the writable-ledger runtime (not the in-memory contract adapter).

The contract suite (``test_service_contract_negative.py``) proves the shapes.  This
file proves the *durable* runtime keeps them: SQLite receipts, a replay that
survives a connection close, a base-revision conflict that keeps the losing
proposal, retraction that removes derived rows, and an erasure replay after a
backup restore.

Rows N5/N6/N7/N10 are authorization/scope rules of the service layer.  The local
ledger has one implicit principal and no permission epochs, so the runtime test
can only prove the boundary it actually owns: there is no identity argument to
widen, project scope never defaults or guesses, and there is no cursor surface to
serve stale deltas.  The full multi-principal assertions stay in the contract
suite; the docstrings here name that split so a green run is not read as more.
"""
from __future__ import annotations

import inspect
import json
import os
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from memory_tool import ledger_mcp  # noqa: E402
from memory_tool.ledger import schema  # noqa: E402
from memory_tool.ledger.schema import (  # noqa: E402
    IdempotencyConflictError,
    RetractedRecordError,
    RevisionConflictError,
)
from memory_tool.ledger.store import Ledger  # noqa: E402


def open_ledger(path: Path) -> tuple:
    """Open an initialised temp ledger."""
    conn = schema.connect(str(path), create=True)
    return conn, Ledger(conn)


def add(ledger: Ledger, content: str, *, track: str = "memory", **kwargs):
    """Add one entry inside a committed transaction."""
    with ledger.transaction():
        return ledger.add(track, content, **kwargs)


def counts(conn) -> dict[str, int]:
    """Row counts for the tables a write may touch."""
    return {
        name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        for name in ("units", "revisions", "events", "write_receipts", "write_outbox")
    }


def cli(args: list[str], db: Path) -> subprocess.CompletedProcess[str]:
    """Run one ``mem`` command against a pinned temp database."""
    env = dict(os.environ, MEMORY_SERVICE_DB=str(db))
    return subprocess.run(
        [sys.executable, "-m", "memory_tool", "mem", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


# --------------------------------------------------------------------------- N1


def test_n1_one_hundred_replays_are_one_commit(tmp_path: Path) -> None:
    """N1: 100 submissions of one key → one unit, one event, one receipt."""
    conn, ledger = open_ledger(tmp_path / "n1.sqlite3")
    try:
        first = add(ledger, "written once N1", client_event_id="n1-key")
        results = [first] + [
            add(ledger, "written once N1", client_event_id="n1-key") for _ in range(99)
        ]
        assert counts(conn)["units"] == 1
        assert counts(conn)["revisions"] == 1
        assert counts(conn)["events"] == 1
        assert counts(conn)["write_receipts"] == 1
        server_seqs = {item["receipt"]["server_seq"] for item in results}
        assert server_seqs == {first["receipt"]["server_seq"]}
        assert results[0].get("replayed") is None
        assert all(item.get("replayed") is True for item in results[1:])
        assert ledger.status()["receipts"]["accepted"] == 1
    finally:
        conn.close()


# --------------------------------------------------------------------------- N2


def test_n2_same_key_different_payload_is_refused_and_nothing_changes(tmp_path: Path) -> None:
    """N2: the stored write wins; the second payload is refused, not overwritten."""
    conn, ledger = open_ledger(tmp_path / "n2.sqlite3")
    try:
        first = add(ledger, "payload one N2", client_event_id="n2-key")
        before = counts(conn)
        with pytest.raises(IdempotencyConflictError) as excinfo:
            add(ledger, "payload two N2", client_event_id="n2-key")
        assert excinfo.value.code == "idempotency_conflict"
        details = excinfo.value.details
        assert details["stored_payload_hash"] != details["submitted_payload_hash"]
        assert details["stored_receipt"]["server_seq"] == first["receipt"]["server_seq"]
        assert counts(conn) == before
        assert ledger.expand(first["id"])["content"] == "payload one N2"
        assert ledger.search("payload two N2")["results"] == []
    finally:
        conn.close()


def test_n2_cli_maps_the_conflict_to_exit_1_and_a_typed_error(tmp_path: Path) -> None:
    """The CLI is a transport: the 409 becomes exit 1 + ``idempotency_conflict``."""
    db = tmp_path / "n2-cli.sqlite3"
    first = cli(["add", "--track", "memory", "--content", "cli one", "--event-id", "n2-cli"], db)
    assert first.returncode == 0, first.stderr
    second = cli(["add", "--track", "memory", "--content", "cli two", "--event-id", "n2-cli"], db)
    assert second.returncode == 1
    payload = json.loads(second.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "idempotency_conflict"
    assert payload["details"]["client_event_id"] == "n2-cli"

    found = cli(["search", "cli one", "--format", "json"], db)
    assert json.loads(found.stdout)["data"]["results"]
    listed = json.loads(cli(["list", "--track", "memory", "--format", "json"], db).stdout)
    assert len(listed["data"]["results"]) == 1


# --------------------------------------------------------------------------- N3


def test_n3_replay_survives_reopen_and_shuffle_without_duplicates(tmp_path: Path) -> None:
    """N3: a durable outbox replay after a process restart stays keyed, not additive."""
    path = tmp_path / "n3.sqlite3"
    bodies = {f"n3-{index}": f"offline fact {index}" for index in range(24)}

    conn, ledger = open_ledger(path)
    first_seqs: dict[str, int] = {}
    try:
        for key in list(bodies)[:12]:
            receipt = add(ledger, bodies[key], client_event_id=key)["receipt"]
            first_seqs[key] = receipt["server_seq"]
    finally:
        conn.close()  # process interruption

    order = list(bodies)
    random.Random(7).shuffle(order)
    conn, ledger = open_ledger(path)
    try:
        for key in order:
            add(ledger, bodies[key], client_event_id=key)
        for key in order:
            replayed = add(ledger, bodies[key], client_event_id=key)
            assert replayed["replayed"] is True
            if key in first_seqs:
                assert replayed["receipt"]["server_seq"] == first_seqs[key]
        assert counts(conn)["units"] == 24
        assert counts(conn)["revisions"] == 24
        assert counts(conn)["write_receipts"] == 24
        assert conn.execute(
            "SELECT COUNT(DISTINCT client_event_id) FROM write_receipts"
        ).fetchone()[0] == 24
    finally:
        conn.close()


# --------------------------------------------------------------------------- N4


def test_n4_stale_base_revision_conflicts_and_keeps_both_proposals(tmp_path: Path) -> None:
    """N4: one writer wins; the other gets the current revision + its proposal kept."""
    path = tmp_path / "n4.sqlite3"
    conn_a, ledger_a = open_ledger(path)
    conn_b, ledger_b = open_ledger(path)
    try:
        unit_id = add(ledger_a, "base N4")["id"]
        with ledger_b.transaction():
            winner = ledger_b.replace(unit_id, "edited by B", base_revision=1)
        assert winner["revision"] == 2

        with pytest.raises(RevisionConflictError) as excinfo, ledger_a.transaction():
            ledger_a.replace(unit_id, "edited by A", base_revision=1)
        assert excinfo.value.details["current_revision"] == 2
        assert excinfo.value.details["base_revision"] == "1"
        assert excinfo.value.details["receipt"]["state"] == "refused"

        assert ledger_a.expand(unit_id)["content"] == "edited by B"
        events = conn_a.execute(
            "SELECT payload_json FROM events WHERE kind='revision_conflict' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert events is not None
        proposal = json.loads(events["payload_json"])
        assert proposal["submitted_content"] == "edited by A"
        assert proposal["current_revision"] == 2
        # The losing proposal is evidence, not a second head.
        assert conn_a.execute(
            "SELECT COUNT(*) FROM revisions WHERE unit_id=?", (unit_id,)
        ).fetchone()[0] == 2
    finally:
        conn_a.close()
        conn_b.close()


def test_n4_replay_of_a_refused_revision_conflict_keeps_the_refusal(tmp_path: Path) -> None:
    """A refused receipt is replayable without turning into a success or a crash."""
    path = tmp_path / "n4-replay.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        unit_id = add(ledger, "base N4 replay")["id"]
        with ledger.transaction():
            ledger.replace(unit_id, "winner N4 replay", base_revision=1)
        before_conflict = counts(conn)

        with pytest.raises(RevisionConflictError) as first, ledger.transaction():
            ledger.replace(
                unit_id, "loser N4 replay", base_revision=1,
                client_event_id="n4-replay-key",
            )
        receipt = first.value.details["receipt"]
        after_conflict = counts(conn)
        assert after_conflict["events"] == before_conflict["events"] + 1
        assert receipt["state"] == "refused"
        assert receipt["detail"]["result"]["id"] == unit_id
        assert receipt["detail"]["result"]["changed"] is False

        with pytest.raises(RevisionConflictError) as replay, ledger.transaction():
            ledger.replace(
                unit_id, "loser N4 replay", base_revision=1,
                client_event_id="n4-replay-key",
            )
        assert replay.value.details["replayed"] is True
        assert replay.value.details["receipt"]["receipt_id"] == receipt["receipt_id"]
        assert replay.value.details["current_revision"] == 2
        assert counts(conn) == after_conflict
    finally:
        conn.close()


def test_n4_cli_replays_a_refused_conflict_as_exit_1(tmp_path: Path) -> None:
    """The CLI must report the same 409 on retry, not KeyError/exit 2."""
    db = tmp_path / "n4-cli-replay.sqlite3"
    added = cli(["add", "--track", "memory", "--content", "cli base", "--format", "json"], db)
    assert added.returncode == 0, added.stderr
    unit_id = json.loads(added.stdout)["data"]["id"]
    winner = cli(
        ["replace", "--id", unit_id, "--content", "cli winner", "--base-revision", "1",
         "--format", "json"],
        db,
    )
    assert winner.returncode == 0, winner.stderr
    args = [
        "replace", "--id", unit_id, "--content", "cli loser", "--base-revision", "1",
        "--event-id", "n4-cli-replay-key", "--format", "json",
    ]
    first = cli(args, db)
    second = cli(args, db)
    for proc in (first, second):
        assert proc.returncode == 1, proc.stderr
        payload = json.loads(proc.stdout)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "revision_conflict"
        assert payload["details"]["receipt"]["state"] == "refused"
    assert (json.loads(first.stdout)["details"]["receipt"]["receipt_id"]
            == json.loads(second.stdout)["details"]["receipt"]["receipt_id"])


def test_n4_mcp_replays_a_refused_conflict_as_iserror(tmp_path: Path) -> None:
    """The MCP surface must not turn a replayed 409 into a success result."""
    path = tmp_path / "n4-mcp-replay.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        unit_id = add(ledger, "mcp base N4")["id"]
        with ledger.transaction():
            ledger.replace(unit_id, "mcp winner N4", base_revision=1)

        def call() -> dict:
            response = ledger_mcp.dispatch(conn, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_replace",
                    "arguments": {
                        "id": unit_id,
                        "content": "mcp loser N4",
                        "base_revision": "1",
                        "client_event_id": "n4-mcp-replay-key",
                    },
                },
            })
            assert response is not None
            return response["result"]

        first = call()
        replay = call()
        assert first["isError"] is True
        assert replay["isError"] is True
        assert "RevisionConflictError" in replay["content"][0]["text"]
        assert "replayed refusal" in replay["content"][0]["text"]
    finally:
        conn.close()


# --------------------------------------------------------------------------- N5


def test_n5_project_isolation_and_no_client_identity_surface(tmp_path: Path) -> None:
    """N5 boundary: scoped reads leak zero foreign tokens; no owner/space argument exists.

    Full seven-face authorization is contract-layer coverage; this runtime is a
    single-user ledger, so the runtime-owned negative is project isolation plus
    the absence of a client-declared identity field to trust.
    """
    conn, ledger = open_ledger(tmp_path / "n5.sqlite3")
    try:
        add(ledger, "alpha fact N5TOKENALPHA", track="key", project="proj-alpha")
        add(ledger, "beta fact N5TOKENBETA", track="key", project="proj-beta")

        alpha = ledger.search("N5TOKEN", project="proj-alpha")
        beta = ledger.search("N5TOKEN", project="proj-beta")
        assert "n5tokenalpha" in json.dumps(alpha).lower()
        assert "n5tokenbeta" not in json.dumps(alpha).lower()
        assert "n5tokenbeta" in json.dumps(beta).lower()
        assert "n5tokenalpha" not in json.dumps(beta).lower()
        assert "n5tokenbeta" not in json.dumps(
            [item.brief() for item in ledger.list_units(track="key", project="proj-alpha")]
        ).lower()

        methods = (ledger.add, ledger.replace, ledger.supersede, ledger.archive, ledger.retract)
        for method in methods:
            assert "owner_id" not in inspect.signature(method).parameters
            assert "space_id" not in inspect.signature(method).parameters
            assert "visibility" not in inspect.signature(method).parameters
    finally:
        conn.close()


def test_n5_cli_and_mcp_reject_a_self_declared_owner(tmp_path: Path) -> None:
    """A client-supplied owner is not a field of the runtime's wire shapes."""
    db = tmp_path / "n5-surface.sqlite3"
    schema.connect(str(db), create=True).close()
    rejected = cli(["add", "--track", "memory", "--content", "x", "--owner-id", "owner-b"], db)
    assert rejected.returncode == 2

    conn = schema.connect(str(db), create=False)
    try:
        response = ledger_mcp.dispatch(
            conn,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_add", "arguments": {
                    "track": "memory", "content": "x", "owner_id": "owner-b",
                }},
            },
        )
        assert response["error"]["code"] == -32602
        assert "owner_id" in response["error"]["message"]
    finally:
        conn.close()


# --------------------------------------------------------------------------- N6


def test_n6_a_missing_project_is_refused_not_defaulted(tmp_path: Path) -> None:
    """N6 boundary: no scope widening because a missing project is not a wildcard."""
    conn, ledger = open_ledger(tmp_path / "n6.sqlite3")
    try:
        with pytest.raises(ValueError, match="project_required"):
            add(ledger, "key fact", track="key")
        assert counts(conn)["units"] == 0

        add(ledger, "key fact for alpha", track="key", project="proj-alpha")
        assert ledger.search("key fact", project="proj-beta")["results"] == []
        rows = ledger.list_units(track="key", project="proj-beta")
        assert rows == []
    finally:
        conn.close()


# --------------------------------------------------------------------------- N7


def test_n7_project_identity_is_explicit_and_never_guessed(tmp_path: Path) -> None:
    """N7 boundary: a slug maps only when registered; a path is never reduced to its basename."""
    conn = schema.connect(str(tmp_path / "n7.sqlite3"), create=True)
    ledger = Ledger(conn, project_slugs={"2d4994d462af": "dsfolder"})
    try:
        assert ledger.resolve_project("dsfolder") == "2d4994d462af"
        assert ledger.resolve_project("2d4994d462af") == "2d4994d462af"
        assert ledger.resolve_project("/Users/me/a/dsfolder") == "/Users/me/a/dsfolder"
        assert ledger.resolve_project("unregistered-name") == "unregistered-name"
    finally:
        conn.close()


# --------------------------------------------------------------------------- N8


def test_n8_retraction_blocks_canonical_reads_and_unindexes(tmp_path: Path) -> None:
    """N8: retract hides the fact, keeps history, and rebuild cannot resurrect it."""
    conn, ledger = open_ledger(tmp_path / "n8.sqlite3")
    try:
        unit = add(ledger, "DISAPPEARINGTOKEN fact")
        unit_id = unit["id"]
        assert ledger.search("DISAPPEARINGTOKEN")["results"]

        with ledger.transaction():
            receipt = ledger.retract(unit_id, reason="wrong fact")
        assert receipt["state"] == "retracted"
        assert receipt["receipt"]["stages"]["canonical_committed"] is True
        assert receipt["receipt"]["stages"]["lexical_ready"] is True
        assert ledger.search("DISAPPEARINGTOKEN")["results"] == []
        assert unit_id not in {row.id for row in ledger.list_units(state="active")}
        assert unit_id in {row.id for row in ledger.list_units(state="retracted")}

        with pytest.raises(RetractedRecordError):
            ledger.expand(unit_id)
        history = ledger.expand(unit_id, allow_retracted=True)
        assert history["lifecycle"] == "retracted"
        assert "DISAPPEARINGTOKEN" in history["content"]

        tombstone = ledger.tombstones()[0]
        assert "DISAPPEARINGTOKEN" not in json.dumps(tombstone)
        assert conn.execute(
            "SELECT COUNT(*) FROM units_fts WHERE unit_id=?", (unit_id,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM cjk_bigrams WHERE unit_id=?", (unit_id,)
        ).fetchone()[0] == 0

        ledger.rebuild_index()
        assert ledger.search("DISAPPEARINGTOKEN")["results"] == []
        with pytest.raises(RetractedRecordError), ledger.transaction():
            ledger.restore(unit_id)
        with pytest.raises(RetractedRecordError), ledger.transaction():
            ledger.replace(unit_id, "edited back in")
    finally:
        conn.close()


# --------------------------------------------------------------------------- N9


def test_n9_restore_then_replay_erasure_list_does_not_resurrect(tmp_path: Path) -> None:
    """N9: a pre-erase backup can be reopened, then the tombstone replay removes it again."""
    path = tmp_path / "n9.sqlite3"
    backup = tmp_path / "n9-backup.sqlite3"
    conn, ledger = open_ledger(path)
    try:
        unit_id = add(ledger, "ERASEDTOKEN must not return")["id"]
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copy2(path, backup)
        with ledger.transaction():
            erased = ledger.erase(unit_id, reason="test erase")
        assert erased["remaining"] == {"revisions": 0, "fts_rows": 0, "bigram_rows": 0}
        tombstones = ledger.tombstones()
        assert [item["unit_id"] for item in tombstones] == [unit_id]
    finally:
        conn.close()

    restored_conn, restored = open_ledger(backup)
    try:
        # The backup was taken before the erase: the unit is really back.
        assert restored.search("ERASEDTOKEN")["results"]
        with restored.transaction():
            result = restored.replay_tombstones(tombstones)
        assert result["units_removed"] == 1
        assert restored.search("ERASEDTOKEN")["results"] == []
        assert restored.tombstones()[0]["unit_id"] == unit_id
        restored.rebuild_index()
        assert restored.search("ERASEDTOKEN")["results"] == []
    finally:
        restored_conn.close()


# -------------------------------------------------------------------------- N10


def test_n10_the_runtime_has_no_stale_cursor_surface(tmp_path: Path) -> None:
    """N10 boundary: this runtime has no cursor at all, so it cannot serve a stale one.

    Epoch-bound cursors and ``resnapshot_required`` belong to the multi-principal
    service; the contract suite owns that assertion.  A runtime without the
    surface is the local negative control: no caller can receive deltas from it.
    """
    conn, ledger = open_ledger(tmp_path / "n10.sqlite3")
    try:
        status = ledger.status()
        assert "cursor" not in status
        assert "permission_epoch" not in status
        response = ledger_mcp.dispatch(
            conn,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "memory_changelog", "arguments": {"cursor": "old"}},
            },
        )
        assert response["error"]["code"] == -32602
    finally:
        conn.close()


# -------------------------------------------------------------------------- N11


def test_n11_three_client_identities_write_and_read_receipts(tmp_path: Path) -> None:
    """N11: three clients write, search their own facts and inspect the same receipt shape.

    The three identities are the same CLI transport with different ``--actor``
    values.  The real DSH host-tool loop is exercised separately; this row proves
    the receipt/stage contract is identical across clients rather than only that
    tool discovery works.
    """
    db = tmp_path / "n11.sqlite3"
    cases = {
        "codex": "N11CODEX fact",
        "kimi": "N11KIMI fact",
        "grok": "N11GROK fact",
    }
    for actor, content in cases.items():
        result = cli([
            "add", "--track", "memory", "--content", content,
            "--actor", actor, "--event-id", f"n11-{actor}",
        ], db)
        assert result.returncode == 0, result.stderr
        data = json.loads(result.stdout)["data"]
        receipt = data["receipt"]
        assert receipt["stages"] == {
            "canonical_committed": True,
            "lexical_ready": True,
            "semantic_ready": False,
            "graph_ready": False,
        }
        assert receipt["client_event_id"] == f"n11-{actor}"
        read = cli(["receipt", "--event-id", f"n11-{actor}", "--format", "json"], db)
        assert read.returncode == 0
        assert json.loads(read.stdout)["data"]["receipt"]["receipt_id"] == data["receipt_id"]
        found = cli(["search", content.split()[0], "--format", "json"], db)
        assert json.loads(found.stdout)["data"]["results"]


# ------------------------------------------------------- receipt / outbox shapes


def test_receipt_and_outbox_stages_are_observable(tmp_path: Path) -> None:
    """The receipt bits and the projection outbox are separately observable."""
    conn, ledger = open_ledger(tmp_path / "stages.sqlite3")
    try:
        added = add(ledger, "stage probe", client_event_id="stage-1")
        receipt = added["receipt"]
        assert receipt["stages"]["canonical_committed"] is True
        assert receipt["stages"]["lexical_ready"] is True
        assert receipt["stages"]["semantic_ready"] is False
        assert "semantic_unavailable" in {item["name"] for item in receipt["degradations"]}
        jobs = conn.execute("SELECT state, operation FROM write_outbox").fetchall()
        assert [(row["state"], row["operation"]) for row in jobs] == [("done", "project.index")]
        assert ledger.status()["outbox"]["done"] == 1
        assert ledger.status()["receipts"]["accepted"] == 1

        with ledger.transaction():
            ledger.retract(added["id"], reason="stage probe retract")
        assert ledger.status()["outbox"]["done"] == 2
        ops = {row["operation"] for row in conn.execute("SELECT operation FROM write_outbox")}
        assert ops == {"project.index", "project.unindex"}
    finally:
        conn.close()
