"""Network helpers: prefer IPv4 over broken/blackholed IPv6 routes."""

from __future__ import annotations

import os
import socket
from typing import Any

_INSTALLED = False


def install_ipv4_preference() -> None:
    """Sort AF_INET results ahead of AF_INET6 in socket.getaddrinfo.

    Avoids multi-minute stalls on macOS networks where IPv6 routes to
    Bilibili or HuggingFace blackhole SYN packets while IPv4 responds in ~20ms.
    Pure IPv6-only hosts remain reachable as fallback.
    """
    global _INSTALLED
    if _INSTALLED:
        return
    if os.getenv("MEDIA_INSIGHT_PREFER_IPV4", "1").strip().lower() in {"0", "false", "no", "off"}:
        return

    orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_first_getaddrinfo(*args: Any, **kwargs: Any) -> list[Any]:
        results = orig_getaddrinfo(*args, **kwargs)
        if len(results) <= 1:
            return results
        v4 = [r for r in results if r[0] == socket.AF_INET]
        other = [r for r in results if r[0] != socket.AF_INET]
        return v4 + other

    socket.getaddrinfo = _ipv4_first_getaddrinfo  # type: ignore[assignment]
    _INSTALLED = True
