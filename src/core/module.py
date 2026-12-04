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

get_base_path() {
  pm path "$PKG_NAME" 2>/dev/null | grep -m1 'base\\.apk' | sed 's/^package://'
}

# Number of APKs the app is installed from: more than 1 = split install (Play Store)
count_apks() {
  pm path "$PKG_NAME" 2>/dev/null | grep -c '^package:'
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

# The patched APK is a full APK: it can only replace the app when the app is installed from
# one full APK too. A Play Store install is split (base + config APKs), so it is replaced by
# the stock full APK this module carries (same developer signature, data is kept).
if [ "$INS_VER" != "$PKG_VER" ] || [ "${APK_COUNT:-0}" -gt 1 ]; then
  if [ -f "$MODPATH/stock.apk" ]; then
    ui_print "- Installed: ${INS_VER:-none} (${APK_COUNT:-0} APK files), installing stock $PKG_VER (1 full APK)"
    TMP_APK=/data/local/tmp/morphe-stock-$$.apk
    cp -f "$MODPATH/stock.apk" "$TMP_APK"
    chmod 644 "$TMP_APK"
    if ! OUT=$(pm install -r -d -g --user 0 "$TMP_APK" 2>&1); then
      if ! OUT=$(pm install -r -d "$TMP_APK" 2>&1); then
        rm -f "$TMP_APK"
        ui_print "! $OUT"
        abort "! Could not install stock $PKG_NAME $PKG_VER. Uninstall updates of the app and flash again."
      fi
    fi
    rm -f "$TMP_APK"
    INS_VER=$(get_installed_ver)
  else
    abort "! $PKG_NAME $PKG_VER must be installed first (found: ${INS_VER:-not installed})"
  fi
fi
rm -f "$MODPATH/stock.apk"

if [ "$INS_VER" != "$PKG_VER" ]; then
  abort "! Version mismatch after install (installed: ${INS_VER:-none}, needed: $PKG_VER)"
fi
if [ "$(count_apks)" -gt 1 ]; then
  abort "! $PKG_NAME is still a split install, the patched APK can't be mounted over it"
fi

BASEPATH=$(get_base_path)
[ -z "$BASEPATH" ] && abort "! Could not find install path of $PKG_NAME"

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
if [ "$(count_apks)" -gt 1 ]; then
  set_desc "❌ Not mounted: $PKG_NAME was reinstalled as a split app (Play Store?). Flash the module again"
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


def _render(template: str, pkg_name: str, version: str) -> str:
    common = _COMMON.replace("__PKG__", pkg_name).replace("__VER__", version.replace("'", ""))
    return template.replace("__COMMON__", common)

def module_id(pkg_name: str) -> str:
    # One module id per package: flashing another brand's module for the same app replaces the old one,
    # since only one patched APK can be mounted over the stock app at a time.
    return "morphe_" + re.sub(r"[^a-zA-Z0-9_]", "_", pkg_name)

def build_module(patched_apk: Path, stock_apk: Path, out_zip: Path, *, pkg_name: str, version: str, app_name: str, brand: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9._]+", pkg_name):
        raise ValueError(f"Invalid package name {pkg_name!r}")
    if stock_apk.suffix != ".apk":
        raise ValueError(f"Root modules need a full stock APK, got '{stock_apk.name}'")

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
    with zipfile.ZipFile(tmp_zip, "w") as zf:
        def add_text(name: str, text: str, mode: int = 0o644) -> None:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o100000 | mode) << 16
            zf.writestr(info, text.replace("\r\n", "\n"))

        add_text("META-INF/com/google/android/update-binary", _UPDATE_BINARY, 0o755)
        add_text("META-INF/com/google/android/updater-script", "#MAGISK\n")
        add_text("module.prop", prop)
        add_text("customize.sh", _render(_CUSTOMIZE, pkg_name, version), 0o755)
        add_text("service.sh", _render(_SERVICE, pkg_name, version), 0o755)
        add_text("uninstall.sh", _render(_UNINSTALL, pkg_name, version), 0o755)
        # APKs are already compressed: store them as-is
        zf.write(patched_apk, "base.apk", compress_type=zipfile.ZIP_STORED)
        zf.write(stock_apk, "stock.apk", compress_type=zipfile.ZIP_STORED)
    tmp_zip.replace(out_zip)
    return out_zip
