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

import os
import re
import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast

from src.core.logger import wpr

TEMP_DIR: Path = Path("temp")
BUILD_DIR: Path = Path("build")
CONFIG_PATH: Path = Path("config.toml")
SOURCES: tuple[str, ...] = ("apkmirror", "github")
VALID_ARCHES: frozenset[str] = frozenset({"both", "all", "arm64-v8a", "armeabi-v7a", "x86_64", "x86"})
VALID_BUILD_MODES: frozenset[str] = frozenset({"apk", "module", "both"})
# Build variants: "nonroot" = installable APK (build-mode apk), "root" = Magisk/KernelSU/APatch module (build-mode module)
VARIANTS: tuple[str, ...] = ("nonroot", "root")
_VARIANTS_BY_MODE: dict[str, tuple[str, ...]] = {"apk": ("nonroot",), "module": ("root",), "both": ("nonroot", "root")}
VALID_PATCHERS: frozenset[str] = frozenset({"auto", "morphe", "reseam"})
# How a root module carries the original app: "full" = one full stock APK (patched APK keeps its native libraries),
# "split" = the original Google-signed split APKs for one CPU type (patched APK without native libraries: smaller module)
VALID_ROOT_STOCK: frozenset[str] = frozenset({"full", "split"})
_KNOWN_APP_KEYS: frozenset[str] = frozenset({
    "app-name", "brand", "arch", "dpi", "version", "patcher-args", "patches", "exclusive-patches",
    "cli-source", "cli-version", "skip-sigcheck", "enabled", "changelog-keywords", "build-mode",
    "patcher", "reseam-cli-source", "reseam-cli-version", "root-patcher-args", "root-stock", "auto-patches", "root-bridge",
    *(f"{src}-dlurl" for src in SOURCES),
})


@dataclass(slots=True, frozen=True)
class Config:
    parallel_jobs: int
    cli_version: str
    cli_source: str
    brand: str
    strict_sigcheck: bool
    build_mode: str
    patcher: str = "auto"
    reseam_cli_source: str = "github:reseam/reseam"
    reseam_cli_version: str = "latest"

class PatchSpec(TypedDict):
    version: str
    include: list[str]
    exclude: list[str]
    trust: str

@dataclass(slots=True, frozen=True)
class AppEntry:
    table: str
    app_name: str
    brand: str
    arch: str
    dpi: str
    version: str
    dl_urls: dict[str, str]
    patcher_args: list[str]
    patches: dict[str, PatchSpec]
    exclusive_patches: bool
    cli_source: str
    cli_version: str
    skip_sigcheck: bool
    enabled: bool
    changelog_keywords: list[str]
    build_mode: str = "apk"
    patcher: str = "auto"
    reseam_cli_source: str = "github:reseam/reseam"
    reseam_cli_version: str = "latest"
    # patcher-args for the root (module) variant; None = same as patcher_args
    root_patcher_args: list[str] | None = None
    root_stock: str = "full"
    # Let the builder turn on GmsCore support (non-root) and Disable Play Store updates by itself.
    # false = use the patch source's own default selection (root builds still turn GmsCore support off)
    auto_patches: bool = True
    # Root module: rewrite the app's code so that the activities, receivers and content providers
    # the patches add to the manifest work without being registered (see src/core/rootbridge.py)
    root_bridge: bool = False

    @property
    def variants(self) -> tuple[str, ...]:
        return _VARIANTS_BY_MODE[self.build_mode]

def variant_build_mode(variant: str) -> str:
    """build-mode that builds only the given variant."""
    if variant not in VARIANTS:
        raise ValueError(f"Unknown variant '{variant}'. Valid: {', '.join(VARIANTS)}")
    return "apk" if variant == "nonroot" else "module"

def _parse_root_stock(value: object, table_name: str, arch: str) -> str:
    v = str(value).strip().lower()
    if v not in VALID_ROOT_STOCK:
        raise ValueError(f"Invalid root-stock '{value}' in '{table_name}'. Valid: {', '.join(sorted(VALID_ROOT_STOCK))}")
    if v == "split" and arch == "all":
        raise ValueError(f"root-stock = \"split\" in '{table_name}' needs one CPU type in 'arch' (e.g. \"arm64-v8a\"), not \"all\"")
    return v

def load_toml(path: Path) -> dict[str, object]:
    with path.open("rb") as fp:
        return tomllib.load(fp)

def _parse_bool(d: dict[str, object], key: str, default: bool) -> bool:
    value = d.get(key, default)
    if isinstance(value, bool):
        return value

    raise ValueError(f"'{key}' must be a boolean (true/false without quotes), got {type(value).__name__}")

def _parse_build_mode(value: object, where: str) -> str:
    mode = str(value).lower()
    if mode not in VALID_BUILD_MODES:
        raise ValueError(f"Wrong build-mode '{value}' for '{where}'. Valid: {', '.join(sorted(VALID_BUILD_MODES))}")
    return mode

def _parse_patcher(value: object, where: str) -> str:
    patcher = str(value).lower()
    if patcher not in VALID_PATCHERS:
        raise ValueError(f"Wrong patcher '{value}' for '{where}'. Valid: {', '.join(sorted(VALID_PATCHERS))}")
    return patcher

def _parse_trust(value: object, where: str) -> str:
    trust = str(value or "").strip().lower()
    if trust and not re.fullmatch(r"[0-9a-f]{64}", trust):
        raise ValueError(f"'trust' for '{where}' must be a 64 character hex Reseam public key")
    return trust

def parse_config(data: dict[str, object]) -> Config:
    return Config(
        parallel_jobs=int(str(data.get("parallel-jobs", os.process_cpu_count() or 1))),
        brand=str(data.get("brand", "Morphe")),
        cli_version=str(data.get("cli-version", "latest")),
        cli_source=str(data.get("cli-source", "github:MorpheApp/morphe-desktop")),
        strict_sigcheck=_parse_bool(data, "strict-sigcheck", True),
        build_mode=_parse_build_mode(data.get("build-mode", "apk"), "global"),
        patcher=_parse_patcher(data.get("patcher", "auto"), "global"),
        reseam_cli_source=str(data.get("reseam-cli-source", "github:reseam/reseam")),
        reseam_cli_version=str(data.get("reseam-cli-version", "latest")),
    )

def parse_app_entries(data: dict[str, object], main: Config) -> list[AppEntry]:
    entries: list[AppEntry] = []
    for table_name, t in data.items():
        if not isinstance(t, dict):
            continue
        t = cast(dict[str, object], t)

        if unknown := sorted(k for k in t if k not in _KNOWN_APP_KEYS):
            wpr(f"Unknown option(s) {', '.join(repr(k) for k in unknown)} in '{table_name}' will be ignored")

        if (arch := str(t.get("arch", "all"))) not in VALID_ARCHES:
            raise ValueError(f"Wrong arch '{arch}' for '{table_name}'")

        dl_urls: dict[str, str] = {}
        for src in SOURCES:
            url = t.get(f"{src}-dlurl")
            if isinstance(url, str):
                dl_urls[src] = url.rstrip("/").removesuffix("download").rstrip("/")

        raw_patches = t.get("patches", {})
        if not isinstance(raw_patches, dict):
            raise ValueError(f"'patches' for '{table_name}' must be a TOML table")
        raw_patches_d = cast(dict[str, object], raw_patches)

        patches: dict[str, PatchSpec] = {}
        for k, v in raw_patches_d.items():
            if isinstance(v, list):
                patches[str(k)] = PatchSpec(version="latest", include=[str(p) for p in cast(list[object], v)], exclude=[], trust="")
            elif isinstance(v, dict):
                v_d = cast(dict[str, object], v)
                patches[str(k)] = PatchSpec(version=str(v_d.get("version", "latest")), include=[str(p) for p in cast(list[object], v_d.get("include", []))], exclude=[str(p) for p in cast(list[object], v_d.get("exclude", []))], trust=_parse_trust(v_d.get("trust"), f"{table_name}.patches.{k}"))

        raw_keywords = t.get("changelog-keywords")
        if raw_keywords is not None and not isinstance(raw_keywords, list):
            raise ValueError(f"'changelog-keywords' must be a list for '{table_name}'")

        keywords: list[str] = []
        for k in cast(list[object], raw_keywords or []):
            s = str(k).strip()
            if s:
                keywords.append(s.lower())

        entries.append(AppEntry(
            table=table_name,
            app_name=str(t.get("app-name", table_name.replace("-", " "))),
            brand=str(t.get("brand", main.brand)),
            arch=arch,
            dpi=str(t.get("dpi", "")),
            version=str(t.get("version", "auto")),
            dl_urls=dl_urls,
            patcher_args=shlex.split(str(t.get("patcher-args", ""))),
            patches=patches,
            exclusive_patches=_parse_bool(t, "exclusive-patches", False),
            cli_source=str(t.get("cli-source", main.cli_source)),
            cli_version=str(t.get("cli-version", main.cli_version)),
            skip_sigcheck=_parse_bool(t, "skip-sigcheck", False),
            enabled=_parse_bool(t, "enabled", True),
            changelog_keywords=keywords,
            build_mode=_parse_build_mode(t.get("build-mode", main.build_mode), table_name),
            patcher=_parse_patcher(t.get("patcher", main.patcher), table_name),
            reseam_cli_source=str(t.get("reseam-cli-source", main.reseam_cli_source)),
            reseam_cli_version=str(t.get("reseam-cli-version", main.reseam_cli_version)),
            root_patcher_args=shlex.split(str(t["root-patcher-args"])) if "root-patcher-args" in t else None,
            root_stock=_parse_root_stock(t.get("root-stock", "full"), table_name, arch),
            auto_patches=_parse_bool(t, "auto-patches", True),
            root_bridge=_parse_bool(t, "root-bridge", False),
        ))
    return entries