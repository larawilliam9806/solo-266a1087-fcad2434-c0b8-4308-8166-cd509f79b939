"""FastAPI application: IPv6 lease service.

Endpoints
---------
POST   /admin/pools            swap the active address pool (online)
GET    /admin/pools            list pool versions, newest first
GET    /admin/pools/current    active pool with its blocks
POST   /leases/acquire         station acquires a subnet (prefix_len given)
POST   /leases/renew           station renews; prefix length is kept
GET    /sites/{site_id}/leases current segment + still-valid legacy segments
GET    /health                 liveness probe
"""
from __future__ import annotations

import ipaddress
from datetime import datetime, timedelta, timezone
from typing import Any

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlite3 import Connection

from .config import settings
from .db import connect, init_db, write_transaction
from .models import (
    LeaseRequest,
    LeaseResponse,
    LeaseView,
    PoolSwapRequest,
    PoolView,
)
from .pooling import find_free_subnet, network_in_pool, parse_blocks


# Indirection makes the clock patchable from tests.
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="IPv6 Lease API", version="1.0.0", lifespan=lifespan)


def get_conn() -> Connection:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _active_pool(conn: Connection) -> tuple[int | None, list[ipaddress.IPv6Network]]:
    row = conn.execute("SELECT id FROM pools ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None, []
    pool_id = row["id"]
    block_rows = conn.execute(
        "SELECT cidr FROM pool_blocks WHERE pool_id=? ORDER BY id", (pool_id,)
    ).fetchall()
    return pool_id, [ipaddress.ip_network(r["cidr"]) for r in block_rows]


def _unexpired_leases(conn: Connection, now: str) -> list[Any]:
    return conn.execute(
        "SELECT * FROM leases WHERE expires_at > ? ORDER BY id", (now,)
    ).fetchall()


def _site_leases(conn: Connection, site_id: str) -> list[Any]:
    return conn.execute(
        "SELECT * FROM leases WHERE site_id=? ORDER BY id", (site_id,)
    ).fetchall()


def _view(row: Any, *, current: bool) -> LeaseView:
    return LeaseView(
        cidr=row["cidr"],
        prefix_len=row["prefix_len"],
        pool_id=row["pool_id"],
        expires_at=row["expires_at"],
        current=current,
    )


def _build_response(
    site_id: str,
    current_row: Any | None,
    unexpired_rows: list[Any],
    *,
    renewed_in_place: bool,
    note: str | None = None,
) -> LeaseResponse:
    legacy = [
        _view(r, current=False)
        for r in unexpired_rows
        if current_row is None or r["id"] != current_row["id"]
    ]
    return LeaseResponse(
        site_id=site_id,
        allocated=_view(current_row, current=True) if current_row else None,
        legacy=legacy,
        renewed_in_place=renewed_in_place,
        note=note,
    )


def _allocate(
    conn: Connection,
    site_id: str,
    requested_prefix_len: int | None,
    *,
    renewal: bool,
) -> LeaseResponse:
    """Core allocation / renewal routine. Must run inside a site write txn."""
    now_dt = _now()
    now = _iso(now_dt)
    new_expiry = _iso(now_dt + timedelta(seconds=settings.lease_ttl_seconds))

    active_pool_id, pool_blocks = _active_pool(conn)
    if active_pool_id is None:
        raise HTTPException(status_code=409, detail="no active address pool configured")

    site_rows = _site_leases(conn, site_id)
    valid_rows = [r for r in site_rows if r["expires_at"] > now]
    current_row = max(valid_rows, key=lambda r: r["id"]) if valid_rows else None
    latest_ever = max(site_rows, key=lambda r: r["id"]) if site_rows else None

    # Prefix length: an existing live lease always wins (renewals keep the
    # length); otherwise take the request, then the site's historical length.
    if current_row is not None:
        prefix_len = current_row["prefix_len"]
    elif requested_prefix_len is not None:
        prefix_len = requested_prefix_len
    elif latest_ever is not None:
        prefix_len = latest_ever["prefix_len"]
    else:
        verb = "renewal" if renewal else "allocation"
        raise HTTPException(
            status_code=400,
            detail=f"prefix_len is required for initial {verb} of site {site_id!r}",
        )

    # 1) In-place renewal: lease still valid AND its subnet is in the active
    #    pool. Only the expiry is touched; the row keeps its original pool.
    if current_row is not None:
        current_net = ipaddress.ip_network(current_row["cidr"])
        if network_in_pool(current_net, pool_blocks):
            conn.execute(
                "UPDATE leases SET expires_at=? WHERE id=?",
                (new_expiry, current_row["id"]),
            )
            refreshed = conn.execute(
                "SELECT * FROM leases WHERE id=?", (current_row["id"],)
            ).fetchone()
            return _build_response(
                site_id, refreshed, valid_rows, renewed_in_place=True
            )

    # 2) Need a new segment. Occupied space = every unexpired lease of every
    #    site, so overlapping old/new pools are handled correctly.
    occupied = [
        ipaddress.ip_network(r["cidr"]) for r in _unexpired_leases(conn, now)
    ]
    free_net = find_free_subnet(pool_blocks, prefix_len, occupied)

    if free_net is None:
        # No room: keep the original lease and its expiry untouched.
        if current_row is None:
            raise HTTPException(
                status_code=507,
                detail=(
                    f"no free /{prefix_len} subnet left in the active pool; "
                    "site has no live lease to fall back on"
                ),
            )
        note = (
            f"no free /{prefix_len} subnet available; existing lease "
            f"{current_row['cidr']} retained with its original expiry"
        )
        payload = _build_response(
            site_id, current_row, valid_rows, renewed_in_place=False, note=note
        )
        raise _PayloadHTTPException(status_code=507, payload=payload)

    # 3) Persist the new segment; it becomes the current lease, the previous
    #    one (if any) automatically turns into a still-valid legacy segment.
    cur = conn.execute(
        "INSERT INTO leases(site_id, cidr, prefix_len, pool_id, created_at, expires_at)"
        " VALUES(?,?,?,?,?,?)",
        (
            site_id,
            str(free_net),
            prefix_len,
            active_pool_id,
            now,
            new_expiry,
        ),
    )
    new_row = conn.execute("SELECT * FROM leases WHERE id=?", (cur.lastrowid,)).fetchone()
    all_valid = valid_rows + [new_row]
    return _build_response(
        site_id, new_row, all_valid, renewed_in_place=False
    )


class _PayloadHTTPException(HTTPException):
    """HTTP error carrying a full lease payload (used on the no-space path)."""

    def __init__(self, status_code: int, payload: LeaseResponse) -> None:
        super().__init__(status_code=status_code, detail=payload.model_dump())
        self.payload = payload


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #
@app.post("/admin/pools", status_code=201, response_model=PoolView)
def swap_pool(req: PoolSwapRequest, conn: Connection = Depends(get_conn)) -> PoolView:
    """Install a new pool version. Old versions and leases are retained."""
    try:
        networks = parse_blocks(req.blocks)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    now = _iso(_now())
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO pools(created_at, note) VALUES(?,?)", (now, req.note)
        )
        pool_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO pool_blocks(pool_id, cidr) VALUES(?,?)",
            [(pool_id, str(net)) for net in networks],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return PoolView(
        pool_id=pool_id, created_at=now, note=req.note,
        blocks=[str(net) for net in networks], active=True,
    )


@app.get("/admin/pools", response_model=list[PoolView])
def list_pools(conn: Connection = Depends(get_conn)) -> list[PoolView]:
    pools = conn.execute("SELECT * FROM pools ORDER BY id DESC").fetchall()
    active_id = pools[0]["id"] if pools else None
    result: list[PoolView] = []
    for pool in pools:
        blocks = [
            r["cidr"]
            for r in conn.execute(
                "SELECT cidr FROM pool_blocks WHERE pool_id=? ORDER BY id",
                (pool["id"],),
            )
        ]
        result.append(
            PoolView(
                pool_id=pool["id"],
                created_at=pool["created_at"],
                note=pool["note"],
                blocks=blocks,
                active=pool["id"] == active_id,
            )
        )
    return result


@app.get("/admin/pools/current", response_model=PoolView)
def current_pool(conn: Connection = Depends(get_conn)) -> PoolView:
    pool_id, networks = _active_pool(conn)
    if pool_id is None:
        raise HTTPException(status_code=404, detail="no active address pool configured")
    row = conn.execute("SELECT * FROM pools WHERE id=?", (pool_id,)).fetchone()
    return PoolView(
        pool_id=pool_id,
        created_at=row["created_at"],
        note=row["note"],
        blocks=[str(net) for net in networks],
        active=True,
    )


@app.post("/leases/acquire", response_model=LeaseResponse)
def acquire(
    req: LeaseRequest, conn: Connection = Depends(get_conn)
) -> LeaseResponse:
    """Acquire a subnet. ``prefix_len`` is required for a brand-new site."""
    with write_transaction(conn, req.site_id):
        return _allocate(conn, req.site_id, req.prefix_len, renewal=False)


@app.post("/leases/renew", response_model=LeaseResponse)
def renew(
    req: LeaseRequest, conn: Connection = Depends(get_conn)
) -> LeaseResponse:
    """Renew. The recorded prefix length is always kept; ``prefix_len`` in the
    body, if present, is ignored."""
    with write_transaction(conn, req.site_id):
        return _allocate(conn, req.site_id, None, renewal=True)


@app.get("/sites/{site_id}/leases", response_model=LeaseResponse)
def site_leases(site_id: str, conn: Connection = Depends(get_conn)) -> LeaseResponse:
    now = _iso(_now())
    rows = [r for r in _site_leases(conn, site_id) if r["expires_at"] > now]
    if not rows:
        raise HTTPException(
            status_code=404, detail=f"no active lease for site {site_id!r}"
        )
    current = max(rows, key=lambda r: r["id"])
    return _build_response(site_id, current, rows, renewed_in_place=False)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.exception_handler(_PayloadHTTPException)
def _payload_handler(_request: Request, exc: _PayloadHTTPException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.payload.model_dump())
