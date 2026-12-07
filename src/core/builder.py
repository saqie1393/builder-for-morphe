# ---------------------------------------------------------
# Copyright (C) 2026 krvstek (Original Author)
# Copyright (C) 2026 The uni-apks Contributors (Modifications)
# 
# DO NOT REMOVE OR ALTER THIS COPYRIGHT HEADER.
# This file is part of uni-apks.
# Licensed under the GNU GPLv3. You may modify this file,
# but you MUST keep this original copyright notice intact
# and prominently state any changes made.
# See the AUTHORS file in the root directory for details.
# ---------------------------------------------------------

import base64
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path

from src.core.axml import AxmlError, added_components
from src.core.config import BUILD_DIR, TEMP_DIR, AppEntry, Config
from src.core.logger import IS_GITHUB, epr, is_interrupted, pr, wpr
from src.core.module import abi_split_name, build_module
from src.core.network import NetworkError, NetworkManager
from src.core.patcher import PatcherCLI, PatcherError, SignatureError
from src.core.prebuilts import (
    APKSIGNER,
    PatchBundle,
    fetch_cli,
    fetch_patches,
    fetch_reseam_cli,
    get_highest_ver,
)
from src.core.reseam import (
    MountUnsupportedError,
    ReseamPatcher,
    ReseamSigning,
    prepare_reseam_signing,
)
from src.core.rootbridge import BridgeError, apply_bridge, ensure_smali, plan_bridge
from src.scrapers.base import BaseScraper, DownloadResult, ScraperError

_failed_signatures: set[str] = set()


class BuilderError(Exception):
    pass

class RootUnsupportedError(Exception):
    """The app can't be built as a root module (not an error of the build itself)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)

# build.md line for a variant that was skipped because the app doesn't support it
SKIPPED_PREFIX = "- ⚪ »"

def _make_scraper(source: str, net: NetworkManager) -> BaseScraper:
    from src.scrapers.apkmirror import APKMirrorScraper
    from src.scrapers.github import GitHubScraper
    match source:
        case "apkmirror":
            return APKMirrorScraper(net)
        case "github":
            return GitHubScraper(net)
        case _:
            raise ValueError(f"Unknown APK source: {source!r}")

def _find_pkg_name(entry: AppEntry, scrapers: dict[str, BaseScraper]) -> tuple[str, str, set[str]]:
    failed: set[str] = set()
    for src, url in entry.dl_urls.items():
        try:
            metadata = scrapers[src].cached_metadata(url)
            pr(f"Package name of '{entry.table}' is '{metadata.pkg_name}'")
            return metadata.pkg_name, src, failed
        except (NetworkError, ScraperError) as exc:
            epr(f"Could not find '{entry.table}' in '{src}': {exc}")
            failed.add(src)
    raise BuilderError("Package name not found")

def _resolve_version(entry: AppEntry, patcher: PatcherCLI, list_patches: str, pkg_name: str, dl_from: str, scrapers: dict[str, BaseScraper], arch: str) -> tuple[str, str | None, bool]:
    vcode = None
    if entry.version not in ("auto", "latest", "exp"):
        version, is_custom = entry.version, True
    elif entry.version == "latest":
        versions = scrapers[dl_from].cached_metadata(entry.dl_urls[dl_from]).versions
        version = get_highest_ver(versions) if versions else ""
        if not version:
            raise BuilderError("Could not determine version")
        is_custom = True
    elif (v := patcher.get_last_supported_version(list_patches, pkg_name, entry.patches, arch=arch, experimental=entry.version == "exp")):
        version, vcode = v
        is_custom = False
    else:
        versions = scrapers[dl_from].cached_metadata(entry.dl_urls[dl_from]).versions
        version = get_highest_ver(versions) if versions else ""
        if not version:
            raise BuilderError("Could not determine version")
        is_custom = entry.version != "auto"

    vcode_str = f" (versionCode: {vcode})" if vcode else ""
    pr(f"Choosing version '{version}'{vcode_str} for '{entry.table}'")
    return version, vcode, is_custom

def _download_apk(entry: AppEntry, version: str, arch: str, pkg_name: str, scrapers: dict[str, BaseScraper], dl_from: str, failed_sources: set[str], version_code: str | None = None) -> DownloadResult:
    arch_f = arch.replace(" ", "")
    version_f = version.replace(" ", "").lstrip("v")
    base_name = f"{pkg_name}-v{version_f}-{arch_f}.apk"
    stock_apk = TEMP_DIR / base_name
    if stock_apk.exists():
        return DownloadResult(path=stock_apk, is_bundle=False)

    stock_apkm = stock_apk.with_suffix(".apkm")
    if stock_apkm.exists():
        return DownloadResult(path=stock_apkm, is_bundle=True)

    ordered_sources = [dl_from] + [src for src in entry.dl_urls if src != dl_from]
    for src in ordered_sources:
        if src in failed_sources:
            continue

        url = entry.dl_urls[src]
        pr(f"Downloading '{entry.table}' from '{src}'")
        try:
            return scrapers[src].download(url, version, stock_apk, arch, entry.dpi, version_code=version_code)
        except (NetworkError, ScraperError) as exc:
            epr(f"Failed to fetch '{entry.table}' from '{src}' (version='{version}', arch='{arch}'): {exc}")
    raise BuilderError("Stock APK not found")

def _extract_base_apk(apkm: Path, pkg_name: str, dest_dir: Path) -> Path:
    with zipfile.ZipFile(apkm, "r") as zf:
        names = zf.NameToInfo
        for name in ("base.apk", f"{pkg_name}.apk"):
            if name in names:
                zf.extract(name, dest_dir)
                return dest_dir / name
    raise BuilderError(f"Neither 'base.apk' nor '{pkg_name}.apk' found inside {apkm.name}")

def _verify_sig(dl_result: DownloadResult, pkg_name: str, patcher: PatcherCLI, table: str, skip_sigcheck: bool, strict_sigcheck: bool) -> None:
    if skip_sigcheck:
        wpr(f"Skipping APK signature verification for '{table}'")
        return

    if not patcher.has_signature(pkg_name):
        msg = f"No signature entry found in sig.txt for '{pkg_name}'"
        if strict_sigcheck:
            raise SignatureError(msg)

        wpr(f"{msg}, skipping it")
        return

    if not dl_result.is_bundle:
        if not patcher.check_signature(dl_result.path, pkg_name):
            raise SignatureError("APK signature mismatch")
        return

    with tempfile.TemporaryDirectory(dir=TEMP_DIR) as tmp_dir:
        apk_path = _extract_base_apk(dl_result.path, pkg_name, Path(tmp_dir))
        if not patcher.check_signature(apk_path, pkg_name):
            raise SignatureError("Bundle APK signature mismatch")

def _output_base(entry: AppEntry, arch: str, version: str, variant: str) -> str:
    """e.g. 'youtube-revanced-extended-nonroot-v21.39.525-all' or '...-root-v21.39.525-arm64-v8a'."""
    arch_f = arch.replace(" ", "")
    version_f = version.replace(" ", "").lstrip("v")
    # Some versions already end in the CPU type (Gboard: 18.5.4.993608717-release-arm64-v8a): don't repeat it
    if arch_f != "all" and version_f.endswith(f"-{arch_f}"):
        version_f = version_f[: -len(arch_f) - 1]
    base_name = f"{entry.app_name.lower().replace(" ", "-")}-{entry.brand.lower().replace(" ", "-")}"
    return f"{base_name}-{variant}-v{version_f}-{arch_f}"

def _apply_patch(entry: AppEntry, arch: str, version: str, force: bool, patcher: PatcherCLI, list_patches: str, dl_result: DownloadResult, root: bool = False) -> Path:
    auto_patches = patcher.resolve_auto_patches(list_patches)
    # Root builds can have their own patcher-args (root-patcher-args), e.g. without GmsCore options
    extra_args = entry.root_patcher_args if root and entry.root_patcher_args is not None else entry.patcher_args
    final_args = patcher.build_patch_args(patches=entry.patches, extra_args=extra_args, arch=arch, auto_patches=auto_patches, exclusive=entry.exclusive_patches, force=force, root=root, enable_auto=entry.auto_patches)
    apk_name = f"{_output_base(entry, arch, version, 'root' if root else 'nonroot')}{patcher.output_ext(dl_result.is_bundle)}"
    patched_apk = TEMP_DIR / apk_name

    pr(f"Building '{entry.table}' {'root module' if root else 'non-root APK'}")
    patcher.patch(dl_result.path, patched_apk, final_args)
    if root:
        return patched_apk
    apk_output = BUILD_DIR / apk_name
    shutil.move(patched_apk, apk_output)
    return apk_output

def root_unsupported_reason(dl_result: DownloadResult, patcher: PatcherCLI) -> str | None:
    """
    Why a root module can't be built from this stock download, or None if it can.

    A root module bind-mounts one patched APK over the installed app's base.apk. From a split bundle
    (.apkm) Morphe merges the splits into that one APK while patching, and the module installs the
    bundle's original splits first. Reseam keeps a bundle as split APKs (.apks) when it patches one,
    which can't be mounted, so Reseam builds of bundle-only apps stay non-root.
    """
    if dl_result.is_bundle and patcher.engine != "morphe":
        return "the stock app is only available as a split bundle (.apkm), which Reseam patches into split APKs that can't be mounted"
    return None

def _download_stock_splits(entry: AppEntry, version: str, arch: str, pkg_name: str, scrapers: dict[str, BaseScraper], version_code: str | None) -> Path:
    """Download the app's split bundle (.apkm) of this version, for root-stock = "split"."""
    arch_f = arch.replace(" ", "")
    version_f = version.replace(" ", "").lstrip("v")
    dest = TEMP_DIR / f"{pkg_name}-v{version_f}-{arch_f}-splits.apk"
    if (apkm := dest.with_suffix(".apkm")).exists():
        return apkm
    errors: list[str] = []
    for src, url in entry.dl_urls.items():
        pr(f"Downloading the split bundle of '{entry.table}' from '{src}'")
        try:
            result = scrapers[src].download(url, version, dest, arch, entry.dpi, version_code=version_code, bundle_only=True)
        except (NetworkError, ScraperError) as exc:
            errors.append(f"{src}: {exc}")
            continue
        if result.is_bundle:
            return result.path
        result.path.unlink(missing_ok=True)
        errors.append(f"{src}: not a split bundle")
    raise BuilderError(f"No split bundle (.apkm) of {version} found ({'; '.join(errors)})")

def _extract_stock_splits(apkm: Path, arch: str, dest_dir: Path, require_abi_split: bool = True) -> list[Path]:
    """
    APKM extractor: the split APKs of the bundle that a phone with this CPU type installs, i.e. every
    split except the native-library splits of other CPU types (screen-density and language splits
    are all kept). Bundles published per CPU type keep the libraries in base.apk and have no CPU split.
    """
    other_abis = {abi_split_name(a) for a in ("arm64-v8a", "armeabi-v7a", "x86", "x86_64") if a != arch}
    out: list[Path] = []
    with zipfile.ZipFile(apkm) as zf:
        for info in zf.infolist():
            name = info.filename
            if "/" in name or not name.endswith(".apk") or name in other_abis:
                continue
            target = dest_dir / name
            with zf.open(info) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            out.append(target)
    names = {p.name for p in out}
    if "base.apk" not in names:
        raise BuilderError(f"No base.apk inside {apkm.name}")
    if require_abi_split and abi_split_name(arch) not in names:
        raise BuilderError(f"{apkm.name} has no {abi_split_name(arch)}: the native libraries for {arch} are not in a split")
    return out

def _bundle_for_patching(apkm: Path, splits: list[Path], abi_split: str, out: Path) -> Path:
    """
    The bundle Morphe patches for a root module (Morphe converts a bundle to one APK while patching):
    the extracted splits, without the CPU split. The patched APK then has no native libraries, and
    the app loads them from the CPU split the module installs. Without a CPU split (libraries in
    base.apk) everything is kept, so the patched APK carries the libraries itself.
    """
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        for split in splits:
            if split.name != abi_split:
                zf.write(split, split.name)
        # Keep the bundle's own metadata (APKMirror's info.json, icon)
        with zipfile.ZipFile(apkm) as src:
            for info in src.infolist():
                if "/" not in info.filename and not info.filename.endswith(".apk"):
                    zf.writestr(info, src.read(info))
    return out

def _without_native_libs(apk: Path, out: Path) -> Path:
    """Copy of the APK without lib/: in a split-stock root module the app loads them from the installed CPU split."""
    with zipfile.ZipFile(apk) as zin, zipfile.ZipFile(out, "w") as zout:
        for info in zin.infolist():
            if info.filename.startswith("lib/"):
                continue
            with zin.open(info) as src, zout.open(info, "w") as dst:
                shutil.copyfileobj(src, dst)
    return out

def _warn_added_components(table: str, stock_apk: Path, patched_apk: Path, bridged: frozenset[str] = frozenset()) -> None:
    """
    Log the app components the patches add to the manifest. A root module mounts the patched APK
    over the installed app, and Android only registers the installed app's own components, so
    features that need the added ones don't work on root (the rest of the patches still do).
    Components the root bridge handles are left out.
    """
    try:
        added = [a for a in added_components(stock_apk, patched_apk) if a not in bridged]
    except (AxmlError, KeyError, OSError, zipfile.BadZipFile, IndexError, ValueError) as exc:
        wpr(f"'{table}' root module: could not compare the manifests ({exc})")
        return
    if added:
        kinds = sorted({a.split(" ", 1)[0] for a in added})
        shown = ", ".join(a.split(" ", 1)[1] for a in added if not a.startswith("activity-alias"))[:600]
        wpr(f"'{table}' root module: the patches add {len(added)} manifest component(s) ({', '.join(kinds)}) that a root mount "
            f"can't register, so the features that use them won't work on root: {shown or 'launcher icon aliases'}")

def _root_bridge(entry: AppEntry, stock_apk: Path, patched_apk: Path, net: NetworkManager, tmp_dir: Path) -> tuple[Path, frozenset[str]]:
    """
    With root-bridge on, rewrite the patched APK so the components its patches add work on root.
    Returns the APK to mount and the components bridged. If the bridge can't be built the plain
    patched APK is used (the added components then just don't work, as without the bridge).
    """
    if not entry.root_bridge:
        return patched_apk, frozenset()
    try:
        plan = plan_bridge(stock_apk, patched_apk)
        if not plan.bridged:
            pr(f"'{entry.table}' root bridge: the patches add no activity, receiver or provider, nothing to bridge")
            return patched_apk, frozenset()
        pr(f"'{entry.table}' root bridge: " + "; ".join(
            [f"{t} -> {h}" for t, h in {**plan.activities, **plan.receivers}.items()] + [f"provider {p}" for p in plan.providers]))
        jars = ensure_smali(net)
        work = tmp_dir / "bridge"
        work.mkdir()
        out = patched_apk.with_name(patched_apk.stem + "-bridged.apk")
        try:
            apply_bridge(patched_apk, out, plan, jars, work)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        patched_apk.unlink(missing_ok=True)
        return out, frozenset(plan.bridged)
    except (BridgeError, AxmlError, NetworkError, OSError, zipfile.BadZipFile, KeyError, IndexError, ValueError, subprocess.SubprocessError) as exc:
        wpr(f"'{entry.table}' root bridge failed, the module is built without it: {exc}")
        return patched_apk, frozenset()

def _build_root_module(entry: AppEntry, arch: str, version: str, force: bool, patcher: PatcherCLI, list_patches: str, dl_result: DownloadResult,
                       pkg_name: str, scrapers: dict[str, BaseScraper], version_code: str | None, strict_sigcheck: bool,
                       net: NetworkManager) -> Path:
    if reason := root_unsupported_reason(dl_result, patcher):
        raise RootUnsupportedError(reason)
    out_zip = BUILD_DIR / f"{_output_base(entry, arch, version, 'root')}.zip"

    apkm: Path | None = None
    if dl_result.is_bundle:
        # Only a split bundle exists (e.g. Facebook, Instagram, X): always the split way
        apkm = dl_result.path
    elif entry.root_stock == "split":
        try:
            apkm = _download_stock_splits(entry, version, arch, pkg_name, scrapers, version_code)
            # Some bundles (e.g. YT Music, published per CPU type) keep the native libraries in base.apk
            with zipfile.ZipFile(apkm) as zf:
                if abi_split_name(arch) not in zf.NameToInfo:
                    apkm = None
                    raise BuilderError(f"its split bundle has no {abi_split_name(arch)} (the native libraries are in base.apk)")
        except (BuilderError, zipfile.BadZipFile) as exc:
            wpr(f"'{entry.table}': {exc}. Building the root module with the full stock APK instead")

    if apkm is None:
        try:
            patched_apk = _apply_patch(entry, arch, version, force, patcher, list_patches, dl_result, root=True)
        except MountUnsupportedError as exc:
            raise RootUnsupportedError(str(exc)) from exc
        try:
            with tempfile.TemporaryDirectory(dir=TEMP_DIR) as tmp:
                patched_apk, bridged = _root_bridge(entry, dl_result.path, patched_apk, net, Path(tmp))
            _warn_added_components(entry.table, dl_result.path, patched_apk, bridged)
            return build_module(patched_apk, out_zip, stock_apk=dl_result.path, arch=arch, pkg_name=pkg_name, version=version, app_name=entry.app_name, brand=entry.brand)
        finally:
            patched_apk.unlink(missing_ok=True)

    # Split way: the original signed splits for this CPU type + one patched APK mounted over base.apk
    with tempfile.TemporaryDirectory(dir=TEMP_DIR) as tmp:
        tmp_dir = Path(tmp)
        splits_dir = tmp_dir / "stock"
        splits_dir.mkdir()
        splits = _extract_stock_splits(apkm, arch, splits_dir, require_abi_split=not dl_result.is_bundle)
        # Every split goes onto the phone as it is, so every one must carry the app developer's signature
        for split in splits:
            _verify_sig(DownloadResult(path=split), pkg_name, patcher, f"{entry.table} ({split.name})", entry.skip_sigcheck, strict_sigcheck)
        names = {p.name for p in splits}
        abi_split = abi_split_name(arch) if abi_split_name(arch) in names else ""
        pr(f"Stock splits for '{entry.table}' ({arch}): {', '.join(sorted(names))}")

        if dl_result.is_bundle:
            # APKM -> APK: Morphe merges the bundle into one patched APK (without the CPU split's libraries)
            patch_input = DownloadResult(path=_bundle_for_patching(apkm, splits, abi_split, tmp_dir / f"{pkg_name}-patch.apkm"), is_bundle=True)
            if not abi_split:
                wpr(f"'{entry.table}': the bundle has no {abi_split_name(arch)}, so the patched APK keeps the native libraries")
        else:
            patch_input = DownloadResult(path=_without_native_libs(dl_result.path, tmp_dir / f"{pkg_name}-nolibs.apk"))
        try:
            patched_apk = _apply_patch(entry, arch, version, force, patcher, list_patches, patch_input, root=True)
        except MountUnsupportedError as exc:
            raise RootUnsupportedError(str(exc)) from exc
        try:
            patched_apk, bridged = _root_bridge(entry, splits_dir / "base.apk", patched_apk, net, tmp_dir)
            _warn_added_components(entry.table, splits_dir / "base.apk", patched_apk, bridged)
            return build_module(patched_apk, out_zip, stock_splits=splits, arch=arch, pkg_name=pkg_name, version=version, app_name=entry.app_name, brand=entry.brand)
        finally:
            patched_apk.unlink(missing_ok=True)

def _file_info(path: Path) -> str:
    """Size and SHA-256 for the release notes, so a download can be checked before installing or flashing."""
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            digest.update(chunk)
    return f" · {path.stat().st_size / 1_000_000:.1f} MB ({path.stat().st_size:,} bytes) · SHA-256 `{digest.hexdigest()}`"

def _release_link(name: str, version: str) -> str:
    asset = re.sub(r"\.+", ".", re.sub(r"[^a-zA-Z0-9@+\-_.]", ".", name))
    return f"[`{version}`](https://github.com/{os.getenv('GITHUB_REPOSITORY')}/releases/download/{{TAG}}/{asset})" if IS_GITHUB else f"`{version}`"

def _build_single(entry: AppEntry, arch: str, label: str, net: NetworkManager, patcher: PatcherCLI, strict_sigcheck: bool) -> list[str]:
    if entry.table in _failed_signatures:
        epr(f"Skipped '{label}' due to previous signature mismatch")
        return []

    try:
        scrapers = {src: _make_scraper(src, net) for src in entry.dl_urls}
        pkg_name, dl_from, failed_sources = _find_pkg_name(entry, scrapers)
        list_patches = patcher.list_patches(pkg_name, experimental=entry.version == "exp")
        version, vcode, force = _resolve_version(entry, patcher, list_patches, pkg_name, dl_from, scrapers, arch)
        dl_result = _download_apk(entry, version, arch, pkg_name, scrapers, dl_from, failed_sources, version_code=vcode)
        _verify_sig(dl_result, pkg_name, patcher, label, entry.skip_sigcheck, strict_sigcheck)
    except (BuilderError, PatcherError, ScraperError, NetworkError, SignatureError) as exc:
        if isinstance(exc, SignatureError):
            _failed_signatures.add(entry.table)

        if not is_interrupted():
            epr(f"Building '{label}' failed! {exc}")
        return []

    # Non-root and root builds are independent: one failing must not drop the other
    lines: list[str] = []
    if "nonroot" in entry.variants:
        try:
            apk_output = _apply_patch(entry, arch, version, force, patcher, list_patches, dl_result)
            pr(f"Built {label} (non-root): '{apk_output}'")
            lines.append(f"- 🟢 » {label} (non-root APK): {_release_link(apk_output.name, version)}{_file_info(apk_output)}")
        except (PatcherError, OSError) as exc:
            if not is_interrupted():
                epr(f"Building '{label}' (non-root) failed! {exc}")

    if "root" in entry.variants:
        try:
            zip_output = _build_root_module(entry, arch, version, force, patcher, list_patches, dl_result, pkg_name, scrapers, vcode, strict_sigcheck, net)
            pr(f"Built {label} root module: '{zip_output}'")
            lines.append(f"- 🟢 » {label} (root module): {_release_link(zip_output.name, version)}{_file_info(zip_output)}")
        except RootUnsupportedError as exc:
            wpr(f"Not building '{label}' root module: {exc}")
            lines.append(f"{SKIPPED_PREFIX} {label} (root module): not supported, {exc}")
        except (PatcherError, OSError, ValueError, zipfile.BadZipFile, BuilderError, ScraperError, NetworkError, SignatureError) as exc:
            if not is_interrupted():
                epr(f"Building '{label}' root module failed! {exc}")
    return lines

def _make_patcher(entry: AppEntry, bundles: dict[tuple[str, str], PatchBundle], net: NetworkManager, ks_path: Path | None,
                  cli_cache: dict[tuple[str, str, str], Path], signing: dict[str, ReseamSigning | None]) -> PatcherCLI | None:
    """Patcher for the engine the app's patch bundles were built for (Morphe .mpp or Reseam .reseam)."""
    engines = {b.engine for b in bundles.values()}
    if len(engines) > 1:
        epr(f"'{entry.table}' mixes Morphe (.mpp) and Reseam (.reseam) patch sources, which can't be applied together")
        return None
    engine = engines.pop()
    if entry.patcher not in ("auto", engine):
        epr(f"'{entry.table}' sets patcher = \"{entry.patcher}\", but its patches are {engine} bundles")
        return None

    if engine == "morphe":
        key = ("morphe", entry.cli_source, entry.cli_version)
        if key not in cli_cache:
            try:
                cli_cache[key] = fetch_cli(entry.cli_source, entry.cli_version, net)
            except Exception as exc:
                epr(f"Could not fetch CLI '{entry.cli_source}': {exc}")
                return None
        return PatcherCLI(cli_cache[key], {k: b.path for k, b in bundles.items()}, APKSIGNER, ks_path=ks_path)

    key = ("reseam", entry.reseam_cli_source, entry.reseam_cli_version)
    if key not in cli_cache:
        try:
            cli_cache[key] = fetch_reseam_cli(entry.reseam_cli_source, entry.reseam_cli_version, net)
        except Exception as exc:
            epr(f"Could not fetch Reseam CLI '{entry.reseam_cli_source}': {exc}")
            return None
    if "reseam" not in signing:
        signing["reseam"] = prepare_reseam_signing()
    pr(f"Using Reseam patcher for '{entry.table}'")
    return ReseamPatcher(cli_cache[key], bundles, APKSIGNER, signing=signing["reseam"])

def _submit_entries(entries: list[AppEntry], pool: ThreadPoolExecutor, net: NetworkManager, ks_path: Path | None, strict_sigcheck: bool,
                    signing: dict[str, ReseamSigning | None]) -> list[Future[list[str]]]:
    futures: list[Future[list[str]]] = []
    cli_cache: dict[tuple[str, str, str], Path] = {}

    trust_by_src: dict[tuple[str, str], str] = {}
    for e in entries:
        if e.dl_urls:
            for src, spec in e.patches.items():
                if spec["trust"]:
                    trust_by_src.setdefault((src, spec["version"]), spec["trust"])

    all_patch_srcs = {(src, spec["version"]) for e in entries if e.dl_urls for src, spec in e.patches.items()}
    bundle_map: dict[tuple[str, str], PatchBundle] = {}
    for src, ver in all_patch_srcs:
        try:
            bundle_map[(src, ver)] = fetch_patches(src, ver, net, trust=trust_by_src.get((src, ver), ""))
        except Exception as exc:
            epr(f"Could not fetch patches from '{src}': {exc}")

    for entry in entries:
        if not entry.dl_urls:
            epr(f"No 'dlurl' option was set for '{entry.table}'")
            continue
        if not entry.patches:
            epr(f"No 'patches' table defined for '{entry.table}'")
            continue

        keys = [(src, spec["version"]) for src, spec in entry.patches.items()]
        if missing := [src for src, ver in keys if (src, ver) not in bundle_map]:
            epr(f"Skipping '{entry.table}': patches not available from {', '.join(missing)}")
            continue

        patcher = _make_patcher(entry, {k: bundle_map[k] for k in keys}, net, ks_path, cli_cache, signing)
        if patcher is None:
            continue

        arches = ("arm64-v8a", "armeabi-v7a") if entry.arch == "both" else (entry.arch,)
        for arch in arches:
            label = entry.app_name if entry.arch == "all" else f"{entry.app_name} ({arch})"
            futures.append(pool.submit(_build_single, entry, arch, label, net, patcher, strict_sigcheck))
    return futures

def run_build(entries: list[AppEntry], config: Config, net: NetworkManager) -> bool:
    if not entries:
        epr("No entries to build")
        return False

    ks_path: Path | None = None
    if ks_b64 := os.getenv("KEYSTORE_BASE64"):
        with tempfile.NamedTemporaryFile(dir=TEMP_DIR, suffix=".keystore", delete=False) as tf:
            tf.write(base64.b64decode(ks_b64))
            ks_path = Path(tf.name)
        if not (os.getenv("KEYSTORE_PASS") and os.getenv("KEYSTORE_ALIAS")):
            wpr("KEYSTORE_BASE64 is set but KEYSTORE_PASS/KEYSTORE_ALIAS are missing, the custom keystore will NOT be used")

    signing: dict[str, ReseamSigning | None] = {}
    try:
        with ThreadPoolExecutor(max_workers=config.parallel_jobs) as pool:
            futures = _submit_entries(entries, pool, net, ks_path, config.strict_sigcheck, signing)
    finally:
        if ks_path:
            ks_path.unlink(missing_ok=True)
        if (reseam_signing := signing.get("reseam")) and reseam_signing.temporary:
            reseam_signing.keystore.unlink(missing_ok=True)

    for tmp in TEMP_DIR.rglob("tmp*"):
        shutil.rmtree(tmp, ignore_errors=True)

    log_lines: list[str] = []
    for fut in as_completed(futures):
        log_lines.extend(fut.result())

    if not log_lines:
        epr("All builds failed")
        return False

    raw = "".join(cl.read_text(encoding="utf-8") for cl in sorted(TEMP_DIR.glob("*/changelog.md")))
    block_re = re.compile(r"^> ⚙️ » (CLI|Patches):.*?(?=^> ⚙️ »|\Z)", re.MULTILINE | re.DOTALL)
    cli_blocks: list[str] = []
    patch_blocks: list[str] = []
    for m in block_re.finditer(raw):
        (cli_blocks if m.group(1) == "CLI" else patch_blocks).append(m.group())
    changelogs = "".join(cli_blocks) + "".join(patch_blocks)
    microg_line = "▶️ » Install [MicroG-RE](https://github.com/MorpheApp/MicroG-RE/releases) to enable Google account sign-in for supported apps\n"
    Path("build.md").write_text("\n".join([*log_lines, "", microg_line, changelogs]), encoding="utf-8")
    pr("Done")
    return True