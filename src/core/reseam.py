# ---------------------------------------------------------
# Reseam patcher support (https://reseam.app, https://github.com/reseam/reseam).
# Added to builder-for-morphe as a modification of uni-apks (GNU GPLv3).
# The Reseam CLI itself is a separate program (AGPL-3.0-or-later) that is downloaded
# unmodified from its official GitHub releases and run as an external command.
# See the AUTHORS file in the root directory for details.
#
# CLI reference (crates/cli/docs in the Reseam repository):
#   reseam patch <APK> --bundle <b.reseam> --trust <signer hex> [--preset recommended|all|none]
#                [--enable P] [--disable P] [--option P.KEY=VALUE] [--ignore-versions]
#                [--abi ABI] [--mount] [--keystore k.p12] --output out.apk
#   reseam bundle list <b.reseam> --trust <hex> --json
# ---------------------------------------------------------

import base64
import binascii
import json
import os
import re
import secrets
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from src.core.config import TEMP_DIR, PatchSpec
from src.core.logger import pr, wpr
from src.core.patcher import PatcherCLI, PatcherError
from src.core.prebuilts import PatchBundle, ver_key

# ABIs in the order a phone of that kind lists them (see 'reseam patch --abi')
_ABIS: dict[str, tuple[str, ...]] = {
    "arm64-v8a": ("arm64-v8a",),
    "armeabi-v7a": ("armeabi-v7a", "armeabi"),
    "x86_64": ("x86_64",),
    "x86": ("x86",),
}
_DEFAULT_JVM_HEAP = "2g"  # Reseam's own default is 256m, small for apps like YouTube
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
# Last line of every 'reseam patch' run, e.g. "patch run finished applied=42 dependencies=44 skipped=0 unmountable=3 failed=0"
_RUN_STATS_RE = re.compile(r"patch run finished((?:\s+\w+=\d+)+)")


class MountUnsupportedError(PatcherError):
    """A mount (root) build would not contain the patches: the app can't be a root module with this bundle."""

def parse_run_stats(output: str) -> dict[str, int]:
    stats: dict[str, int] = {}
    if matches := _RUN_STATS_RE.findall(_ANSI_RE.sub("", output)):
        for kv in matches[-1].split():
            k, _, v = kv.partition("=")
            stats[k] = int(v)
    return stats


@dataclass(frozen=True, slots=True)
class ReseamSigning:
    keystore: Path
    password: str
    temporary: bool = False  # decoded from a secret: delete after the build

RESEAM_KEYSTORE: Path = Path("reseam.p12")

def prepare_reseam_signing() -> ReseamSigning | None:
    """
    Reseam signs only with ECDSA P-256 keys (APK Signature Scheme v2, see crates/sign in the
    Reseam repository), so the RSA key of the Morphe builds can't be reused. Reseam builds use
    their own PKCS#12 keystore: the RESEAM_KEYSTORE_BASE64 secret, else 'reseam.p12'.
    Its password comes from RESEAM_KEYSTORE_PASS and is only passed to the CLI through the env.
    """
    password = os.getenv("RESEAM_KEYSTORE_PASS", "")
    if ks_b64 := os.getenv("RESEAM_KEYSTORE_BASE64", "").strip():
        dest = TEMP_DIR / f"reseam-signing-{secrets.token_hex(6)}.p12"
        try:
            dest.write_bytes(base64.b64decode(ks_b64, validate=True))
        except (ValueError, binascii.Error):
            wpr("RESEAM_KEYSTORE_BASE64 is not valid base64, ignoring it")
        else:
            return ReseamSigning(keystore=dest, password=password, temporary=True)
    if RESEAM_KEYSTORE.is_file():
        return ReseamSigning(keystore=RESEAM_KEYSTORE, password=password)
    wpr("No Reseam keystore (RESEAM_KEYSTORE_BASE64 secret or reseam.p12): Reseam builds get a NEW signing key every run, "
        "so they can't be installed over each other. Create one with the 'Setup signing key' workflow, "
        "or locally with 'uv run main.py reseam-keygen'")
    return None

def generate_reseam_keystore(dest: Path = RESEAM_KEYSTORE) -> str:
    """Creates an ECDSA P-256 PKCS#12 keystore for Reseam with keytool and returns its random password."""
    if dest.exists():
        raise FileExistsError(f"'{dest}' already exists, not overwriting it")
    password = secrets.token_urlsafe(18)
    cmd = ["keytool", "-genkeypair", "-alias", "reseam", "-keyalg", "EC", "-groupname", "secp256r1",
           "-sigalg", "SHA256withECDSA", "-validity", "36500", "-dname", "CN=builder-for-morphe",
           "-storetype", "PKCS12", "-keystore", str(dest), "-storepass:env", "RSM_PASS", "-keypass:env", "RSM_PASS"]
    result = subprocess.run(cmd, capture_output=True, text=True, env=os.environ | {"RSM_PASS": password}, timeout=60, check=False)
    if result.returncode != 0:
        dest.unlink(missing_ok=True)
        raise PatcherError(f"keytool failed: {result.stderr.strip()}")
    return password

def translate_patcher_args(args: list[str]) -> list[str]:
    """
    Morphe-style patcher-args to Reseam flags, so one config works with both engines:
      -e NAME / --enable NAME   -> --enable NAME
      -d NAME / --disable NAME  -> --disable NAME
      -OKEY=VALUE (after -e P)  -> --option P.KEY=VALUE
      --exclusive               -> --preset none
      -f / --force              -> --ignore-versions
    Anything else (e.g. native Reseam flags like --option, --preset, --leave-out-failed) is passed through.
    """
    out: list[str] = []
    current: str | None = None
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if a in ("-e", "--enable", "-d", "--disable") and nxt is not None:
            enable = a in ("-e", "--enable")
            out += ["--enable" if enable else "--disable", nxt]
            current = nxt if enable else None
            i += 2
            continue
        if a.startswith("-O") and not a.startswith("--"):
            kv = a[2:]
            if not kv and nxt is not None:
                kv, i = nxt, i + 1
            if current is None:
                raise PatcherError(f"Patch option '{a}' must follow '-e <patch name>' for Reseam builds")
            out += ["--option", f"{current}.{kv}"]
        elif a == "--exclusive":
            out += ["--preset", "none"]
        elif a in ("-f", "--force"):
            out.append("--ignore-versions")
        else:
            out.append(a)
        i += 1
    return out


class ReseamPatcher(PatcherCLI):
    """Same interface as the Morphe PatcherCLI, backed by the Reseam CLI."""

    engine = "reseam"

    def __init__(self, reseam_bin: Path, bundles: dict[tuple[str, str], PatchBundle], apksigner: Path, signing: ReseamSigning | None = None, sig_file: Path = Path("sig.txt")) -> None:
        super().__init__(reseam_bin, {k: b.path for k, b in bundles.items()}, apksigner, ks_path=None, sig_file=sig_file)
        self.reseam_bin = reseam_bin
        self.bundles = bundles
        self.signing = signing
        self._listing: list[dict[str, Any]] | None = None

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.setdefault("RESEAM_JVM_HEAP", _DEFAULT_JVM_HEAP)
        if self.signing:
            env["RESEAM_KEYSTORE_PASSWORD"] = self.signing.password
        return env

    def _run(self, *args: str | Path, timeout: int = 120) -> str:
        try:
            result = subprocess.run([str(self.reseam_bin), *(str(a) for a in args)], capture_output=True, text=True, env=self._env(), timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            raise PatcherError(f"Reseam CLI timed out after {timeout}s") from None
        combined = (result.stdout or "") + (result.stderr or "")
        if result.returncode != 0:
            raise PatcherError(combined.strip() or f"Reseam CLI exited with code {result.returncode}")
        return result.stdout or ""

    def _run_streaming(self, *args: str | Path, timeout: int) -> str:
        """Runs the CLI showing its log live, and returns that log."""
        lines: list[str] = []
        with subprocess.Popen([str(self.reseam_bin), *(str(a) for a in args)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace", env=self._env()) as proc:
            assert proc.stdout is not None
            for line in proc.stdout:
                sys.stdout.write(line)
                lines.append(line)
            try:
                code = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise PatcherError(f"Reseam CLI timed out after {timeout}s") from None
        output = "".join(lines)
        if code != 0:
            tail = "".join(lines[-30:]).strip()
            raise PatcherError(tail or f"Reseam CLI exited with code {code}")
        return output

    def _all_patches(self) -> list[dict[str, Any]]:
        if self._listing is None:
            listing: list[dict[str, Any]] = []
            for b in {b.path: b for b in self.bundles.values()}.values():
                data = json.loads(self._run("bundle", "list", b.path, "--trust", b.trust, "--json"))
                for bundle_info in cast(list[dict[str, Any]], data.get("bundles", [])):
                    if problem := bundle_info.get("problem"):
                        raise PatcherError(f"Reseam bundle '{b.path.name}' problem: {problem}")
                listing.extend(cast(list[dict[str, Any]], data.get("patches", [])))
            self._listing = listing
        return self._listing

    def list_patches(self, pkg_name: str, experimental: bool = False) -> str:
        return json.dumps(self._all_patches())

    def list_versions(self, pkg_name: str, experimental: bool = False) -> str:
        return ""

    @staticmethod
    def _versions_for(patch: dict[str, Any], pkg_name: str) -> list[str] | None:
        """Versions the patch supports for 'pkg_name', [] for any version, None if not made for it."""
        compat = cast(dict[str, Any], patch.get("compatibility") or {})
        if compat.get("kind") != "packages":
            return None
        for p in cast(list[dict[str, Any]], compat.get("packages", [])):
            if p.get("package") == pkg_name:
                return [str(v) for v in cast(list[object], p.get("versions") or [])]
        return None

    def get_last_supported_version(self, list_patches_output: str, pkg_name: str, patches: dict[str, PatchSpec], arch: str = "arm64-v8a", experimental: bool = False) -> tuple[str, str | None] | None:
        all_patches = cast(list[dict[str, Any]], json.loads(list_patches_output))
        for_app = [(p, v) for p in all_patches if (v := self._versions_for(p, pkg_name)) is not None]
        if not for_app:
            if all_patches:
                return None
            raise PatcherError(f"No patches found for '{pkg_name}'")

        included = {n for spec in patches.values() for n in spec["include"]}
        excluded = {n for spec in patches.values() for n in spec["exclude"]}
        selected = [v for p, v in for_app if (p.get("name") in included or (not included and p.get("enabled_by_default"))) and p.get("name") not in excluded]
        counts = Counter(ver for versions in (selected or [v for _, v in for_app]) for ver in versions)
        if not counts:
            return None
        # Like Morphe's "most common compatible version": most patches first, then newest
        best = max(counts, key=lambda ver: (counts[ver], ver_key(ver)))
        return best, None

    def resolve_auto_patches(self, list_patches_output: str) -> tuple[str, str]:
        # Reseam's 'recommended' preset already enables GmsCore support and friends;
        # root builds use --mount, which leaves manifest-editing patches out by itself.
        return "", ""

    def output_ext(self, is_bundle: bool) -> str:
        # Split input (APKM) gives split output: one installable .apks file
        return ".apks" if is_bundle else ".apk"

    def build_patch_args(self, patches: dict[str, PatchSpec], extra_args: list[str], arch: str, auto_patches: tuple[str, str], exclusive: bool = False, force: bool = False, root: bool = False, enable_auto: bool = True) -> list[str]:
        args: list[str] = []
        seen: set[Path] = set()
        for src, spec in patches.items():
            bundle = self.bundles[(src, spec["version"])]
            if bundle.path not in seen:
                seen.add(bundle.path)
                args += ["--bundle", str(bundle.path), "--trust", bundle.trust]
        if exclusive:
            args += ["--preset", "none"]
        if force:
            args.append("--ignore-versions")
        for spec in patches.values():
            for p in spec["include"]:
                args += ["--enable", p]
            for p in spec["exclude"]:
                args += ["--disable", p]
        args += translate_patcher_args(extra_args)
        if root:
            args.append("--mount")
        for abi in _ABIS.get(arch, ()):
            args += ["--abi", abi]
        return args

    def patch(self, stock_apk: Path, output_apk: Path, patch_args: list[str]) -> None:
        cmd: list[str | Path] = ["patch", stock_apk, *patch_args, "--output", output_apk]
        if self.signing:
            cmd += ["--keystore", self.signing.keystore]
        pr(" ".join(str(c) for c in [self.reseam_bin, *cmd]))
        try:
            output = self._run_streaming(*cmd, timeout=1800)
        except PatcherError as exc:
            output_apk.unlink(missing_ok=True)
            raise PatcherError(f"Patching '{stock_apk.name}' with Reseam failed: {exc}") from exc
        if not output_apk.exists():
            raise PatcherError(f"Reseam did not write '{output_apk.name}'")

        stats = parse_run_stats(output)
        if stats:
            pr("Reseam: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
        if "--mount" in patch_args and stats.get("applied", 1) == 0:
            # e.g. anddea v5 YouTube: its settings patch edits the manifest, so a mount build
            # leaves it out, and every other patch depends on it. The output is the stock app.
            output_apk.unlink(missing_ok=True)
            raise MountUnsupportedError(
                f"Reseam left every patch out of the mount build ({stats.get('unmountable', 0)} patch(es) edit AndroidManifest.xml "
                f"and {stats.get('skipped', 0)} depend on them), so this patch bundle can't make a working root module")
