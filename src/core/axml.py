# ---------------------------------------------------------
# Minimal reader for Android's binary AndroidManifest.xml (AXML).
# Added to builder-for-morphe as a modification of uni-apks (GNU GPLv3).
# See the AUTHORS file in the root directory for details.
# ---------------------------------------------------------
"""
Reads the app components (activities, services, receivers, providers) declared in an APK's
binary manifest. Used to check that a root build's patches don't add components: a root module
mounts the patched APK over the installed app, and Android only registers the components of the
installed (original) manifest, so added ones would not exist on the phone.
"""

import struct
import zipfile
from pathlib import Path

_RES_STRING_POOL = 0x0001
_RES_XML = 0x0003
_RES_XML_RESOURCE_MAP = 0x0180
_RES_XML_START_ELEMENT = 0x0102
_UTF8_FLAG = 0x100
_TYPE_STRING = 0x03
_NO_ENTRY = 0xFFFFFFFF

COMPONENT_TAGS = frozenset({"activity", "activity-alias", "service", "receiver", "provider"})


class AxmlError(Exception):
    pass


def _read_strings(data: bytes, start: int) -> list[str]:
    _, header_size, _, count, _, flags, strings_start, _ = struct.unpack_from("<HHIIIIII", data, start)
    offsets = struct.unpack_from(f"<{count}I", data, start + header_size)
    base = start + strings_start
    utf8 = bool(flags & _UTF8_FLAG)
    out: list[str] = []
    for off in offsets:
        pos = base + off
        if utf8:
            # UTF-16 length, then UTF-8 byte length (each 1 or 2 bytes), then the bytes
            pos += 2 if data[pos] & 0x80 else 1
            n = data[pos]
            if n & 0x80:
                n = ((n & 0x7F) << 8) | data[pos + 1]
                pos += 2
            else:
                pos += 1
            out.append(data[pos:pos + n].decode("utf-8", errors="replace"))
        else:
            n = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, pos)[0]
                pos += 2
            out.append(data[pos:pos + n * 2].decode("utf-16-le", errors="replace"))
    return out


# android: attribute resource ids, used when a minified manifest strips the attribute names
_ATTR_IDS = {
    0x01010000: "theme", 0x01010003: "name", 0x01010006: "permission", 0x0101000E: "enabled",
    0x01010010: "exported", 0x01010011: "process", 0x01010012: "taskAffinity",
    0x01010018: "authorities", 0x0101001D: "launchMode", 0x0101001E: "screenOrientation",
    0x0101001F: "configChanges", 0x01010202: "targetActivity", 0x0101057A: "appComponentFactory",
}
_TYPE_INT_BOOLEAN = 0x12


def manifest_elements(data: bytes) -> list[tuple[str, dict[str, str | int]]]:
    """Every start element of a binary AndroidManifest.xml, in order, as (tag, {attr: value}).

    String values come back as str; numbers, booleans (0 or 1) and resource references as int.
    """
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != _RES_XML:
        raise AxmlError("not a binary XML file")
    strings: list[str] = []
    res_map: tuple[int, ...] = ()
    out: list[tuple[str, dict[str, str | int]]] = []
    pos = struct.unpack_from("<H", data, 2)[0]
    while pos + 8 <= len(data):
        ctype, header_size, size = struct.unpack_from("<HHI", data, pos)
        if size < 8:
            raise AxmlError("broken chunk")
        if ctype == _RES_STRING_POOL:
            strings = _read_strings(data, pos)
        elif ctype == _RES_XML_RESOURCE_MAP:
            res_map = struct.unpack_from(f"<{(size - header_size) // 4}I", data, pos + header_size)
        elif ctype == _RES_XML_START_ELEMENT:
            ext = pos + header_size
            _, name_idx, attr_start, attr_size, attr_count = struct.unpack_from("<IIHHH", data, ext)
            tag = strings[name_idx] if name_idx < len(strings) else ""
            attrs: dict[str, str | int] = {}
            for i in range(attr_count):
                a = ext + attr_start + i * attr_size
                _, a_name, raw, _, _, dtype, value = struct.unpack_from("<IIIHBBI", data, a)
                key = _ATTR_IDS.get(res_map[a_name]) if a_name < len(res_map) else None
                if key is None:
                    key = strings[a_name] if a_name < len(strings) else ""
                if raw != _NO_ENTRY and raw < len(strings):
                    attrs[key] = strings[raw]
                elif dtype == _TYPE_STRING and value < len(strings):
                    attrs[key] = strings[value]
                elif dtype == _TYPE_INT_BOOLEAN:
                    attrs[key] = 1 if value else 0
                else:
                    attrs[key] = value
            out.append((tag, attrs))
        pos += size
    return out


def full_class_name(package: str, name: str) -> str:
    """'.Foo' and 'Foo' are relative to the manifest's package."""
    if name.startswith("."):
        return package + name
    return name if "." in name else f"{package}.{name}"


def manifest_components(data: bytes) -> set[tuple[str, str]]:
    """(tag, android:name) of every component declared in a binary AndroidManifest.xml."""
    elements = manifest_elements(data)
    package = next((str(a.get("package", "")) for t, a in elements if t == "manifest"), "")
    return {(tag, full_class_name(package, str(a["name"]))) for tag, a in elements
            if tag in COMPONENT_TAGS and isinstance(a.get("name"), str)}


def apk_components(apk: Path) -> set[tuple[str, str]]:
    with zipfile.ZipFile(apk) as zf:
        return manifest_components(zf.read("AndroidManifest.xml"))


def added_components(stock_apk: Path, patched_apk: Path) -> list[str]:
    """Components the patched APK declares that the stock APK doesn't, as 'tag name' strings."""
    added = apk_components(patched_apk) - apk_components(stock_apk)
    return [f"{tag} {name}" for tag, name in sorted(added)]
