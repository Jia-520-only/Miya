"""Local desktop routes are not part of the LAN API."""

from ipaddress import ip_address
from urllib.parse import urlsplit

from fastapi import HTTPException, Request


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ip_address(host)
        return address.is_loopback or bool(getattr(address, "ipv4_mapped", None) and address.ipv4_mapped.is_loopback)
    except ValueError:
        return False


def is_local_desktop(request: Request) -> bool:
    if not request.client or not _is_loopback(request.client.host):
        return False
    # Deny requests induced by remote pages even when the browser is local.
    # The packaged renderer uses the privileged miya-app://dist origin;
    # development uses a loopback HTTP origin. Native clients have no Origin.
    origin = request.headers.get("origin")
    if origin == "miya-app://dist":
        return True
    if origin is None:
        return request.headers.get("sec-fetch-site") != "cross-site"
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in {"http", "https"} and _is_loopback(parsed.hostname or "")
    except ValueError:
        return False


async def require_local_desktop(request: Request) -> None:
    if not is_local_desktop(request):
        raise HTTPException(status_code=403, detail="此功能仅供本机桌面端使用。")


def resolve_chat_user(lookup_id: str) -> str:
    """Use the same linked identity for private desktop actions and chat."""
    import json
    from pathlib import Path

    try:
        users = json.loads(Path("config/permissions.json").read_text(encoding="utf-8")).get("users", [])
        for user in users:
            key = user.get("usg_id") or user.get("user_id")
            if key and str(key) == str(lookup_id or ""):
                return str(user.get("linked_to") or lookup_id)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return lookup_id
