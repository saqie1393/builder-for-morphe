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
import os
import re
import shutil
import tempfile
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path

from src.core.config import BUILD_DIR, TEMP_DIR, AppEntry, Config
from src.core.logger import IS_GITHUB, epr, is_interrupted, pr, wpr
from src.core.module import build_module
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
from src.core.reseam import ReseamPatcher, ReseamSigning, prepare_reseam_signing
from src.scrapers.base import BaseScraper, DownloadResult, ScraperError

_failed_signatures: set[str] = set()


class BuilderError(Exception):
    pass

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

def _output_base(entry: AppEntry, arch: str, version: str) -> str:
    arch_f = arch.replace(" ", "")
    version_f = version.replace(" ", "").lstrip("v")
    base_name = f"{entry.app_name.lower().replace(" ", "-")}-{entry.brand.lower().replace(" ", "-")}"
    return f"{base_name}-v{version_f}-{arch_f}"

def _apply_patch(entry: AppEntry, arch: str, version: str, force: bool, patcher: PatcherCLI, list_patches: str, dl_result: DownloadResult, root: bool = False) -> Path:
    auto_patches = patcher.resolve_auto_patches(list_patches)
    final_args = patcher.build_patch_args(patches=entry.patches, extra_args=entry.patcher_args, arch=arch, auto_patches=auto_patches, exclusive=entry.exclusive_patches, force=force, root=root)
    apk_name = f"{_output_base(entry, arch, version)}{'-root' if root else ''}{patcher.output_ext(dl_result.is_bundle)}"
    patched_apk = TEMP_DIR / apk_name

    pr(f"Building '{entry.table}'{' (root module)' if root else ''}")
    patcher.patch(dl_result.path, patched_apk, final_args)
    if root:
        return patched_apk
    apk_output = BUILD_DIR / apk_name
    shutil.move(patched_apk, apk_output)
    return apk_output

def _build_root_module(entry: AppEntry, arch: str, version: str, force: bool, patcher: PatcherCLI, list_patches: str, dl_result: DownloadResult, pkg_name: str) -> Path:
    if patcher.engine == "reseam" and dl_result.is_bundle:
        raise PatcherError("Reseam root modules need a full APK, but the stock download is a split bundle (.apkm)")
    patched_apk = _apply_patch(entry, arch, version, force, patcher, list_patches, dl_result, root=True)
    stock_apk: Path | None = dl_result.path
    if dl_result.is_bundle:
        wpr(f"Stock '{entry.table}' is a bundle (.apkm): the module can't install it, so '{pkg_name}' {version} must already be installed on the device")
        stock_apk = None
    try:
        out_zip = BUILD_DIR / f"{_output_base(entry, arch, version)}-module.zip"
        return build_module(patched_apk, stock_apk, out_zip, pkg_name=pkg_name, version=version, app_name=entry.app_name, brand=entry.brand)
    finally:
        patched_apk.unlink(missing_ok=True)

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

    # APK and module builds are independent: one failing must not drop the other
    lines: list[str] = []
    if entry.build_mode in ("apk", "both"):
        try:
            apk_output = _apply_patch(entry, arch, version, force, patcher, list_patches, dl_result)
            pr(f"Built {label}: '{apk_output}'")
            lines.append(f"- 🟢 » {label}: {_release_link(apk_output.name, version)}")
        except (PatcherError, OSError) as exc:
            if not is_interrupted():
                epr(f"Building '{label}' failed! {exc}")

    if entry.build_mode in ("module", "both"):
        try:
            zip_output = _build_root_module(entry, arch, version, force, patcher, list_patches, dl_result, pkg_name)
            pr(f"Built {label} root module: '{zip_output}'")
            lines.append(f"- 🟢 » {label} (root module): {_release_link(zip_output.name, version)}")
        except (PatcherError, OSError, ValueError) as exc:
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