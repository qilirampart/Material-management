"""GitHub Release update discovery and download helpers."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import requests


APP_VERSION = "0.5.12"
REPOSITORY = "qilirampart/Material-management"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
LATEST_RELEASE_PAGE_URL = f"https://github.com/{REPOSITORY}/releases/latest"
_VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
_SHA256_RE = re.compile(r"sha256:([a-fA-F0-9]{64})")
_CONTENT_RANGE_RE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")
_RESUME_SEGMENT_BYTES = 8 * 1024 * 1024
_RETRY_PROGRESS_BYTES = 1024 * 1024


class UpdateError(RuntimeError):
    """An update error that is safe to show to the user."""

    user_safe = True


def version_key(value: str) -> tuple[int, int, int]:
    match = _VERSION_RE.match(str(value).strip())
    if not match:
        raise UpdateError(f"发布版本号格式无效：{value}")
    return tuple(int(part or 0) for part in match.groups())


def _platform_asset(assets: list[dict], system: str | None = None) -> dict | None:
    system = (system or platform.system()).lower()
    suffix = ".exe" if system == "windows" else ".zip" if system == "darwin" else ""
    if not suffix:
        return None
    candidates = [asset for asset in assets if str(asset.get("name", "")).lower().endswith(suffix)]
    # The online installer is a shareable bootstrapper, not an in-app update.
    # Updating through it downloads the same full installer a second time and
    # can hit WinInet's short timeout on slow connections.
    full_name = "dianzhongmaterialassistant-setup-" if system == "windows" else "dianzhongmaterialassistant-macos-"
    preferred = [asset for asset in candidates if str(asset.get("name", "")).lower().startswith(full_name)]
    return (preferred or candidates or [None])[0]


def _safe_download_url(value: str) -> str:
    try:
        parsed = urlparse(value)
        trusted = (parsed.scheme == "https" and parsed.username is None and parsed.port in (None, 443)
                   and parsed.hostname in {"github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"})
    except ValueError:
        trusted = False
    if not trusted:
        raise UpdateError("更新包地址无效，请稍后重试。")
    return value


def _redirect_release_fallback(*, current_version: str, system: str | None, request_get) -> dict:
    """Use GitHub's public latest-release redirect when API quota is exhausted."""
    try:
        response = request_get(
            LATEST_RELEASE_PAGE_URL,
            headers={"User-Agent": "DianzhongMaterialAssistant"},
            timeout=(5, 20),
            allow_redirects=True,
        )
        response.raise_for_status()
        parsed = urlparse(str(response.url))
    except requests.RequestException as exc:
        raise UpdateError("GitHub 更新服务暂时不可用，请稍后重试。") from exc
    expected_prefix = f"/{REPOSITORY}/releases/tag/"
    if parsed.scheme != "https" or parsed.hostname != "github.com" or not parsed.path.startswith(expected_prefix):
        raise UpdateError("无法识别 GitHub 最新发布版本，请稍后重试。")
    latest_version = parsed.path[len(expected_prefix):].lstrip("v")
    latest_key = version_key(latest_version)
    system = (system or platform.system()).lower()
    if system == "windows":
        name = f"DianzhongMaterialAssistant-Setup-{latest_version}.exe"
    elif system == "darwin":
        name = f"DianzhongMaterialAssistant-macos-{latest_version}.zip"
    else:
        name = ""
    asset = None
    if name:
        asset = {
            "name": name,
            "url": _safe_download_url(f"https://github.com/{REPOSITORY}/releases/download/v{latest_version}/{name}"),
            "size": 0,
        }
    return {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": latest_key > version_key(current_version),
        "release_url": _safe_download_url(f"https://github.com{parsed.path}"),
        "asset": asset,
        "notes": "通过 GitHub Release 页面查询（API 配额已满）。",
    }


def check_for_update(*, current_version: str = APP_VERSION, system: str | None = None, request_get=requests.get) -> dict:
    """Return update metadata from the repository's latest public release."""
    try:
        response = request_get(
            LATEST_RELEASE_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "DianzhongMaterialAssistant"},
            timeout=(5, 20),
        )
        response.raise_for_status()
        payload = response.json()
    except requests.HTTPError as exc:
        if getattr(exc.response, "status_code", None) == 403:
            return _redirect_release_fallback(
                current_version=current_version,
                system=system,
                request_get=request_get,
            )
        raise UpdateError("GitHub 更新服务暂时不可用，请稍后重试。") from exc
    except requests.RequestException as exc:
        raise UpdateError("无法连接 GitHub 更新服务，请检查网络后重试。") from exc
    except (TypeError, ValueError) as exc:
        raise UpdateError("GitHub 返回的更新信息无效，请稍后重试。") from exc

    if not isinstance(payload, dict) or payload.get("draft"):
        raise UpdateError("GitHub 尚未提供可用更新版本。")
    latest_version = str(payload.get("tag_name", "")).lstrip("v")
    latest_key = version_key(latest_version)
    current_key = version_key(current_version)
    assets = payload.get("assets", [])
    if not isinstance(assets, list):
        assets = []
    asset = _platform_asset(assets, system)
    if asset and asset.get("browser_download_url"):
        digest = _asset_hash(asset)
        asset = {
            "name": str(asset.get("name", "更新包")),
            "url": _safe_download_url(str(asset["browser_download_url"])),
            "size": int(asset.get("size") or 0),
        }
        if digest:
            asset["digest"] = f"sha256:{digest}"
    else:
        asset = None
    return {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": latest_key > current_key,
        "release_url": _safe_download_url(str(payload.get("html_url", f"https://github.com/{REPOSITORY}/releases/latest"))),
        "asset": asset,
        "notes": str(payload.get("body") or "").strip(),
    }


def _asset_hash(asset):
    match = _SHA256_RE.fullmatch(str(asset.get("digest") or ""))
    return match[1].lower() if match else ""


def _transfer_size(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError):
        raise UpdateError("更新服务器返回了无效的文件大小，请重新检查更新。") from None


def _strong_etag(value):
    return value if isinstance(value, str) and re.fullmatch(r'"[^"\x00-\x1f]*"', value) else ""


def _resume_state(partial, sidecar, identity):
    try:
        state = json.loads(sidecar.read_text(encoding="utf-8"))
        offset = partial.stat().st_size
    except (FileNotFoundError, ValueError):
        return {}, 0
    if not isinstance(state, dict):
        return {}, 0
    state["etag"] = _strong_etag(state.get("etag"))
    if (state.get("release") != identity or not (identity["sha256"] or state["etag"])
            or (identity["size"] and state.get("total") != identity["size"])
            or type(state.get("total")) is not int or not 0 < offset <= state["total"]):
        return {}, 0
    return state, offset


class _InterruptedTransfer(UpdateError):
    pass


def _transfer_response(response, partial, sidecar, identity, state, offset, progress):
    status = response.status_code
    if status in (408, 500, 502, 503, 504):
        raise _InterruptedTransfer(f"更新服务器暂时无法传输（HTTP {status}）。")
    if status not in (200, 206):
        raise UpdateError(f"更新服务器拒绝下载（HTTP {status}），请重新检查更新或使用完整安装包。")
    _safe_download_url(response.url)
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise UpdateError("更新服务器返回了不支持的压缩传输，请使用完整安装包。")
    length = _transfer_size(response.headers.get("Content-Length"))
    etag = _strong_etag(response.headers.get("ETag"))
    expected = identity["size"]
    if status == 206:
        match = _CONTENT_RANGE_RE.fullmatch(response.headers.get("Content-Range", ""))
        start, end, total = map(int, match.groups()) if match else (-1, -1, 0)
        if (not offset or start != offset or total != state["total"]
                or not start <= end < min(total, offset + _RESUME_SEGMENT_BYTES)
                or (length and length != end - offset + 1)
                or (not identity["sha256"] and etag != state["etag"])):
            raise UpdateError("服务器返回的续传位置或文件标识不一致，未追加数据。请重新检查更新或使用完整安装包。")
        transfer_end = end + 1
    else:
        # A changed validator or a server ignoring Range may return 200.
        # In either case the body is a whole new file and must never be appended.
        total = length or expected
        if not total or (expected and total != expected):
            raise UpdateError("更新文件大小与发布记录不一致，请重新检查更新。")
        offset = 0
        transfer_end = total
    written = offset
    started = time.monotonic()
    with partial.open("ab" if offset else "wb") as stream:
        if not offset:
            sidecar.write_text(json.dumps({"release": identity, "total": total, "etag": etag}), encoding="utf-8")
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            if written + len(chunk) > transfer_end:
                sidecar.unlink(missing_ok=True)
                raise UpdateError("收到的数据超过更新包大小，未安装，请重新检查更新。")
            stream.write(chunk)
            written += len(chunk)
            if progress:
                elapsed = max(time.monotonic() - started, 0.001)
                progress({"downloaded": written, "total": total, "resumed": bool(offset),
                          "bytes_per_second": (written - offset) / elapsed})
    if written != transfer_end:
        raise _InterruptedTransfer("连接提前结束，更新包还未下载完整。")
    return total, written


def _finish_transfer(partial, sidecar, target, total, expected_hash):
    error = ""
    if partial.stat().st_size != total:
        error = "更新包大小校验失败"
    else:
        with partial.open("rb") as stream:
            signature = stream.read(2)
            if signature != (b"MZ" if target.suffix.lower() == ".exe" else b"PK"):
                error = "更新包文件格式校验失败"
            elif expected_hash:
                stream.seek(0)
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                if digest.hexdigest() != expected_hash:
                    error = "更新包 SHA-256 校验失败"
    if error:
        partial.unlink(missing_ok=True)
        sidecar.unlink(missing_ok=True)
        raise UpdateError(error + "，已丢弃无效数据，请重新下载。")
    os.replace(partial, target)
    sidecar.unlink(missing_ok=True)
    return target


def download_update(asset: dict, destination_dir: Path, progress=None, request_get=requests.get) -> Path:
    """Resume an interrupted official asset; expose only fully validated packages."""
    url = _safe_download_url(str(asset.get("url", "")))
    name = str(asset.get("name", ""))
    target = destination_dir / name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.(?:exe|zip)", name, re.IGNORECASE):
        raise UpdateError("更新包文件名无效。")
    identity = {"url": url, "size": _transfer_size(asset.get("size")), "sha256": _asset_hash(asset)}
    partial = target.with_suffix(target.suffix + ".part")
    sidecar = partial.with_suffix(".part.json")
    try:
        destination_dir.mkdir(parents=True, exist_ok=True)
        attempt = 0
        while True:
            state, offset = _resume_state(partial, sidecar, identity)
            if offset and offset == state["total"]:
                return _finish_transfer(partial, sidecar, target, state["total"], identity["sha256"])
            headers = {"User-Agent": "DianzhongMaterialAssistant", "Accept-Encoding": "identity"}
            if offset:
                end = min(state["total"], offset + _RESUME_SEGMENT_BYTES) - 1
                headers["Range"] = f"bytes={offset}-{end}"
                if state.get("etag"):
                    headers["If-Range"] = state["etag"]
            try:
                with request_get(url, stream=True, timeout=(10, 90), headers=headers) as response:
                    if response.status_code == 416 and offset and attempt < 2:
                        _safe_download_url(response.url)
                        # Server no longer recognizes the saved range.
                        sidecar.unlink(missing_ok=True)
                        attempt += 1
                        continue
                    total, written = _transfer_response(response, partial, sidecar, identity, state, offset, progress)
            except (requests.RequestException, _InterruptedTransfer) as exc:
                if isinstance(exc, requests.exceptions.SSLError):
                    raise UpdateError("无法验证更新服务器的安全证书，请检查网络设置。") from exc
                detail = ("连接超时" if isinstance(exc, requests.Timeout) else
                          str(exc) if isinstance(exc, _InterruptedTransfer) else "下载连接中断")
                saved_state, saved = _resume_state(partial, sidecar, identity)
                hint = "已保留下载进度" if saved else "没有可安全续传的进度"
                if saved - offset >= _RETRY_PROGRESS_BYTES:
                    attempt = 0  # Meaningful progress: permit more recovery, but never spin on a stalled link.
                if attempt == 2:
                    raise UpdateError(f"{detail}；{hint}，请重试下载。") from exc
                if progress:
                    progress({"phase": "retrying", "downloaded": saved, "total": saved_state.get("total", 0),
                              "reason": detail, "retry": attempt + 1})
                time.sleep(1 + attempt)
                attempt += 1
            else:
                if written == total:
                    return _finish_transfer(partial, sidecar, target, total, identity["sha256"])
                attempt = 0
    except OSError as exc:
        error = getattr(exc, "winerror", None)
        detail = ("存储空间不足" if exc.errno == errno.ENOSPC or error in (39, 112) else
                  "更新目录或文件无法读写")
        code = f"WinError {error}" if error is not None else f"errno {exc.errno}"
        raise UpdateError(f"{detail}（{code}）：{exc.filename or destination_dir}。{exc.strerror or ''} 请检查该位置后重试。") from exc
