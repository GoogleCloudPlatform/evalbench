"""Network address checks and server-mode restrictions for MCP tool sources."""

import ipaddress

# True after restrict_mcp_tools().
_mcp_tools_restricted = False


def restrict_mcp_tools() -> None:
    """Enables server-mode restrictions for McpToolsGenerator in this process.

    The eval server and containerized case runner call this because their
    configs come from remote clients.
    """
    global _mcp_tools_restricted
    _mcp_tools_restricted = True


def is_mcp_tools_restricted() -> bool:
    """Returns True when McpToolsGenerator must enforce server restrictions."""
    return _mcp_tools_restricted


def is_blocked_ip(ip_str: str) -> bool:
    """Returns True if ip_str is a blocked address or not a valid IP string.

    Blocked: every non-global address, plus multicast, scoped IPv6, and
    deprecated IPv6 site-local addresses. This covers private, loopback,
    link-local, reserved, and unspecified addresses, and the RFC 6598 shared
    address space (100.64.0.0/10).
    """
    if not isinstance(ip_str, str):
        return True
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if ip.version == 6 and ip.scope_id is not None:
        return True
    # "::ffff:a.b.c.d" connects to the IPv4 address a.b.c.d. Check that one.
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or (ip.version == 6 and ip.is_site_local)
    )
