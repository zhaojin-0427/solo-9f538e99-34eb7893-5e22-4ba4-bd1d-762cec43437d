from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db import init_db
from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    init_db(engine)
    SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
    # The lifespan opens the DB from DATABASE_URL; point it at this test's file
    # so every test starts from an empty, isolated database.
    monkeypatch.setenv("DATABASE_URL", db_url)
    app.state.SessionLocal = SessionLocal
    with TestClient(app) as c:
        yield c
    engine.dispose()


def make_batch(client, tolerance, pieces, slots):
    """Record a batch; creation already runs the issuing pass."""
    r = client.post(
        "/batches",
        json={"tolerance_mm": tolerance, "pieces": pieces, "slots": slots},
    )
    assert r.status_code == 201, r.text
    return r.json()


def piece(no, a, b):
    return {"temp_no": no, "length_a": a, "length_b": b}


def slot(no, a, b):
    return {"slot_no": no, "length_a": a, "length_b": b}


# --------------------------------------------------------------------------- #
# Matching logic (unit-level, via the brute-force oracle)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "sizes,tolerance",
    [
        ([(100, 200), (101, 201)], 1),
        ([(100, 200), (102, 200)], 1),
        ([(100, 200), (100, 202)], 2),
    ],
)
def test_compatibility_requires_both_within_tolerance(sizes, tolerance):
    from app.matching import Piece, Slot, analyze, compatible

    pieces = [Piece(i, f"P{i}", *s) for i, s in enumerate(sizes)]
    slot = Slot(0, "S0", 100, 200)
    for p in pieces:
        assert compatible(p, slot, tolerance) == (
            abs(p.length_a - 100) <= tolerance and abs(p.length_b - 200) <= tolerance
        )
    assert analyze(pieces, [slot], tolerance).matchable is False  # sizes differ


def test_forced_prediction_matches_brute_force_seeded():
    import random

    from app.matching import (
        Piece,
        Slot,
        analyze,
        brute_forced,
        enumerate_full_matchings,
    )

    rng = random.Random(20261202)
    for _ in range(60):
        n = rng.randint(1, 5)
        tol = rng.randint(0, 4)
        pieces = [
            Piece(i, f"T{i}", rng.randint(90, 110), rng.randint(190, 210))
            for i in range(n)
        ]
        slots = [
            Slot(i, f"S{i}", rng.randint(90, 110), rng.randint(190, 210))
            for i in range(n)
        ]
        fast = analyze(pieces, slots, tol)
        matchings = enumerate_full_matchings(pieces, slots, tol)
        assert fast.matchable == bool(matchings)
        assert fast.forced == brute_forced(pieces, slots, tol)


# --------------------------------------------------------------------------- #
# Entry validation
# --------------------------------------------------------------------------- #


def test_rejects_more_than_40_pieces(client):
    pieces = [piece(f"T{i}", 100, 100) for i in range(41)]
    slots = [slot(f"S{i}", 100, 100) for i in range(41)]
    r = client.post("/batches", json={"tolerance_mm": 0, "pieces": pieces, "slots": slots})
    assert r.status_code == 422


def test_rejects_unequal_piece_and_slot_counts(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [piece("T0", 100, 100), piece("T1", 101, 100)],
            "slots": [slot("S0", 100, 100)],
        },
    )
    assert r.status_code == 422


def test_rejects_duplicate_temp_numbers(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [piece("T0", 100, 100), piece("T0", 101, 100)],
            "slots": [slot("S0", 100, 100), slot("S1", 101, 100)],
        },
    )
    assert r.status_code == 422


def test_rejects_float_measurements(client):
    r = client.post(
        "/batches",
        json={
            "tolerance_mm": 1,
            "pieces": [{"temp_no": "T0", "length_a": 100.5, "length_b": 100}],
            "slots": [slot("S0", 100, 100)],
        },
    )
    assert r.status_code == 422


def test_accepts_full_40_when_unambiguous(client):
    pieces = [piece(f"T{i}", 100 + i * 10, 100) for i in range(40)]
    slots = [slot(f"S{i}", 100 + i * 10, 100) for i in range(40)]
    body = make_batch(client, 0, pieces, slots)
    assert len(body["tags"]) == 40
    assert all(t["status"] == "issued" for t in body["tags"])


# --------------------------------------------------------------------------- #
# Issuing rules
# --------------------------------------------------------------------------- #


def test_issues_only_forced_pieces(client):
    # Two pieces within tolerance of the same slot -> ambiguity.
    body = make_batch(
        client,
        tolerance=2,
        pieces=[piece("T0", 100, 100), piece("T1", 100, 100), piece("T2", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 100, 100), slot("S2", 300, 300)],
    )
    tags = {t["temp_no"]: t["slot_no"] for t in body["tags"]}
    assert "T0" not in tags and "T1" not in tags
    assert tags == {"T2": "S2"}


def test_ambiguity_only_blocks_its_own_cluster(client):
    # A2 is interchangeable with A1, so neither may be tagged; B1 is forced
    # and must still be tagged (the batch is matchable, one pairing is unique).
    body = make_batch(
        client,
        tolerance=1,
        pieces=[
            piece("A1", 100, 100),
            piece("A2", 100, 100),
            piece("B1", 500, 500),
        ],
        slots=[slot("X1", 100, 100), slot("X2", 100, 100), slot("Y1", 500, 500)],
    )
    assert [t["temp_no"] for t in body["tags"]] == ["B1"]
    analysis = client.get(f"/batches/{body['batch']['id']}/analysis").json()
    ambiguous = {a["temp_no"] for a in analysis["ambiguous"]}
    assert ambiguous == {"A1", "A2"}


def test_no_issue_when_batch_cannot_be_completed(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100), piece("T1", 200, 200)],
        slots=[slot("S0", 100, 100), slot("S1", 999, 999)],
    )
    assert body["batch"]["issued_count"] == 0
    r = client.post(f"/batches/{body['batch']['id']}/issue")
    assert r.json()["matchable"] is False
    assert r.json()["newly_issued"] == []


def test_remeasure_demotes_to_pending_and_reserves(client):
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    assert len(body["tags"]) == 2
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    # Move T0 far away: its old pairing is no longer forced.
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["newly_pending"][0]["status"] == "pending"
    # The batch is now unmatched, so T1 is also pending.
    assert out["matchable"] is False
    assert all(t["status"] == "pending" for t in out["newly_pending"] + out["remaining_issued"])
    detail = client.get(f"/batches/{bid}").json()
    assert detail["batch"]["pending_count"] == 2
    assert detail["batch"]["issued_count"] == 0
    # Fix T0's size back so the batch matches again, but the pending tags
    # still reserve their piece/slot: the issue pass must not hand out a
    # second tag for them.
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 100})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert issue["matchable"] is True
    assert issue["newly_issued"] == []
    assert {t["temp_no"] for t in issue["pending"]} == {"T0", "T1"}
    # The batch is fully proven again, but neither pending tag is auto-promoted.
    assert issue["issued"] == []


def test_remeasure_keeps_issue_when_still_forced(client):
    body = make_batch(
        client,
        tolerance=2,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_b": 101})
    assert r.status_code == 200
    out = r.json()
    assert out["newly_pending"] == []
    assert len(out["remaining_issued"]) == 2


def test_remeasure_full_mismatch_stops_issue(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    r = client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 200})
    out = r.json()
    assert out["matchable"] is False
    assert out["newly_issued"] == []
    t0_after = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                    if t["temp_no"] == "T0")
    assert t0_after["status"] == "pending"


# --------------------------------------------------------------------------- #
# Reveal rules
# --------------------------------------------------------------------------- #


def test_reveal_requires_confirm_and_pending(client):
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    pending = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                   if t["temp_no"] == "T0")
    assert pending["status"] == "pending"
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": False})
    assert r.status_code == 400
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    assert r.status_code == 200
    assert r.json()["tag"]["status"] == "revealed"
    detail = client.get(f"/batches/{bid}").json()
    revealed = next(t for t in detail["tags"] if t["id"] == pending["id"])
    assert revealed["status"] == "revealed"
    # The other tag is still pending and keeps its reservation.
    assert detail["batch"]["pending_count"] == 1
    r2 = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    assert r2.status_code == 409
    assert r2.json()["detail"]


def test_reveal_issued_tag_is_rejected(client):
    body = make_batch(
        client,
        tolerance=0,
        pieces=[piece("T0", 100, 100)],
        slots=[slot("S0", 100, 100)],
    )
    tag = body["tags"][0]
    r = client.post(f"/tags/{tag['id']}/reveal", json={"confirm": True})
    assert r.status_code == 409


def test_reveal_releases_slot_for_reissue(client):
    """A revealed tag frees its piece and slot for a fresh issue."""
    body = make_batch(
        client,
        tolerance=1,
        pieces=[piece("T0", 100, 100), piece("T1", 300, 300)],
        slots=[slot("S0", 100, 100), slot("S1", 300, 300)],
    )
    bid = body["batch"]["id"]
    t0 = next(t for t in body["tags"] if t["temp_no"] == "T0")
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 500})
    pending = next(t for t in client.get(f"/batches/{bid}").json()["tags"]
                   if t["temp_no"] == "T0")
    client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True})
    # Now fix T0's measurement again so the batch matches.
    client.patch(f"/batches/{bid}/pieces/{t0['piece_id']}", json={"length_a": 100})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert issue["matchable"] is True
    # T0's old tag was revealed, so it is free to receive a fresh tag.
    assert any(t["temp_no"] == "T0" for t in issue["newly_issued"])


# --------------------------------------------------------------------------- #
# Demo / OpenAPI documentation
# --------------------------------------------------------------------------- #


def test_docs_serve_openapi(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for expected in [
        "/batches",
        "/batches/{batch_id}/issue",
        "/batches/{batch_id}/pieces/{piece_id}",
        "/tags/{tag_id}/reveal",
        "/demo/batches",
    ]:
        assert expected in paths
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200


def test_demo_batch_workflow(client):
    created = client.post("/demo/batches").json()
    assert created["batch"]["piece_count"] == 4
    # Recording already issues from the booked sizes: exactly one full matching.
    assert created["batch"]["issued_count"] == 4
    bid = created["batch"]["id"]
    issued = client.post(f"/batches/{bid}/issue").json()
    assert issued["matchable"] is True
    assert issued["newly_issued"] == []  # nothing left to issue
    assert len(issued["issued"]) == 4
    body = client.get(f"/batches/{bid}").json()
    t02 = next(t for t in body["tags"] if t["temp_no"] == "T-02")

    # Correct T-02 so it becomes interchangeable with T-01 at P-A/P-B.
    out = client.patch(
        f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 101}
    ).json()
    assert out["matchable"] is True
    assert {t["temp_no"] for t in out["newly_pending"]} == {"T-01", "T-02"}
    assert {t["temp_no"] for t in out["remaining_issued"]} == {"T-03", "T-04"}
    assert out["newly_issued"] == []

    # Reveal the T-02 pending tag: its piece and slot are released.
    pending = next(
        t for t in client.get(f"/batches/{bid}").json()["tags"]
        if t["temp_no"] == "T-02"
    )
    r = client.post(f"/tags/{pending['id']}/reveal", json={"confirm": True}).json()
    assert r["released_piece_id"] == t02["piece_id"]

    # Restore T-02 and re-issue: the released piece receives a fresh tag.
    client.patch(f"/batches/{bid}/pieces/{t02['piece_id']}", json={"length_b": 102})
    issue = client.post(f"/batches/{bid}/issue").json()
    assert any(t["temp_no"] == "T-02" for t in issue["newly_issued"])


# --------------------------------------------------------------------------- #
# 补发 queue: GET /batches?reissuable=true
# --------------------------------------------------------------------------- #


def make_independent_batch(client, n, tolerance=0):
    """n independent forced pairs (piece i uniquely fits slot i); all issued."""
    sizes = [100 + i * 10 for i in range(n)]
    return make_batch(
        client,
        tolerance,
        [piece(f"T{i}", s, s) for i, s in enumerate(sizes)],
        [slot(f"S{i}", s, s) for i, s in enumerate(sizes)],
    )


def demote_and_reveal_all(client, bid):
    """Break the batch, reveal every pending tag, then restore the batch.

    After this the whole batch is matchable again and every piece/slot is
    free of live tags, so its forced pairs are all re-issuable.
    """
    detail = client.get(f"/batches/{bid}").json()
    p = detail["pieces"][0]
    orig_a, orig_b = p["length_a"], p["length_b"]
    r = client.patch(f"/batches/{bid}/pieces/{p['id']}", json={"length_a": 9999})
    assert r.status_code == 200, r.text
    for tag in client.get(f"/batches/{bid}").json()["tags"]:
        if tag["status"] == "pending":
            assert client.post(
                f"/tags/{tag['id']}/reveal", json={"confirm": True}
            ).status_code == 200
    r = client.patch(
        f"/batches/{bid}/pieces/{p['id']}",
        json={"length_a": orig_a, "length_b": orig_b},
    )
    assert r.status_code == 200, r.text


def reissuable(client, **params):
    r = client.get("/batches", params={"reissuable": "true", **params})
    assert r.status_code == 200, r.text
    return r.json()


def test_list_without_filter_returns_batch_summaries(client):
    b1 = make_independent_batch(client, 1)["batch"]["id"]
    b2 = make_independent_batch(client, 2)["batch"]["id"]
    for params in ({}, {"reissuable": "false"}):
        rows = client.get("/batches", params=params).json()
        assert [row["id"] for row in rows] == [b1, b2]
        assert all("piece_count" in row and "issued_count" in row for row in rows)
        assert all("reissuable_count" not in row for row in rows)


def test_reissuable_lists_only_batches_with_new_tags(client):
    b1 = make_independent_batch(client, 1)["batch"]["id"]
    b2 = make_independent_batch(client, 2)["batch"]["id"]
    # Fully issued batch: nothing new to issue.
    make_independent_batch(client, 1)
    # Unmatchable batch: 停发, never re-issuable.
    make_batch(
        client, 0, [piece("T0", 100, 100)], [slot("S0", 999, 999)]
    )
    assert reissuable(client) == []

    demote_and_reveal_all(client, b2)
    rows = reissuable(client)
    assert rows == [{"batch_id": b2, "reissuable_count": 2}]

    demote_and_reveal_all(client, b1)
    assert reissuable(client) == [
        {"batch_id": b2, "reissuable_count": 2},
        {"batch_id": b1, "reissuable_count": 1},
    ]


def test_reissuable_ordering_and_limit(client):
    b1 = make_independent_batch(client, 1)["batch"]["id"]
    b2 = make_independent_batch(client, 3)["batch"]["id"]
    b3 = make_independent_batch(client, 3)["batch"]["id"]
    b4 = make_independent_batch(client, 2)["batch"]["id"]
    for bid in (b1, b2, b3, b4):
        demote_and_reveal_all(client, bid)

    assert reissuable(client) == [
        {"batch_id": b2, "reissuable_count": 3},  # tie: lower batch id first
        {"batch_id": b3, "reissuable_count": 3},
        {"batch_id": b4, "reissuable_count": 2},
        {"batch_id": b1, "reissuable_count": 1},
    ]
    assert reissuable(client, limit=1) == [
        {"batch_id": b2, "reissuable_count": 3}
    ]
    assert [r["batch_id"] for r in reissuable(client, limit=3)] == [b2, b3, b4]
    assert len(reissuable(client, limit=50)) == 4


@pytest.mark.parametrize("limit", [0, 51, -1])
def test_reissuable_limit_out_of_range_rejected(client, limit):
    r = client.get("/batches", params={"reissuable": "true", "limit": limit})
    assert r.status_code == 422


def test_pending_tag_blocks_its_piece_and_slot(client):
    body = make_independent_batch(client, 2)
    bid = body["batch"]["id"]
    detail = client.get(f"/batches/{bid}").json()
    p0 = detail["pieces"][0]
    # Break the batch so both tags become pending, then restore the sizes.
    client.patch(f"/batches/{bid}/pieces/{p0['id']}", json={"length_a": 9999})
    client.patch(f"/batches/{bid}/pieces/{p0['id']}", json={"length_a": p0["length_a"]})
    tags = client.get(f"/batches/{bid}").json()["tags"]
    assert {t["status"] for t in tags} == {"pending"}

    # A pending tag still reserves its piece and slot: nothing is re-issuable.
    assert reissuable(client) == []

    # Revealing one pending tag frees exactly one forced pair.
    t0 = next(t for t in tags if t["temp_no"] == "T0")
    assert client.post(
        f"/tags/{t0['id']}/reveal", json={"confirm": True}
    ).status_code == 200
    assert reissuable(client) == [{"batch_id": bid, "reissuable_count": 1}]


def test_revealed_history_is_ignored_and_not_double_counted(client):
    bid = make_independent_batch(client, 1)["batch"]["id"]
    for _ in range(6):
        detail = client.get(f"/batches/{bid}").json()
        p = detail["pieces"][0]
        client.patch(f"/batches/{bid}/pieces/{p['id']}", json={"length_a": 9999})
        for tag in client.get(f"/batches/{bid}").json()["tags"]:
            if tag["status"] == "pending":
                client.post(f"/tags/{tag['id']}/reveal", json={"confirm": True})
        client.patch(
            f"/batches/{bid}/pieces/{p['id']}", json={"length_a": p["length_a"]}
        )
        issue = client.post(f"/batches/{bid}/issue").json()
        assert len(issue["newly_issued"]) == 1

    tags = client.get(f"/batches/{bid}").json()["tags"]
    assert len(tags) == 7  # 6 revealed audit rows + 1 live issued tag
    assert sum(t["status"] == "revealed" for t in tags) == 6

    # 6 revealed tags must not inflate the count; only the live reservation
    # keeps the single forced pair out of the queue.
    assert reissuable(client) == []
    demote_and_reveal_all(client, bid)
    assert reissuable(client) == [{"batch_id": bid, "reissuable_count": 1}]


def test_fully_reserved_batches_skip_matching(client, monkeypatch):
    make_independent_batch(client, 3)  # every piece and slot is occupied
    calls = []
    real_analyze = pytest.importorskip("app.services").analyze

    def spy(*args, **kwargs):
        calls.append(args)
        return real_analyze(*args, **kwargs)

    monkeypatch.setattr("app.services.analyze", spy)
    assert reissuable(client) == []
    assert calls == []


def test_reissuable_list_is_read_only(client):
    bid = make_independent_batch(client, 2)["batch"]["id"]
    demote_and_reveal_all(client, bid)
    before = client.get(f"/batches/{bid}").json()
    reissuable(client)
    reissuable(client, limit=1)
    after = client.get(f"/batches/{bid}").json()
    assert before == after
    assert reissuable(client) == [{"batch_id": bid, "reissuable_count": 2}]


def test_reissuable_list_uses_one_snapshot(client, monkeypatch):
    """A write committed mid-computation must not alter this queue response."""
    bid = make_independent_batch(client, 1)["batch"]["id"]
    demote_and_reveal_all(client, bid)

    from app.models import Piece as PieceModel
    from app.models import Slot as SlotModel
    from app.models import Tag as TagModel

    injected = {"done": False}
    real_analyze = pytest.importorskip("app.services").analyze

    def analyze_then_concurrent_issue(*args, **kwargs):
        if not injected["done"]:
            injected["done"] = True
            # Another workstation grabs the free pair while this queue is
            # still being computed.  The service already released its read
            # transaction, so this write must not block.
            with app.state.SessionLocal() as other:
                piece_row = other.query(PieceModel).filter_by(batch_id=bid).one()
                slot_row = other.query(SlotModel).filter_by(batch_id=bid).one()
                other.add(
                    TagModel(
                        batch_id=bid,
                        piece_id=piece_row.id,
                        slot_id=slot_row.id,
                        status="issued",
                    )
                )
                other.commit()
        return real_analyze(*args, **kwargs)

    monkeypatch.setattr("app.services.analyze", analyze_then_concurrent_issue)
    assert reissuable(client) == [{"batch_id": bid, "reissuable_count": 1}]
    monkeypatch.undo()

    # A fresh queue sees the new live tag: the pair is no longer re-issuable.
    assert reissuable(client) == []
    tags = client.get(f"/batches/{bid}").json()["tags"]
    assert len(tags) == 2 and tags[-1]["status"] == "issued"


def test_reissuable_openapi_documents_filter(client):
    schema = client.get("/openapi.json").json()
    params = {
        p["name"]: p
        for p in schema["paths"]["/batches"]["get"]["parameters"]
    }
    assert params["reissuable"]["schema"]["type"] == "boolean"
    limit_schema = params["limit"]["schema"]
    assert limit_schema["minimum"] == 1
    assert limit_schema["maximum"] == 50


def test_reissuable_counts_match_issue_endpoint(client):
    """The queue count is exactly what POST /issue would newly issue."""
    import random

    rng = random.Random(20261203)
    batch_ids = []
    for _ in range(12):
        n = rng.randint(1, 4)
        tol = rng.randint(0, 3)
        base = [rng.randint(90, 110) for _ in range(n)]
        body = make_batch(
            client,
            tol,
            [piece(f"T{i}", s, s + tol) for i, s in enumerate(base)],
            [slot(f"S{i}", s, s + tol) for i, s in enumerate(base)],
        )
        bid = body["batch"]["id"]
        batch_ids.append(bid)
        # Randomly break and partly reveal to build mixed history.
        if rng.random() < 0.7:
            detail = client.get(f"/batches/{bid}").json()
            target = detail["pieces"][rng.randrange(n)]
            orig = (target["length_a"], target["length_b"])
            client.patch(
                f"/batches/{bid}/pieces/{target['id']}", json={"length_a": 9999}
            )
            for tag in client.get(f"/batches/{bid}").json()["tags"]:
                if tag["status"] == "pending" and rng.random() < 0.6:
                    client.post(f"/tags/{tag['id']}/reveal", json={"confirm": True})
            client.patch(
                f"/batches/{bid}/pieces/{target['id']}",
                json={"length_a": orig[0], "length_b": orig[1]},
            )

    queue = {row["batch_id"]: row["reissuable_count"] for row in reissuable(client)}
    for bid in batch_ids:
        issued = client.post(f"/batches/{bid}/issue").json()
        assert len(issued["newly_issued"]) == queue.get(bid, 0), bid
