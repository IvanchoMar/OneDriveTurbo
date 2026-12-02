"""Resolve OneDrive shared links (files or folders) and direct URLs into downloadable items."""

import base64
from dataclasses import dataclass
import json
from pathlib import PurePosixPath
import re
import time
from typing import Callable, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BADGER_TOKEN_URL = "https://api-badgerp.svc.ms/v1.0/token"
BADGER_APP_ID = "5cbed6ac-a083-4e14-b191-b4ba07653de2"
MPC_API_BASE = "https://my.microsoftpersonalcontent.com/_api/v2.0"
LEGACY_API_BASE = "https://api.onedrive.com/v1.0"


@dataclass
class ResolvedFile:
    """Metadata and refresh info for a single downloadable file."""

    name: str
    relative_path: str
    size: int
    download_url: str
    tempauth_exp: Optional[int]
    source_url: str
    item_id: Optional[str] = None
    drive_id: Optional[str] = None
    resolver_kind: str = "direct"  # spo_badger | legacy | direct
    supports_ranges: bool = True

    def refresh(self) -> "ResolvedFile":
        """Obtain a fresh download URL (e.g. before tempauth expires)."""
        if self.resolver_kind == "spo_badger":
            return refresh_spo_item(self)
        if self.resolver_kind == "legacy":
            return refresh_legacy_item(self)
        return self


def is_onedrive_url(url: str) -> bool:
    """Return True if the URL looks like a OneDrive / 1drv.ms / SharePoint link."""
    host = urllib.parse.urlparse(url).netloc.lower()
    return any(
        dom in host
        for dom in ("1drv.ms", "onedrive.live.com", "onedrive.com", "sharepoint.com")
    )


def encode_share_id(share_url: str) -> str:
    """Encode a share URL into Microsoft's u!<base64url> share token."""
    raw = base64.urlsafe_b64encode(share_url.encode("utf-8")).decode("ascii").rstrip("=")
    return f"u!{raw}"


def parse_tempauth_exp(url: str) -> Optional[int]:
    """Extract JWT exp timestamp from a SharePoint/OneDrive tempauth query parameter."""
    try:
        query = urllib.parse.urlparse(url).query
        params = urllib.parse.parse_qs(query)
        tempauth = params.get("tempauth", [None])[0]
        if not tempauth:
            return None
        parts = tempauth.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
        exp = claims.get("exp")
        return int(exp) if exp is not None else None
    except Exception:
        return None


def _sanitize_rel_part(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip()
    if cleaned in ("", ".", ".."):
        return "archivo"
    return cleaned


def _http_json(url: str, headers: Optional[dict] = None, data: Optional[bytes] = None) -> dict:
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers or {"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _get_badger_headers() -> dict:
    tok = _http_json(
        BADGER_TOKEN_URL,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        data=json.dumps({"appId": BADGER_APP_ID}).encode("utf-8"),
    )
    return {
        "Authorization": f"Badger {tok['token']}",
        "Prefer": "autoredeem",
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
    }


def _collect_spo_children(
    initial_data: dict,
    headers: dict,
    source_url: str,
    prefix: str = "",
) -> List[ResolvedFile]:
    items: List[ResolvedFile] = []
    if "@content.downloadUrl" in initial_data and not initial_data.get("folder"):
        name = _sanitize_rel_part(initial_data.get("name") or "onedrive_file")
        dl = initial_data["@content.downloadUrl"]
        parent_ref = initial_data.get("parentReference") or {}
        items.append(
            ResolvedFile(
                name=name,
                relative_path=str(PurePosixPath(prefix) / name) if prefix else name,
                size=int(initial_data.get("size") or 0),
                download_url=dl,
                tempauth_exp=parse_tempauth_exp(dl),
                source_url=source_url,
                item_id=initial_data.get("id"),
                drive_id=parent_ref.get("driveId"),
                resolver_kind="spo_badger",
            )
        )
        return items

    page_data = initial_data
    children = list(page_data.get("children") or page_data.get("value") or [])
    next_link = page_data.get("children@odata.nextLink") or page_data.get("@odata.nextLink")

    while True:
        for child in children:
            cname = _sanitize_rel_part(child.get("name") or "item")
            rel = str(PurePosixPath(prefix) / cname) if prefix else cname
            if child.get("folder") is not None:
                drive_id = (child.get("parentReference") or {}).get("driveId")
                cid = child.get("id")
                if drive_id and cid:
                    sub_url = f"{MPC_API_BASE}/drives/{urllib.parse.quote(drive_id)}/items/{urllib.parse.quote(cid)}?expand=children"
                    sub_data = _http_json(sub_url, headers=headers)
                    items.extend(_collect_spo_children(sub_data, headers, source_url, rel))
            elif "@content.downloadUrl" in child:
                dl = child["@content.downloadUrl"]
                parent_ref = child.get("parentReference") or {}
                items.append(
                    ResolvedFile(
                        name=cname,
                        relative_path=rel,
                        size=int(child.get("size") or 0),
                        download_url=dl,
                        tempauth_exp=parse_tempauth_exp(dl),
                        source_url=source_url,
                        item_id=child.get("id"),
                        drive_id=parent_ref.get("driveId"),
                        resolver_kind="spo_badger",
                    )
                )
        if not next_link:
            break
        page_data = _http_json(next_link, headers=headers)
        children = list(page_data.get("value") or [])
        next_link = page_data.get("@odata.nextLink")

    return items


def refresh_spo_item(item: ResolvedFile) -> ResolvedFile:
    """Refresh download URL for an item resolved via SPO Badger API."""
    headers = _get_badger_headers()
    share_id = encode_share_id(item.source_url)
    # Re-redeem root share first or fetch specific item directly
    if item.drive_id and item.item_id:
        try:
            _http_json(f"{MPC_API_BASE}/shares/{share_id}/driveitem", headers=headers)
            data = _http_json(
                f"{MPC_API_BASE}/drives/{urllib.parse.quote(item.drive_id)}/items/{urllib.parse.quote(item.item_id)}",
                headers=headers,
            )
            dl = data.get("@content.downloadUrl")
            if dl:
                return ResolvedFile(
                    name=item.name,
                    relative_path=item.relative_path,
                    size=int(data.get("size") or item.size),
                    download_url=dl,
                    tempauth_exp=parse_tempauth_exp(dl),
                    source_url=item.source_url,
                    item_id=item.item_id,
                    drive_id=item.drive_id,
                    resolver_kind="spo_badger",
                )
        except Exception:
            pass

    # Fallback: re-walk from share root and match by item_id or relative_path
    root_data = _http_json(f"{MPC_API_BASE}/shares/{share_id}/driveitem?expand=children", headers=headers)
    for candidate in _collect_spo_children(root_data, headers, item.source_url):
        if (item.item_id and candidate.item_id == item.item_id) or candidate.relative_path == item.relative_path:
            return candidate
    raise RuntimeError(f"No se pudo renovar el enlace de descarga para {item.name}")


def _collect_legacy_children(data: dict, source_url: str, prefix: str = "") -> List[ResolvedFile]:
    items: List[ResolvedFile] = []
    if "@content.downloadUrl" in data and not data.get("folder"):
        name = _sanitize_rel_part(data.get("name") or "onedrive_file")
        dl = data["@content.downloadUrl"]
        items.append(
            ResolvedFile(
                name=name,
                relative_path=str(PurePosixPath(prefix) / name) if prefix else name,
                size=int(data.get("size") or 0),
                download_url=dl,
                tempauth_exp=parse_tempauth_exp(dl),
                source_url=source_url,
                item_id=data.get("id"),
                drive_id=(data.get("parentReference") or {}).get("driveId"),
                resolver_kind="legacy",
            )
        )
        return items

    for child in data.get("children") or data.get("value") or []:
        cname = _sanitize_rel_part(child.get("name") or "item")
        rel = str(PurePosixPath(prefix) / cname) if prefix else cname
        if child.get("folder") is not None:
            drive_id = (child.get("parentReference") or {}).get("driveId")
            cid = child.get("id")
            if drive_id and cid:
                sub = _http_json(
                    f"{LEGACY_API_BASE}/drives/{urllib.parse.quote(drive_id)}/items/{urllib.parse.quote(cid)}?expand=children"
                )
                items.extend(_collect_legacy_children(sub, source_url, rel))
        elif "@content.downloadUrl" in child:
            dl = child["@content.downloadUrl"]
            items.append(
                ResolvedFile(
                    name=cname,
                    relative_path=rel,
                    size=int(child.get("size") or 0),
                    download_url=dl,
                    tempauth_exp=parse_tempauth_exp(dl),
                    source_url=source_url,
                    item_id=child.get("id"),
                    drive_id=(child.get("parentReference") or {}).get("driveId"),
                    resolver_kind="legacy",
                )
            )
    return items


def refresh_legacy_item(item: ResolvedFile) -> ResolvedFile:
    """Refresh download URL for an item resolved via legacy api.onedrive.com."""
    share_id = encode_share_id(item.source_url)
    root = _http_json(f"{LEGACY_API_BASE}/shares/{share_id}/root?expand=children")
    for candidate in _collect_legacy_children(root, item.source_url):
        if (item.item_id and candidate.item_id == item.item_id) or candidate.relative_path == item.relative_path:
            return candidate
    raise RuntimeError(f"No se pudo renovar el enlace legacy para {item.name}")


def _resolve_direct_url(url: str) -> ResolvedFile:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Range": "bytes=0-0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            headers = resp.headers
            status = resp.status
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        if exc.code in (405, 416):
            req2 = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req2, timeout=20) as resp:
                headers = resp.headers
                status = resp.status
                final_url = resp.geturl()
        else:
            raise

    total_size = 0
    cr = headers.get("Content-Range")
    if cr and "/" in cr:
        tail = cr.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            total_size = int(tail)
    elif headers.get("Content-Length") and headers["Content-Length"].isdigit():
        total_size = int(headers["Content-Length"])

    supports_ranges = status == 206 or headers.get("Accept-Ranges", "").lower() == "bytes"
    cd = headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)\"?", cd, re.IGNORECASE)
    if m:
        raw_name = urllib.parse.unquote(m.group(1) or m.group(2))
    else:
        path_name = urllib.parse.unquote(PurePosixPath(urllib.parse.urlparse(final_url).path).name)
        raw_name = path_name or "descarga.bin"
    name = _sanitize_rel_part(raw_name)
    return ResolvedFile(
        name=name,
        relative_path=name,
        size=total_size,
        download_url=final_url,
        tempauth_exp=parse_tempauth_exp(final_url),
        source_url=url,
        resolver_kind="direct",
        supports_ranges=supports_ranges,
    )


def resolve_url(url: str) -> List[ResolvedFile]:
    """Resolve a OneDrive share link (or direct HTTP URL) into one or more downloadable files."""
    clean_url = url.strip()
    if not clean_url:
        raise ValueError("La URL está vacía.")

    if is_onedrive_url(clean_url):
        share_id = encode_share_id(clean_url)
        spo_error = None
        try:
            headers = _get_badger_headers()
            data = _http_json(
                f"{MPC_API_BASE}/shares/{share_id}/driveitem?expand=children",
                headers=headers,
            )
            files = _collect_spo_children(data, headers, clean_url)
            if files:
                return files
        except Exception as exc:
            spo_error = exc

        try:
            data = _http_json(f"{LEGACY_API_BASE}/shares/{share_id}/root?expand=children")
            files = _collect_legacy_children(data, clean_url)
            if files:
                return files
        except Exception as legacy_exc:
            if spo_error:
                raise RuntimeError(
                    f"No se pudo resolver el enlace de OneDrive (SPO: {spo_error}; Legacy: {legacy_exc})"
                ) from legacy_exc
            raise

        raise RuntimeError("La carpeta de OneDrive está vacía o no contiene archivos descargables.")

    return [_resolve_direct_url(clean_url)]
