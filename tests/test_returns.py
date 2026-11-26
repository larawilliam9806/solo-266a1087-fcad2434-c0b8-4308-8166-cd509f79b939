"""End-to-end tests for the sub-prefix return API and its interactions."""
from __future__ import annotations

import ipaddress
import os
import threading

POOL_A = ["2001:db8:1::/48"]
POOL_B = ["2001:db8:2::/48"]


def _swap(client, blocks, note=None):
    resp = client.post("/admin/pools", json={"blocks": blocks, "note": note})
    assert resp.status_code == 201, resp.text
    return resp.json()


def _acquire(client, site_id, prefix_len):
    return client.post(
        "/leases/acquire", json={"site_id": site_id, "prefix_len": prefix_len}
    )


def _renew(client, site_id):
    return client.post("/leases/renew", json={"site_id": site_id})


def _return(client, site_id, lease_id, cidr):
    return client.post(
        "/leases/return",
        json={"site_id": site_id, "lease_id": lease_id, "cidr": cidr},
    )


def _restart(db_path):
    """Reload the app against the same DB file, simulating a container restart."""
    import importlib

    import app.config as config_module
    import app.db as db_module
    import app.main as main_module

    os.environ["DB_PATH"] = str(db_path)
    importlib.reload(config_module)
    importlib.reload(db_module)
    importlib.reload(main_module)
    db_module.init_db()
    from fastapi.testclient import TestClient

    return TestClient(main_module.app), main_module


def _nets(cidrs):
    return [ipaddress.ip_network(c) for c in cidrs]


# --------------------------------------------------------------------------- #
def test_lease_views_list_lease_id_and_held_cidrs(client):
    c, _, _ = client
    _swap(c, POOL_A)
    body = _acquire(c, "s1", 64).json()
    view = body["allocated"]
    assert view["lease_id"] >= 1
    assert view["cidrs"] == ["2001:db8:1::/64"]
    # The original segment stays available for reference.
    assert view["cidr"] == "2001:db8:1::/64"

    listed = c.get("/sites/s1/leases").json()
    assert listed["allocated"]["lease_id"] == view["lease_id"]
    assert listed["allocated"]["cidrs"] == ["2001:db8:1::/64"]


def test_return_keeps_lease_id_and_expiry_but_shrinks_held_cidrs(client):
    c, _, _ = client
    _swap(c, POOL_A)
    first = _acquire(c, "s1", 64).json()["allocated"]
    lease_id = first["lease_id"]
    original_expiry = first["expires_at"]

    resp = _return(c, "s1", lease_id, "2001:db8:1::/66")
    assert resp.status_code == 200, resp.text
    view = resp.json()["allocated"]
    assert view["lease_id"] == lease_id
    assert view["expires_at"] == original_expiry
    assert view["cidr"] == "2001:db8:1::/64"  # original segment retained
    assert view["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]


def test_returned_prefix_is_reallocatable_immediately(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    assert _return(c, "s1", lease_id, "2001:db8:1::/66").status_code == 200

    # Another station acquires exactly the returned half.
    second = _acquire(c, "s2", 66).json()["allocated"]
    assert second["cidr"] == "2001:db8:1::/66"

    # The other half is still held by s1: a /65 request must not collide.
    third = _acquire(c, "s3", 65).json()["allocated"]
    held = _nets(c.get("/sites/s1/leases").json()["allocated"]["cidrs"])
    assert not any(
        ipaddress.ip_network(third["cidr"]).overlaps(net) for net in held
    )


def test_same_lease_can_be_returned_repeatedly_and_fragments(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]

    # First return leaves a /67, a /66 and a /65 (three fragmented ranges).
    assert _return(c, "s1", lease_id, "2001:db8:1::/67").status_code == 200
    view = c.get("/sites/s1/leases").json()["allocated"]
    assert view["cidrs"] == [
        "2001:db8:1:0:2000::/67",
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]

    # Second return peels a /67 out of the held /66.
    assert _return(c, "s1", lease_id, "2001:db8:1:0:4000::/67").status_code == 200
    view = c.get("/sites/s1/leases").json()["allocated"]
    assert view["cidrs"] == [
        "2001:db8:1:0:2000::/67",
        "2001:db8:1:0:6000::/67",
        "2001:db8:1:0:8000::/65",
    ]

    # All held pieces still partition parts of the original /64 and the
    # returned pieces are gone.
    original = ipaddress.ip_network("2001:db8:1::/64")
    held = _nets(view["cidrs"])
    assert all(net.subnet_of(original) for net in held)
    returned = ipaddress.ip_network("2001:db8:1:0:4000::/67")
    assert not any(returned.overlaps(net) for net in held)


def test_return_from_legacy_lease_only_touches_that_lease(client):
    c, _, _ = client
    _swap(c, POOL_A, note="A")
    old = _acquire(c, "s1", 64).json()["allocated"]
    _swap(c, POOL_B, note="B")
    renewed = _renew(c, "s1").json()
    current_id = renewed["allocated"]["lease_id"]
    legacy = renewed["legacy"][0]
    assert legacy["lease_id"] == old["lease_id"]
    assert current_id != legacy["lease_id"]

    # Return from the still-valid legacy lease, using its own lease number.
    resp = _return(c, "s1", legacy["lease_id"], "2001:db8:1::/66")
    assert resp.status_code == 200
    body = resp.json()
    assert body["allocated"]["lease_id"] == current_id
    assert body["allocated"]["cidrs"] == ["2001:db8:2::/64"]
    updated_legacy = next(
        v for v in body["legacy"] if v["lease_id"] == legacy["lease_id"]
    )
    assert updated_legacy["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]
    assert updated_legacy["expires_at"] == old["expires_at"]


def test_reject_returning_whole_lease_must_keep_one_address(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    before = c.get("/sites/s1/leases").json()

    resp = _return(c, "s1", lease_id, "2001:db8:1::/64")
    assert resp.status_code == 409
    # A single-address return on a /128 would empty it as well.
    _swap(c, ["2001:db8:7::/128"])
    tiny = _acquire(c, "tiny", 128).json()["allocated"]["lease_id"]
    assert _return(c, "tiny", tiny, "2001:db8:7::/128").status_code == 409

    after = c.get("/sites/s1/leases").json()
    assert after["allocated"]["cidrs"] == before["allocated"]["cidrs"]
    assert after["allocated"]["expires_at"] == before["allocated"]["expires_at"]


def test_reject_prefix_not_held_by_lease(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    _return(c, "s1", lease_id, "2001:db8:1::/66")  # /66 + /65 remain

    # Already returned: no longer held.
    resp = _return(c, "s1", lease_id, "2001:db8:1::/67")
    assert resp.status_code == 409
    # Outside the original segment altogether.
    assert _return(c, "s1", lease_id, "2001:db8:1:ffff::/66").status_code == 409
    # Lease stays exactly as it was after the first successful return.
    view = c.get("/sites/s1/leases").json()["allocated"]
    assert view["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]


def test_reject_unknown_foreign_and_expired_lease(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    _acquire(c, "s2", 64)

    assert _return(c, "s1", 9999, "2001:db8:1::/66").status_code == 404
    # s2 may not touch s1's lease even with the correct lease number.
    assert _return(c, "s2", lease_id, "2001:db8:1::/66").status_code == 404

    frozen_clock.advance(4000)  # past the 3600s TTL
    assert _return(c, "s1", lease_id, "2001:db8:1::/66").status_code == 404
    assert c.get("/sites/s1/leases").status_code == 404


def test_reject_malformed_cidr(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    assert _return(c, "s1", lease_id, "not-a-cidr").status_code == 400
    assert _return(c, "s1", lease_id, "10.0.0.0/24").status_code == 400
    assert _return(c, "s1", lease_id, "2001:db8:1::1/64").status_code == 400


def test_returns_survive_restart_and_backfill_legacy_rows(client):
    c, _, config_module = client
    db_path = config_module.settings.db_path
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    assert _return(c, "s1", lease_id, "2001:db8:1::/66").status_code == 200

    # Restart the service against the same database file.
    c2, _ = _restart(db_path)
    view = c2.get("/sites/s1/leases").json()["allocated"]
    assert view["lease_id"] == lease_id
    assert view["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]
    reused = c2.post(
        "/leases/acquire", json={"site_id": "s2", "prefix_len": 66}
    ).json()
    assert reused["allocated"]["cidr"] == "2001:db8:1::/66"

    # Simulate a pre-feature database: drop all held-range rows, restart,
    # init_db must backfill the lease with its full original segment.
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute("DELETE FROM lease_ranges")
    conn.commit()
    conn.close()
    c3, _ = _restart(db_path)
    view = c3.get("/sites/s1/leases").json()["allocated"]
    assert view["cidrs"] == ["2001:db8:1::/64"]


def test_renew_in_place_extends_only_remaining_ranges(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    _return(c, "s1", lease_id, "2001:db8:1::/66")
    original_expiry = c.get("/sites/s1/leases").json()["allocated"]["expires_at"]

    frozen_clock.advance(120)
    renewed = _renew(c, "s1").json()
    assert renewed["renewed_in_place"] is True
    view = renewed["allocated"]
    assert view["lease_id"] == lease_id
    assert view["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]
    # Only the expiry moved forward; ranges and lease id did not.
    assert view["expires_at"] > original_expiry
    assert view["cidr"] == "2001:db8:1::/64"


def test_renew_migrates_when_only_some_remaining_ranges_stay_in_pool(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    _return(c, "s1", lease_id, "2001:db8:1::/66")  # holds /66 and /65
    before = c.get("/sites/s1/leases").json()["allocated"]
    held_before, expiry_before = before["cidrs"], before["expires_at"]

    # The new pool contains only the /65 remainder, not the held /66: the
    # in-place check uses *every* remaining range, so a migration is forced.
    _swap(c, ["2001:db8:1:0:8000::/65", "2001:db8:2::/48"])
    body = _renew(c, "s1").json()
    assert body["renewed_in_place"] is False
    assert body["allocated"]["cidr"] == "2001:db8:2::/64"
    legacy = next(v for v in body["legacy"] if v["lease_id"] == lease_id)
    assert legacy["cidrs"] == held_before
    assert legacy["expires_at"] == expiry_before


def test_renew_in_place_judgement_uses_only_remaining_addresses(client):
    c, _, _ = client
    _swap(c, POOL_A)
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    _return(c, "s1", lease_id, "2001:db8:1::/66")  # holds /66 and /65

    # A pool covering *both* remaining ranges (two blocks, one per fragment)
    # allows in-place renewal even though the returned half is absent.
    _swap(c, ["2001:db8:1:0:4000::/66", "2001:db8:1:0:8000::/65"])
    body = _renew(c, "s1").json()
    assert body["renewed_in_place"] is True
    assert body["allocated"]["lease_id"] == lease_id
    assert body["allocated"]["cidrs"] == [
        "2001:db8:1:0:4000::/66",
        "2001:db8:1:0:8000::/65",
    ]


def test_renew_migrates_with_original_prefix_len_keeps_remainder(client):
    c, _, _ = client
    _swap(c, POOL_A)
    old = _acquire(c, "s1", 72).json()["allocated"]
    lease_id = old["lease_id"]
    # Return a strict sub-prefix; the lease keeps a /73.
    returned = next(
        str(net)
        for net in ipaddress.ip_network(old["cidr"]).subnets(new_prefix=73)
    )
    assert _return(c, "s1", lease_id, returned).status_code == 200
    before = c.get("/sites/s1/leases").json()["allocated"]
    held_before = before["cidrs"]
    expiry_before = before["expires_at"]

    _swap(c, POOL_B)  # remainder is outside the new pool -> migration
    renewed = _renew(c, "s1").json()
    assert renewed["renewed_in_place"] is False
    current = renewed["allocated"]
    assert current["prefix_len"] == 72  # originally acquired length kept
    assert current["cidr"] == "2001:db8:2::/72"
    assert current["cidrs"] == ["2001:db8:2::/72"]

    legacy = next(v for v in renewed["legacy"] if v["lease_id"] == lease_id)
    assert legacy["cidrs"] == held_before
    assert legacy["expires_at"] == expiry_before  # old remainder runs to term


def test_returned_space_counts_as_free_but_remainder_still_blocks(client):
    c, _, _ = client
    # A /49 pool holds exactly eight /52 subnets.
    _swap(c, ["2001:db8:9::/49"])
    first = _acquire(c, "s1", 52).json()["allocated"]
    assert first["cidr"] == "2001:db8:9::/52"
    # Hand back one /53 half; the other half stays occupied.
    returned_half = str(
        next(ipaddress.ip_network(first["cidr"]).subnets(new_prefix=53))
    )
    assert _return(c, "s1", first["lease_id"], returned_half).status_code == 200

    # The returned /53 is immediately allocatable.
    half = _acquire(c, "s2", 53).json()["allocated"]
    assert half["cidr"] == returned_half

    # Fill the seven untouched /52 slots.
    for i in range(7):
        assert _acquire(c, f"fill-{i}", 52).status_code == 200
    # No full /52 is free: s1's remaining /53 still blocks its parent /52.
    assert _acquire(c, "s9", 52).status_code == 507
    # s1's lease is otherwise untouched by the failed allocation.
    view = c.get("/sites/s1/leases").json()["allocated"]
    assert len(view["cidrs"]) == 1
    assert view["cidrs"][0].endswith("/53")


def test_concurrent_returns_and_acquires_never_double_allocate(client):
    # Compact topology: a /62 pool holds four /64 subnets. s1 owns the first
    # /64 and races four /66 returns against /66 acquisitions from other
    # sites; the whole scenario stays tiny while exercising every rule.
    c, main_module, _ = client
    _swap(c, ["2001:db8:a::/62"])
    lease_id = _acquire(c, "s1", 64).json()["allocated"]["lease_id"]
    assert c.get("/sites/s1/leases").json()["allocated"]["cidr"] == "2001:db8:a::/64"

    # A /64 contains exactly four /66 sub-prefixes.
    return_targets = [
        str(net)
        for net in ipaddress.ip_network("2001:db8:a::/64").subnets(new_prefix=66)
    ]
    assert len(return_targets) == 4
    lock = threading.Lock()

    # Phase 1: four returns racing for the same lease. Every accepted return
    # is durable, every rejection rolls back; one whole /66 must remain.
    outcomes: list[int] = []

    def returner(cidr):
        from fastapi.testclient import TestClient

        local = TestClient(main_module.app)
        resp = local.post(
            "/leases/return",
            json={"site_id": "s1", "lease_id": lease_id, "cidr": cidr},
        )
        with lock:
            outcomes.append(resp.status_code)

    threads = [threading.Thread(target=returner, args=(cidr,))
               for cidr in return_targets]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    held = _nets(c.get("/sites/s1/leases").json()["allocated"]["cidrs"])
    accepted = outcomes.count(200)
    assert outcomes.count(200) + outcomes.count(409) == 4
    assert 1 <= accepted <= 3 and outcomes.count(409) >= 1
    # Each accepted return frees one /66 (2^62 addresses) of the original four.
    assert sum(net.num_addresses for net in held) == (4 - accepted) * 2 ** (128 - 66)
    returned_nets = [
        net for net in map(ipaddress.ip_network, return_targets)
        if not any(net.overlaps(h) for h in held)
    ]
    assert len(returned_nets) == accepted
    assert c.get("/sites/s1/leases").json()["allocated"]["lease_id"] == lease_id

    # Phase 2: acquisitions race concurrently. Sixteen /66 subnets exist in
    # the /62 pool; s1 still occupies (4 - accepted) of them, so exactly
    # (12 + accepted) /66 requests can be served before the pool is full.
    n_requests = 16
    results: list[int] = []
    handed: list[str] = []

    def acquirer(idx):
        from fastapi.testclient import TestClient

        local = TestClient(main_module.app)
        resp = local.post(
            "/leases/acquire",
            json={"site_id": f"site-{idx}", "prefix_len": 66},
        )
        with lock:
            results.append(resp.status_code)
            if resp.status_code == 200:
                handed.append(resp.json()["allocated"]["cidr"])

    threads = [threading.Thread(target=acquirer, args=(i,))
               for i in range(n_requests)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    expected_served = 12 + accepted
    assert results.count(200) == expected_served
    assert results.count(507) == n_requests - expected_served
    # No duplicate handouts and nothing overlaps s1's remaining holdings.
    assert len(handed) == len(set(handed)) == expected_served
    for cidr in handed:
        net = ipaddress.ip_network(cidr)
        assert not any(net.overlaps(held_net) for held_net in held), cidr
    # Every prefix returned in phase 1 was reclaimed and handed out once.
    handed_nets = _nets(handed)
    for net in returned_nets:
        assert handed_nets.count(net) == 1

    # Ranges held by all the other sites are pairwise disjoint.
    all_views = []
    for idx in range(n_requests):
        resp = c.get(f"/sites/site-{idx}/leases")
        if resp.status_code == 200:
            all_views.extend(_nets(resp.json()["allocated"]["cidrs"]))
    for i, net in enumerate(all_views):
        for other in all_views[i + 1:]:
            assert not net.overlaps(other)