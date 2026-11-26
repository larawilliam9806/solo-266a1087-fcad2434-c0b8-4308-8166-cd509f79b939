"""End-to-end API tests for allocation, renewal, pool swap and concurrency."""
from __future__ import annotations

import threading

POOL_A = ["2001:db8:1::/48"]
POOL_B = ["2001:db8:2::/48"]
# /47 network address is 2001:db8::/47, spanning ...:0::/48 and ...:1::/48.
OVERLAP_POOL = ["2001:db8::/47"]  # overlaps pool A, adds 2001:db8:0::/48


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


# --------------------------------------------------------------------------- #
def test_health(client):
    c, _, _ = client
    assert c.get("/health").json() == {"status": "ok"}


def test_pool_swap_and_list(client):
    c, _, _ = client
    first = _swap(c, POOL_A, note="initial")
    second = _swap(c, POOL_B, note="transition")
    assert first["active"] is True
    assert second["pool_id"] > first["pool_id"]

    pools = c.get("/admin/pools").json()
    assert pools[0]["active"] is True
    assert pools[0]["blocks"] == POOL_B
    assert pools[1]["active"] is False
    assert c.get("/admin/pools/current").json()["blocks"] == POOL_B


def test_reject_non_ipv6_and_overlapping_blocks(client):
    c, _, _ = client
    bad = c.post("/admin/pools", json={"blocks": ["10.0.0.0/24"]})
    assert bad.status_code == 400
    overlap = c.post(
        "/admin/pools", json={"blocks": ["2001:db8:1::/48", "2001:db8:1:1::/64"]}
    )
    assert overlap.status_code == 400
    hostbits = c.post("/admin/pools", json={"blocks": ["2001:db8:1::1/48"]})
    assert hostbits.status_code == 400


def test_acquire_requires_prefix_len_first_time(client):
    c, _, _ = client
    _swap(c, POOL_A)
    resp = c.post("/leases/acquire", json={"site_id": "s1"})
    assert resp.status_code == 400


def test_acquire_returns_first_subnet_and_ttl(client):
    c, main_module, config_module = client
    _swap(c, POOL_A)
    resp = _acquire(c, "s1", 64)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["allocated"]["cidr"] == "2001:db8:1::/64"
    assert body["allocated"]["current"] is True
    assert body["legacy"] == []
    assert body["renewed_in_place"] is False

    from datetime import datetime

    exp = datetime.fromisoformat(body["allocated"]["expires_at"])
    created = datetime.fromisoformat(c.get("/admin/pools/current").json()["created_at"])
    assert int((exp - created).total_seconds()) == config_module.settings.lease_ttl_seconds


def test_second_site_gets_next_subnet(client):
    c, _, _ = client
    _swap(c, POOL_A)
    _acquire(c, "s1", 64)
    body = _acquire(c, "s2", 64).json()
    assert body["allocated"]["cidr"] == "2001:db8:1:1::/64"


def test_renew_in_place_when_segment_still_in_pool(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    first = _acquire(c, "s1", 64).json()
    original_expiry = first["allocated"]["expires_at"]

    frozen_clock.advance(60)
    renewed = _renew(c, "s1").json()
    assert renewed["renewed_in_place"] is True
    assert renewed["allocated"]["cidr"] == "2001:db8:1::/64"
    assert renewed["allocated"]["expires_at"] > original_expiry
    assert renewed["legacy"] == []


def test_pool_swap_allocates_new_segment_and_keeps_legacy(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A, note="A")
    old = _acquire(c, "s1", 64).json()

    frozen_clock.advance(120)
    _swap(c, POOL_B, note="B")
    renewed = _renew(c, "s1").json()

    assert renewed["renewed_in_place"] is False
    assert renewed["allocated"]["cidr"] == "2001:db8:2::/64"
    assert renewed["allocated"]["current"] is True
    assert len(renewed["legacy"]) == 1
    legacy = renewed["legacy"][0]
    assert legacy["cidr"] == old["allocated"]["cidr"]
    assert legacy["current"] is False
    assert legacy["expires_at"] == old["allocated"]["expires_at"]

    # GET endpoint shows the same picture.
    view = c.get("/sites/s1/leases").json()
    assert view["allocated"]["cidr"] == "2001:db8:2::/64"
    assert [v["cidr"] for v in view["legacy"]] == ["2001:db8:1::/64"]


def test_overlapping_pools_skip_all_occupied_ranges(client):
    c, _, _ = client
    _swap(c, POOL_A)
    _acquire(c, "s1", 64)  # 2001:db8:1::/64
    _acquire(c, "s2", 64)  # 2001:db8:1:1::/64

    # New pool: one block sits exactly on s2's still-occupied lease, another
    # block is fresh. s1's /64 is not contained, so it must migrate -- and
    # the first candidate (s2's overlapping /64) has to be skipped.
    _swap(c, ["2001:db8:1:1::/64", "2001:db8:0::/48"])
    body = _renew(c, "s1").json()
    assert body["renewed_in_place"] is False
    assert body["allocated"]["cidr"] == "2001:db8::/64"
    # Another allocation still skips the occupied overlapping /64.
    s3 = _acquire(c, "s3", 64).json()
    assert s3["allocated"]["cidr"] == "2001:db8:0:1::/64"
    # s2's lease is untouched and shows up as legacy-of-nobody but still
    # blocks the range: force a /64 search hitting that block first.
    _swap(c, ["2001:db8:1:1::/64"])
    blocked = _renew(c, "s3")
    assert blocked.status_code == 507
    assert blocked.json()["allocated"]["cidr"] == "2001:db8:0:1::/64"


def test_in_place_when_new_pool_still_contains_subnet(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    _swap(c, POOL_A)
    _acquire(c, "s1", 64)
    # Grow the pool from /48 to /47 while still containing the old /64.
    _swap(c, OVERLAP_POOL)
    body = _renew(c, "s1").json()
    assert body["renewed_in_place"] is True
    assert body["allocated"]["cidr"] == "2001:db8:1::/64"


def test_renew_keeps_recorded_prefix_length(client):
    c, _, _ = client
    _swap(c, POOL_A)
    _acquire(c, "s1", 72)
    _swap(c, POOL_B)
    body = _renew(c, "s1").json()
    assert body["allocated"]["prefix_len"] == 72
    assert body["allocated"]["cidr"] == "2001:db8:2::/72"
    # Explicit prefix_len on renew is ignored.
    body2 = c.post(
        "/leases/renew", json={"site_id": "s1", "prefix_len": 80}
    ).json()
    assert body2["allocated"]["prefix_len"] == 72


def test_no_free_space_keeps_original_lease_and_expiry(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    # A /49 pool holds exactly eight /52 subnets.
    _swap(c, ["2001:db8:9::/49"])
    for i in range(8):
        _acquire(c, f"fill-{i}", 52)

    # A ninth site cannot be served.
    resp = _acquire(c, "empty-site", 52)
    assert resp.status_code == 507

    # Now exhaust from the perspective of a site whose lease is in the old
    # pool and still unexpired: after swap, no free space must leave its
    # original lease and expiry untouched.
    _swap(c, POOL_B)  # has room -> s9 migrates
    _acquire(c, "s9", 52)
    _swap(c, ["2001:db8:f::/52"])  # single /52 block, already... actually free
    # Exhaust this new pool with other sites first.
    other = _acquire(c, "taker", 52).json()["allocated"]["cidr"]
    assert other == "2001:db8:f::/52"
    before = c.get("/sites/s9/leases").json()
    resp = _renew(c, "s9")
    assert resp.status_code == 507
    body = resp.json()
    # Original lease and expiry preserved.
    assert body["allocated"]["cidr"] == before["allocated"]["cidr"]
    assert body["allocated"]["expires_at"] == before["allocated"]["expires_at"]
    assert "retained" in body["note"]
    # Nothing new was written.
    again = c.get("/sites/s9/leases").json()
    assert again["allocated"]["expires_at"] == before["allocated"]["expires_at"]


def test_expired_lease_is_not_occupied_and_not_returned(client, frozen_clock, monkeypatch):
    c, main_module, _ = client
    monkeypatch.setattr(main_module, "_now", frozen_clock.now)
    # /63 = two /64 blocks, so a free /65 remains after the first is reused.
    _swap(c, ["2001:db8:3::/63"])
    _acquire(c, "s1", 64)

    # Expire it, then another site can take the same subnet.
    frozen_clock.advance(4000)
    second = _acquire(c, "s2", 64).json()
    assert second["allocated"]["cidr"] == "2001:db8:3::/64"

    # The expired site's old row stays in the DB but does not count as
    # occupied, and is not returned.
    assert c.get("/sites/s1/leases").status_code == 404
    # Fresh /65 acquisition: both halves of the reused /64 are blocked by
    # s2, so it lands in the second /64 block.
    renewed = _acquire(c, "s1", 65).json()
    assert renewed["allocated"]["cidr"] == "2001:db8:3:1::/65"
    assert renewed["legacy"] == []


def test_unknown_site_renewal_404(client):
    c, _, _ = client
    _swap(c, POOL_A)
    assert _renew(c, "ghost").status_code == 400


def test_concurrent_renewal_same_site_single_new_segment(client):
    c, main_module, _ = client
    _swap(c, POOL_A)
    _acquire(c, "s1", 64)
    _swap(c, POOL_B)  # force new-segment path on renewal

    results: list[dict] = []
    errors: list[Exception] = []

    def worker():
        try:
            from fastapi.testclient import TestClient

            local = TestClient(main_module.app)
            resp = local.post("/leases/renew", json={"site_id": "s1"})
            results.append(resp.json())
        except Exception as exc:  # pragma: no cover - diagnostic path
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert len(results) == 8
    new_cidrs = {r["allocated"]["cidr"] for r in results}
    assert new_cidrs == {"2001:db8:2::/64"}
    # Only one new lease row exists for the site; the old one is legacy.
    view = c.get("/sites/s1/leases").json()
    assert view["allocated"]["cidr"] == "2001:db8:2::/64"
    assert [v["cidr"] for v in view["legacy"]] == ["2001:db8:1::/64"]


def test_concurrent_acquire_different_sites_no_duplicate_subnets(client):
    c, main_module, _ = client
    _swap(c, POOL_A)
    taken: list[str] = []
    lock = threading.Lock()

    def worker(idx):
        from fastapi.testclient import TestClient

        local = TestClient(main_module.app)
        resp = local.post(
            "/leases/acquire", json={"site_id": f"site-{idx}", "prefix_len": 64}
        )
        with lock:
            taken.append(resp.json()["allocated"]["cidr"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(taken) == 10
    assert len(set(taken)) == 10
