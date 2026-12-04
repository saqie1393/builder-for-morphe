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

import os  # noqa: I001
import re
import shutil
import signal
import subprocess
import sys
from copy import replace
from pathlib import Path

from src.core.builder import run_build
from src.core.config import BUILD_DIR, CONFIG_PATH, TEMP_DIR, VALID_ARCHES, VARIANTS, AppEntry, load_toml, parse_app_entries, parse_config, variant_build_mode
from src.core.logger import abort, epr, mark_interrupted, pr
from src.core.network import NetworkManager

_shutting_down = False


def _load_dotenv(path: Path = Path(".env")) -> None:
    if not path.is_file():
        return

    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue

        key, _, value = line.partition("=")
        key = key.strip()
        if key and key not in os.environ:
            os.environ[key] = value.strip().strip('"\'')

def _require_java(min_version: int = 21) -> None:
    if not shutil.which("java"):
        abort(f"Java not found. Please install Java {min_version} or higher")

    result = subprocess.run(["java", "-version"], capture_output=True, text=True)
    match = re.search(r'version "(\d+)', result.stderr)
    if not match:
        abort("Could not determine Java version")
    assert match

    version = int(match.group(1))
    if version < min_version:
        abort(f"Java {version} found, but Java {min_version}+ is required")

def _build(target_app: str | None = None, arch_override: str | None = None, variant: str | None = None) -> int:
    _require_java()
    data = load_toml(CONFIG_PATH)
    main_cfg = parse_config(data)
    pr(f"Loaded config '{CONFIG_PATH}'")
    entries: list[AppEntry] = [e for e in parse_app_entries(data, main_cfg) if e.enabled and (not target_app or e.table == target_app)]
    if target_app and not entries:
        abort(f"App '{target_app}' not found in config")

    if arch_override:
        entries = [replace(e, arch=arch_override) for e in entries]

    if variant:
        # Build only one variant (non-root APK or root module) of each app, if the app offers it
        for e in entries:
            if variant not in e.variants:
                epr(f"'{e.table}' has no {variant} variant (build-mode = \"{e.build_mode}\"), skipping it")
        entries = [replace(e, build_mode=variant_build_mode(variant)) for e in entries if variant in e.variants]
        if not entries:
            abort(f"No app to build as {variant}")

    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    for cl in TEMP_DIR.glob("*/changelog.md"):
        cl.write_text("", encoding="utf-8")

    Path("build.md").write_text("", encoding="utf-8")
    with NetworkManager() as net:
        success = run_build(entries, main_cfg, net)
    return 0 if success else 1

def _clear() -> int:
    cleaned = False
    for directory in (TEMP_DIR, BUILD_DIR):
        if directory.exists():
            shutil.rmtree(directory)
            cleaned = True

    if (build_md := Path("build.md")).exists():
        build_md.unlink()
        cleaned = True

    pr("Cleaned successfully" if cleaned else "Already clean")
    return 0

def _reseam_keygen() -> int:
    from src.core.reseam import RESEAM_KEYSTORE, generate_reseam_keystore
    try:
        password = generate_reseam_keystore()
    except (FileExistsError, Exception) as exc:
        abort(str(exc))
    pr(f"Created '{RESEAM_KEYSTORE}' (ECDSA P-256) for Reseam builds. It is in .gitignore: keep it private and backed up")
    pr("For GitHub Actions add these repository secrets (Settings > Secrets and variables > Actions):")
    pr(f"  RESEAM_KEYSTORE_BASE64 = output of: base64 -w 0 {RESEAM_KEYSTORE}")
    pr("  RESEAM_KEYSTORE_PASS   = the password below")
    print(password)
    return 0

def _sigint_handler(sig: int, frame: object) -> None:
    global _shutting_down
    if _shutting_down:
        return

    _shutting_down = True
    mark_interrupted()
    epr("Interrupted by user")
    for tmp in TEMP_DIR.rglob("tmp*"):
        shutil.rmtree(tmp, ignore_errors=True)
    for ks in (*TEMP_DIR.glob("*.keystore"), *TEMP_DIR.glob("reseam-signing-*.p12")):
        ks.unlink(missing_ok=True)
    os._exit(130)

def main() -> None:
    signal.signal(signal.SIGINT, _sigint_handler)
    _load_dotenv()
    args = sys.argv[1:]
    variant: str | None = None
    if "--variant" in args:
        i = args.index("--variant")
        if i + 1 >= len(args) or args[i + 1] not in (*VARIANTS, "both"):
            abort(f"--variant needs one of: {', '.join(VARIANTS)}, both")
        variant = None if args[i + 1] == "both" else args[i + 1]
        del args[i:i + 2]
    if variant and len(args) == 0:
        sys.exit(_build(variant=variant))
    match args:
        case []:
            sys.exit(_build())
        case ["clear"]:
            sys.exit(_clear())
        case ["reseam-keygen"]:
            sys.exit(_reseam_keygen())
        case [target, *rest] if not rest or rest[0] in VALID_ARCHES:
            sys.exit(_build(target_app=target, arch_override=rest[0] if rest else None, variant=variant))
        case [_, arch]:
            abort(f"Unknown arch '{arch}'. Valid: {', '.join(sorted(VALID_ARCHES))}")
        case _:
            epr(f"Unknown command: {' '.join(sys.argv[1:])}")
            abort("Usage: main.py [target] [arch] [--variant nonroot|root|both] | clear | reseam-keygen")

if __name__ == "__main__":
    main()