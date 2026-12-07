# ---------------------------------------------------------
# Root (Magisk / KernelSU / APatch) module packaging.
# Added to builder-for-morphe as a modification of uni-apks (GNU GPLv3).
# See the AUTHORS file in the root directory for details.
# ---------------------------------------------------------

import os
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path

_UPDATE_BINARY = """#!/sbin/sh
umask 022
ui_print() { echo "$1"; }
require_new_magisk() {
  ui_print "*******************************"
  ui_print " Please install Magisk v20.4+! "
  ui_print "*******************************"
  exit 1
}
OUTFD=$2
ZIPFILE=$3
mount /data 2>/dev/null
[ -f /data/adb/magisk/util_functions.sh ] || require_new_magisk
. /data/adb/magisk/util_functions.sh
[ "$MAGISK_VER_CODE" -lt 20400 ] && require_new_magisk
install_module
exit 0
"""

# Shared helpers, prepended to every script below.
_COMMON = """PKG_NAME=__PKG__
PKG_VER='__VER__'
# full = the app must be installed from one full APK; split = the module carries the original split APKs
# (ABI_SPLIT set: the native libraries are in that split, and the patched APK has none)
STOCK_MODE=__MODE__
ABI_SPLIT=__ABI_SPLIT__

get_base_path() {
  pm path "$PKG_NAME" 2>/dev/null | grep -m1 'base\\.apk' | sed 's/^package://'
}

# Number of APKs the app is installed from: more than 1 = split install (Play Store)
count_apks() {
  pm path "$PKG_NAME" 2>/dev/null | grep -c '^package:'
}

# The installed app has the split with the native libraries for this module's CPU type
has_abi_split() {
  [ -z "$ABI_SPLIT" ] && return 0
  pm path "$PKG_NAME" 2>/dev/null | grep -q "/$ABI_SPLIT\\$"
}

# Whether the patched APK can be mounted over the installed app as it is now
install_ok() {
  if [ "$STOCK_MODE" = split ]; then
    # With ABI_SPLIT the patched APK has no native libraries: the installed app must have that split.
    # Without it the patched APK carries the libraries, so any install of the right version will do.
    has_abi_split
  else
    [ "$(count_apks)" -eq 1 ]
  fi
}

get_installed_ver() {
  dumpsys package "$PKG_NAME" 2>/dev/null | grep -m1 'versionName=' | sed 's/.*versionName=//'
}

unmount_all() {
  grep "$PKG_NAME" /proc/mounts | grep 'base\\.apk' | while read -r _ mp _; do
    umount -l "$mp" 2>/dev/null
  done
}
"""

_CUSTOMIZE = """# Installer script (Magisk / KernelSU / APatch)
__COMMON__
ui_print "- Package: $PKG_NAME"
ui_print "- Patched version: $PKG_VER"

unmount_all
INS_VER=$(get_installed_ver)
APK_COUNT=$(count_apks)

# Installs the original app this module carries (same developer signature as the installed app: data is kept).
#  full:  one full stock APK (stock.apk). A Play Store split install is replaced by it.
#  split: the original Google-signed split APKs for this CPU type (stock/*.apk), installed in one session.
#         The patched APK has no native libraries: the app loads them from the installed CPU split.
install_stock() {
  TMP_DIR=/data/local/tmp/morphe-stock-$$
  rm -rf "$TMP_DIR"
  mkdir -p "$TMP_DIR"
  if [ "$STOCK_MODE" = split ]; then
    cp -f "$MODPATH"/stock/*.apk "$TMP_DIR"/ || return 1
  else
    cp -f "$MODPATH/stock.apk" "$TMP_DIR/base.apk" || return 1
  fi
  chmod 755 "$TMP_DIR"
  chmod 644 "$TMP_DIR"/*.apk
  for FLAGS in "-r -d -g -i com.android.vending" "-r -d"; do
    # shellcheck disable=SC2086
    if ! SES=$(pm install-create --user 0 $FLAGS 2>&1); then
      OUT="$SES"
      continue
    fi
    SES=${SES#*[}
    SES=${SES%]*}
    WRITE_OK=true
    for APK in "$TMP_DIR"/*.apk; do
      if ! OUT=$(pm install-write -S "$(stat -c %s "$APK")" "$SES" "$(basename "$APK")" "$APK" 2>&1); then
        WRITE_OK=false
        break
      fi
    done
    if [ "$WRITE_OK" = true ] && OUT=$(pm install-commit "$SES" 2>&1); then
      rm -rf "$TMP_DIR"
      return 0
    fi
    pm install-abandon "$SES" >/dev/null 2>&1
  done
  rm -rf "$TMP_DIR"
  return 1
}

if [ "$INS_VER" != "$PKG_VER" ] || ! install_ok; then
  if [ -f "$MODPATH/stock.apk" ] || [ -f "$MODPATH/stock/base.apk" ]; then
    ui_print "- Installed: ${INS_VER:-none} (${APK_COUNT:-0} APK files), installing stock $PKG_VER ($STOCK_MODE)"
    if ! install_stock; then
      ui_print "! $OUT"
      abort "! Could not install stock $PKG_NAME $PKG_VER. Uninstall updates of the app and flash again."
    fi
    INS_VER=$(get_installed_ver)
  else
    abort "! $PKG_NAME $PKG_VER must be installed first (found: ${INS_VER:-not installed})"
  fi
fi

if [ "$INS_VER" != "$PKG_VER" ]; then
  abort "! Version mismatch after install (installed: ${INS_VER:-none}, needed: $PKG_VER)"
fi
if ! install_ok; then
  if [ "$STOCK_MODE" = split ]; then
    abort "! $PKG_NAME is not installed from the split APKs for this CPU type ($ABI_SPLIT), the patched APK can't be mounted"
  else
    abort "! $PKG_NAME is still a split install, the patched APK can't be mounted over it"
  fi
fi

BASEPATH=$(get_base_path)
[ -z "$BASEPATH" ] && abort "! Could not find install path of $PKG_NAME"

# Split mode: also put the native libraries in the app's lib folder, in case the ROM looks for them there
if [ "$STOCK_MODE" = split ] && [ -f "$MODPATH/stock/$ABI_SPLIT" ]; then
  LIBDIR="${BASEPATH%/*}/lib/__LIBDIR__"
  if [ -z "$(ls -A "$LIBDIR" 2>/dev/null)" ]; then
    mkdir -p "$LIBDIR"
    if unzip -o -j "$MODPATH/stock/$ABI_SPLIT" "lib/__ABI__/*" -d "$LIBDIR" >/dev/null 2>&1; then
      set_perm_recursive "${BASEPATH%/*}/lib" 1000 1000 755 755 u:object_r:apk_data_file:s0
    fi
  fi
fi
rm -rf "$MODPATH/stock" "$MODPATH/stock.apk"

set_perm "$MODPATH/base.apk" 1000 1000 644 u:object_r:apk_data_file:s0
ui_print "- Mounting patched APK over $BASEPATH"
if mount -o bind "$MODPATH/base.apk" "$BASEPATH"; then
  am force-stop "$PKG_NAME"
  ui_print "- Done. Disable auto-updates for this app in the Play Store!"
else
  ui_print "! Mount failed now, it will be retried on next boot"
fi
"""

_SERVICE = """#!/system/bin/sh
MODDIR=${0%/*}
__COMMON__
set_desc() { sed -i "s|^description=.*|description=$1|" "$MODDIR/module.prop"; }

until [ "$(getprop sys.boot_completed)" = 1 ]; do sleep 1; done

i=0
BASEPATH=""
while [ $i -lt 60 ]; do
  BASEPATH=$(get_base_path)
  [ -n "$BASEPATH" ] && break
  sleep 2
  i=$((i + 1))
done

if [ -z "$BASEPATH" ]; then
  set_desc "❌ Not mounted: $PKG_NAME is not installed"
  exit 0
fi

INS_VER=$(get_installed_ver)
if [ "$INS_VER" != "$PKG_VER" ]; then
  set_desc "❌ Not mounted: installed $PKG_NAME is $INS_VER, module needs $PKG_VER. Flash the module again"
  exit 0
fi
if ! install_ok; then
  if [ "$STOCK_MODE" = split ]; then
    set_desc "❌ Not mounted: $PKG_NAME was reinstalled without its $ABI_SPLIT split. Flash the module again"
  else
    set_desc "❌ Not mounted: $PKG_NAME was reinstalled as a split app (Play Store?). Flash the module again"
  fi
  exit 0
fi

unmount_all
chcon u:object_r:apk_data_file:s0 "$MODDIR/base.apk"
if mount -o bind "$MODDIR/base.apk" "$BASEPATH"; then
  am force-stop "$PKG_NAME"
  set_desc "✅ Mounted patched $PKG_NAME $PKG_VER"
else
  set_desc "❌ Mount failed for $PKG_NAME"
fi
"""

_UNINSTALL = """#!/system/bin/sh
__COMMON__
unmount_all
am force-stop "$PKG_NAME"
"""


# Android's name for the native library folder of each CPU type (/data/app/.../lib/<name>)
_LIB_DIRS = {"arm64-v8a": "arm64", "armeabi-v7a": "arm", "x86": "x86", "x86_64": "x86_64"}

def abi_split_name(arch: str) -> str:
    """File name of the split APK that holds the native libraries of one CPU type, e.g. split_config.arm64_v8a.apk."""
    return f"split_config.{arch.replace('-', '_')}.apk"

def _render(template: str, pkg_name: str, version: str, stock_mode: str = "full", arch: str = "", abi_split: str = "") -> str:
    common = (_COMMON.replace("__PKG__", pkg_name).replace("__VER__", version.replace("'", ""))
              .replace("__MODE__", stock_mode).replace("__ABI_SPLIT__", abi_split))
    return (template.replace("__COMMON__", common)
            .replace("__LIBDIR__", _LIB_DIRS.get(arch, arch)).replace("__ABI__", arch))

def module_id(pkg_name: str) -> str:
    # One module id per package: flashing another brand's module for the same app replaces the old one,
    # since only one patched APK can be mounted over the stock app at a time.
    return "morphe_" + re.sub(r"[^a-zA-Z0-9_]", "_", pkg_name)

def build_module(patched_apk: Path, out_zip: Path, *, stock_apk: Path | None = None, stock_splits: list[Path] | None = None,
                 arch: str = "", pkg_name: str, version: str, app_name: str, brand: str) -> Path:
    """
    Root module zip. The original app goes in as either one full APK (stock_apk) or as the original
    split APKs of one CPU type (stock_splits, which must hold base.apk and the CPU split for arch).
    """
    if not re.fullmatch(r"[a-zA-Z0-9._]+", pkg_name):
        raise ValueError(f"Invalid package name {pkg_name!r}")
    if (stock_apk is None) == (stock_splits is None):
        raise ValueError("Give either a full stock APK or the stock split APKs")
    if stock_apk is not None and stock_apk.suffix != ".apk":
        raise ValueError(f"Root modules need a full stock APK, got '{stock_apk.name}'")
    abi_split = ""
    if stock_splits is not None:
        names = {p.name for p in stock_splits}
        if "base.apk" not in names:
            raise ValueError(f"The stock splits need base.apk, got: {', '.join(sorted(names))}")
        # Without a CPU split the libraries are in base.apk, and the patched APK carries them too
        abi_split = abi_split_name(arch) if abi_split_name(arch) in names else ""
    stock_mode = "split" if stock_splits is not None else "full"

    version_code = int(datetime.now(UTC).strftime("%Y%m%d%H"))
    author = (os.getenv("GITHUB_REPOSITORY") or "builder-for-morphe").split("/")[0]
    prop = "\n".join([
        f"id={module_id(pkg_name)}",
        f"name={app_name} {brand} (root)",
        f"version={version}",
        f"versionCode={version_code}",
        f"author={author}",
        f"description=Mounts patched {app_name} ({brand}) over the stock {pkg_name} {version}",
        "",
    ])

    tmp_zip = out_zip.with_name(f"tmp.{out_zip.name}")
    tmp_zip.unlink(missing_ok=True)
    # Everything is deflated: APKs keep native libraries and resources uncompressed, so this saves a lot
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        def add_text(name: str, text: str, mode: int = 0o644) -> None:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100000 | mode) << 16
            zf.writestr(info, text.replace("\r\n", "\n"))

        def render(template: str) -> str:
            return _render(template, pkg_name, version, stock_mode, arch, abi_split)

        add_text("META-INF/com/google/android/update-binary", _UPDATE_BINARY, 0o755)
        add_text("META-INF/com/google/android/updater-script", "#MAGISK\n")
        add_text("module.prop", prop)
        add_text("customize.sh", render(_CUSTOMIZE), 0o755)
        add_text("service.sh", render(_SERVICE), 0o755)
        add_text("uninstall.sh", render(_UNINSTALL), 0o755)
        zf.write(patched_apk, "base.apk")
        if stock_apk is not None:
            zf.write(stock_apk, "stock.apk")
        else:
            for split in sorted(stock_splits or []):
                zf.write(split, f"stock/{split.name}")
    tmp_zip.replace(out_zip)
    return out_zip
