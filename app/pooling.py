"""IPv6 pool and subnet allocation logic (pure functions over ipaddress)."""
from __future__ import annotations

import ipaddress

IPv6Network = ipaddress.IPv6Network


def parse_blocks(cidrs: list[str]) -> list[IPv6Network]:
    """Validate pool input: must be IPv6, well-formed, non-overlapping."""
    networks: list[IPv6Network] = []
    for raw in cidrs:
        if not isinstance(raw, str):
            raise ValueError(f"invalid CIDR: {raw!r}")
        net = ipaddress.ip_network(raw.strip(), strict=True)
        if net.version != 6:
            raise ValueError(f"only IPv6 pools are supported: {raw}")
        networks.append(net)
    networks.sort(key=lambda n: int(n.network_address))
    for earlier, later in zip(networks, networks[1:]):
        if earlier.overlaps(later):
            raise ValueError(f"pool blocks overlap: {earlier} and {later}")
    return networks


def find_free_subnet(
    pool_blocks: list[IPv6Network],
    prefix_len: int,
    occupied: list[IPv6Network],
) -> IPv6Network | None:
    """Return the first free subnet of ``prefix_len`` inside the pool.

    Pool blocks are scanned in address order; candidate subnets inside each
    block are also enumerated in address order.  A candidate is skipped when
    it overlaps *any* occupied network -- the caller passes every unexpired
    lease (old and new pools may overlap), which also covers occupied ranges
    larger than the requested prefix because ``overlaps`` compares the full
    range rather than exact-prefix equality.
    """
    if not (0 <= prefix_len <= 128):
        raise ValueError(f"prefix_len out of range: {prefix_len}")
    for block in pool_blocks:
        if block.prefixlen > prefix_len:
            # Block is smaller than the requested subnet.
            continue
        for candidate in block.subnets(new_prefix=prefix_len):
            if not any(candidate.overlaps(used) for used in occupied):
                return candidate
    return None


def network_in_pool(network: IPv6Network, pool_blocks: list[IPv6Network]) -> bool:
    """True if ``network`` is fully contained in one of the pool blocks."""
    return any(network.subnet_of(block) for block in pool_blocks)


def subtract_subnet(
    holder: IPv6Network, returned: IPv6Network
) -> list[IPv6Network]:
    """Return the parts of ``holder`` left after removing ``returned``.

    ``returned`` must be a strict subnet of ``holder`` (a proper sub-prefix,
    never the holder itself).  The remainder is the chain of sibling
    sub-prefixes at each prefix step between the two prefix lengths; it is
    returned in address order and never empty, because a strict subnet always
    leaves at least one address behind.
    """
    if not returned.subnet_of(holder) or returned.prefixlen == holder.prefixlen:
        raise ValueError(
            f"{returned} is not a strict subnet of {holder}; nothing would remain"
        )
    remainder: list[IPv6Network] = []
    current = returned
    while current.prefixlen > holder.prefixlen:
        supernet = current.supernet()
        for sibling in supernet.subnets():
            if sibling != current:
                remainder.append(sibling)
        current = supernet
    remainder.sort(key=lambda n: int(n.network_address))
    return remainder
