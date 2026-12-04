# ---------------------------------------------------------
# Copyright (C) 2026 krvstek (Original Author)
# Copyright (C) 2026 The uni-apks Contributors (Modifications)
# 
# DO NOT REMOVE OR ALTER THIS COPYRIGHT HEADER.
# This file is part of uni-apks.
# Canonical source: https://github.com/krvstek/uni-apks
#
# Licensed under the GNU GPLv3. You may modify this file,
# but you MUST keep this original copyright notice intact
# and prominently state any changes made.
# See the AUTHORS file in the root directory for details.
# ---------------------------------------------------------

import hashlib
import json
import os
import platform
import re
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.core.config import TEMP_DIR
from src.core.logger import pr, wpr
from src.core.network import NetworkManager

APKSIGNER: Path = Path("bin/apksigner.jar")
_KNOWN_PREFIXES = ("gitlab:", "github:")
_fetched_this_run: set[Path] = set()

# Patch bundle formats, in order of preference when a release ships both.
# Morphe bundles are '.mpp' files, Reseam bundles are signed '.reseam' zips.
ENGINE_BY_EXT: dict[str, str] = {".mpp": "morphe", ".reseam": "reseam"}
_PATCH_PATTERNS = (r"\.mpp$", r"\.reseam$")
_JAR_PATTERNS = (r"\.jar$",)

class PrebuiltsError(Exception):
    pass

@dataclass(frozen=True, slots=True)
class PatchBundle:
    path: Path
    engine: str  # "morphe" | "reseam"
    trust: str = ""  # Reseam signer public key (hex), empty for Morphe

def ver_key(ver: str) -> tuple[int, ...]:
    base = ver.split("-")[0]
    return tuple(int(x) for x in re.findall(r"\d+", base)) or (0,)

def _strip_src_prefix(src: str) -> str:
    for prefix in _KNOWN_PREFIXES:
        if src.startswith(prefix):
            return src.removeprefix(prefix)
    raise PrebuiltsError(f"Unknown source scheme in {src!r}, expected one of {_KNOWN_PREFIXES}")

def get_highest_ver(versions: list[str]) -> str:
    clean = [v.strip() for v in versions if v.strip()]
    if not clean:
        raise ValueError("Empty version list")
    return max(clean, key=ver_key)

def _org_dir(src: str) -> Path:
    d = TEMP_DIR / _strip_src_prefix(src).split("/")[0].lower()
    d.mkdir(parents=True, exist_ok=True)
    return d

def _append_changelog(cl_dir: Path, changelog: str) -> None:
    if changelog:
        with (cl_dir / "changelog.md").open("a", encoding="utf-8") as f:
            f.write(changelog)

def fetch_cli(cli_src: str, cli_ver: str, net: NetworkManager) -> Path:
    cli_dir = _org_dir(cli_src)
    jar, changelog, _ = _fetch_single_asset(cli_src, "CLI", cli_ver, _JAR_PATTERNS, cli_dir, net)
    _append_changelog(cli_dir, changelog)
    return jar

def _reseam_asset_name() -> str:
    machine = platform.machine().lower()
    if sys.platform.startswith("linux") and machine in ("x86_64", "amd64"):
        return "reseam-linux-x64"
    if sys.platform == "win32" and machine in ("x86_64", "amd64"):
        return "reseam-windows-x64.exe"
    raise PrebuiltsError(f"No official Reseam CLI build for {sys.platform}/{machine}: build it from source and set RESEAM_BIN")

def fetch_reseam_cli(cli_src: str, cli_ver: str, net: NetworkManager) -> Path:
    """Official Reseam CLI binary from its GitHub releases (or RESEAM_BIN, if set)."""
    if override := os.getenv("RESEAM_BIN"):
        path = Path(override)
        if not path.is_file():
            raise PrebuiltsError(f"RESEAM_BIN points to a missing file: {override}")
        return path

    cli_dir = _org_dir(cli_src)
    pattern = rf"^{re.escape(_reseam_asset_name())}"
    binary, changelog, _ = _fetch_single_asset(cli_src, "CLI", cli_ver, (pattern,), cli_dir, net)
    binary.chmod(0o755)
    _append_changelog(cli_dir, changelog)
    return binary

def fetch_patches(src: str, ver: str, net: NetworkManager, trust: str = "") -> PatchBundle:
    """Patch bundle of a release, in whichever format it ships: Morphe '.mpp' or Reseam '.reseam'."""
    cl_dir = _org_dir(src)
    path, changelog, release = _fetch_single_asset(src, "Patches", ver, _PATCH_PATTERNS, cl_dir, net)
    _append_changelog(cl_dir, changelog)
    engine = ENGINE_BY_EXT[path.suffix]
    if engine == "morphe":
        return PatchBundle(path=path, engine=engine)
    return PatchBundle(path=path, engine=engine, trust=_resolve_reseam_trust(path, release, src, net, trust))

def fetch_mpp(src: str, ver: str, net: NetworkManager) -> Path:
    bundle = fetch_patches(src, ver, net)
    if bundle.engine != "morphe":
        raise PrebuiltsError(f"{src} @ {ver} ships a {bundle.engine} bundle, not a Morphe .mpp")
    return bundle.path

def _embedded_pubkey(bundle: Path) -> str:
    try:
        with zipfile.ZipFile(bundle) as zf:
            return zf.read("manifest.pubkey").hex().lower()
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise PrebuiltsError(f"'{bundle.name}' is not a valid Reseam bundle: {exc}") from None

def _index_pubkey(release: dict[str, Any], gitlab: bool, net: NetworkManager) -> str:
    """Signer key from the 'patches.json' release index that Reseam bundle authors publish."""
    assets = release.get("assets", {}).get("links", []) if gitlab else release.get("assets", [])
    for a in assets:
        if a.get("name") != "patches.json":
            continue
        url = (a.get("direct_asset_url") or a.get("url")) if gitlab else a.get("browser_download_url")
        if not url:
            return ""
        try:
            index = json.loads(net.get(url))
            return str(index.get("bundle", {}).get("public_key", "")).strip().lower()
        except Exception as exc:
            wpr(f"Could not read Reseam release index '{url}': {exc}")
            return ""
    return ""

def _resolve_reseam_trust(bundle: Path, release: dict[str, Any] | None, src: str, net: NetworkManager, pinned: str) -> str:
    embedded = _embedded_pubkey(bundle)
    sidecar = bundle.with_name(f"{bundle.name}.pubkey")
    index_key = ""
    if release is not None:
        index_key = _index_pubkey(release, src.startswith("gitlab:"), net)
        if index_key:
            sidecar.write_text(index_key, encoding="utf-8")
    elif sidecar.is_file():
        index_key = sidecar.read_text(encoding="utf-8").strip()

    if pinned:
        if embedded != pinned:
            raise PrebuiltsError(f"Reseam bundle '{bundle.name}' is signed by {embedded}, but config trusts {pinned}")
        return pinned
    if index_key:
        if index_key != embedded:
            raise PrebuiltsError(f"Reseam bundle '{bundle.name}' signer {embedded} does not match its release index key {index_key}")
        wpr(f"Trusting Reseam signer {index_key} of '{src}' from its release index. Pin it with trust = \"{index_key}\" in config.toml")
        return index_key
    wpr(f"No release index for '{src}': trusting the signer embedded in '{bundle.name}' ({embedded}). Pin it with trust = \"{embedded}\" in config.toml")
    return embedded

def _match_rank(name: str, patterns: Sequence[str]) -> int | None:
    for rank, pattern in enumerate(patterns):
        if re.search(pattern, name):
            return rank
    return None

def _get_target_asset(assets: list[dict[str, Any]], patterns: Sequence[str], src: str, ver: str) -> dict[str, Any]:
    for rank in range(len(patterns)):
        matches = [a for a in assets if _match_rank(a.get("name", ""), patterns) == rank]
        if not matches:
            continue
        non_dev = [a for a in matches if "-dev" not in a.get("name", "")]
        target = non_dev if (len(matches) > 1 and non_dev) else matches
        if len(target) > 1:
            wpr(f"More than 1 asset found for {src} @ {ver}, falling back to the first one")
        return target[0]
    raise PrebuiltsError(f"No matching asset ({' or '.join(patterns)}) found for {src} @ {ver}")

def _build_changelog(tag: str, org: str, name: str, tag_name: str, gitlab: bool, clean_src: str) -> str:
    changelog = f"> ⚙️ » {tag}: `{org}/{name}`  \n"
    if tag == "Patches" and tag_name:
        if gitlab:
            changelog += f"[🔗 » Changelog](https://gitlab.com/{clean_src}/-/releases/{tag_name})\n\n"
        else:
            changelog += f"[🔗 » Changelog](https://github.com/{clean_src}/releases/tag/{tag_name})\n\n"
    return changelog

def _dest_name(asset_name: str, ver: str) -> str:
    """Asset name with the release version in it, so cached files of different versions never collide."""
    v = ver.lstrip("v")
    if not v or _has_version(asset_name, v):
        return asset_name
    stem, dot, ext = asset_name.rpartition(".")
    if dot and f".{ext}" in (".mpp", ".reseam", ".jar", ".exe"):
        return f"{stem}-{v}.{ext}"
    return f"{asset_name}-{v}"

def _verify_digest(file: Path, asset: dict[str, Any]) -> None:
    digest = str(asset.get("digest") or "")
    if not digest.startswith("sha256:"):
        return
    actual = hashlib.sha256(file.read_bytes()).hexdigest()
    if actual != digest.removeprefix("sha256:").lower():
        file.unlink(missing_ok=True)
        raise PrebuiltsError(f"Checksum mismatch for '{asset.get('name')}': expected {digest}, got sha256:{actual}")

def _fetch_single_asset(src: str, tag: str, ver: str, patterns: Sequence[str], cl_dir: Path, net: NetworkManager) -> tuple[Path, str, dict[str, Any] | None]:
    gitlab = src.startswith("gitlab:")
    clean_src = _strip_src_prefix(src)
    org = clean_src.split("/")[0]
    if gitlab:
        project = clean_src.replace("/", "%2F")
        base_url = f"https://gitlab.com/api/v4/projects/{project}/releases"
    else:
        base_url = f"https://api.github.com/repos/{clean_src}/releases"

    release = None
    if ver == "dev":
        releases = json.loads(net.get(base_url) if gitlab else net.get(base_url, headers=net.gh_headers))
        ver = get_highest_ver([r["tag_name"] for r in releases if r.get("tag_name")])
    elif ver == "latest":
        latest_url = f"{base_url}/permalink/latest" if gitlab else f"{base_url}/latest"
        release = json.loads(net.get(latest_url) if gitlab else net.get(latest_url, headers=net.gh_headers))
        ver = release.get("tag_name", "")

    if ver and (file := _find_cached(cl_dir, ver, patterns)):
        _fetched_this_run.add(file.resolve())
        return file, _build_changelog(tag, org, file.name, _tag_from_filename(file), gitlab, clean_src), release

    if release is None:
        release_url = f"{base_url}/{ver}" if gitlab else f"{base_url}/tags/{ver}"
        release = json.loads(net.get(release_url) if gitlab else net.get(release_url, headers=net.gh_headers))

    raw_assets = release.get("assets", {}).get("links", []) if gitlab else release.get("assets", [])
    asset = _get_target_asset(raw_assets, patterns, src, ver)
    file = cl_dir / _dest_name(asset["name"], release.get("tag_name", "") or ver)
    for old_file in cl_dir.iterdir():
        # Never delete a file fetched earlier in this run (e.g. 'latest' and 'dev' patches of the same org)
        if (old_file.is_file() and not old_file.name.startswith("tmp.") and _match_rank(old_file.name, patterns) is not None
                and old_file.resolve() not in _fetched_this_run):
            old_file.unlink(missing_ok=True)
            old_file.with_name(f"{old_file.name}.pubkey").unlink(missing_ok=True)

    asset_url = (asset.get("direct_asset_url") or asset["url"]) if gitlab else asset["url"]
    pr(f"Getting '{asset['name']}' from '{asset_url}'")
    if gitlab:
        net.download(asset_url, file)
    else:
        net.download(asset_url, file, headers=net.gh_headers | {"Accept": "application/octet-stream"})
        _verify_digest(file, asset)

    _fetched_this_run.add(file.resolve())
    tag_name = release.get("tag_name", "")
    return file, _build_changelog(tag, org, asset["name"], tag_name, gitlab, clean_src), release

def _has_version(name: str, v: str) -> bool:
    """True when 'name' contains version 'v' as a whole version (so '5.0.0' does not match '5.0.0-dev.1')."""
    for m in re.finditer(re.escape(v), name):
        before = name[: m.start()]
        after = name[m.end():]
        if before and before[-1].isdigit():
            continue
        if re.match(r"(?:[.-]?\d|-(?:dev|alpha|beta|rc))", after, re.IGNORECASE):
            continue
        return True
    return False

def _find_cached(dir_path: Path, name_ver: str, patterns: Sequence[str]) -> Path | None:
    v = name_ver.lstrip("v")
    candidates: list[tuple[int, Path]] = []
    for f in dir_path.iterdir():
        if not f.is_file() or f.name.startswith("tmp."):
            continue
        rank = _match_rank(f.name, patterns)
        if rank is not None and _has_version(f.name, v):
            candidates.append((rank, f))
    if not candidates:
        return None
    best = min(rank for rank, _ in candidates)
    return max((f for rank, f in candidates if rank == best), key=lambda f: ver_key(f.name))

def _tag_from_filename(file: Path) -> str:
    m = re.search(r"-(\d[\w.]*)(?:-[^.]+)?\.\w+$", file.name)
    if m:
        return f"v{m.group(1)}"
    return ""
