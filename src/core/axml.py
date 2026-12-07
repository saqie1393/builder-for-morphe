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
_ANDROID_NAME_ATTR = 0x01010003  # android:name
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


def manifest_components(data: bytes) -> set[tuple[str, str]]:
    """(tag, android:name) of every component declared in a binary AndroidManifest.xml."""
    if len(data) < 8 or struct.unpack_from("<H", data, 0)[0] != _RES_XML:
        raise AxmlError("not a binary XML file")
    strings: list[str] = []
    res_map: tuple[int, ...] = ()
    components: set[tuple[str, str]] = set()
    package = ""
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
            if tag == "manifest":
                for i in range(attr_count):
                    a = ext + attr_start + i * attr_size
                    _, a_name, raw, _, _, dtype, value = struct.unpack_from("<IIIHBBI", data, a)
                    if a_name < len(strings) and strings[a_name] == "package" and raw < len(strings):
                        package = strings[raw]
            elif tag in COMPONENT_TAGS:
                for i in range(attr_count):
                    a = ext + attr_start + i * attr_size
                    _, a_name, raw, _, _, dtype, value = struct.unpack_from("<IIIHBBI", data, a)
                    is_name = (a_name < len(res_map) and res_map[a_name] == _ANDROID_NAME_ATTR) or \
                        (a_name < len(strings) and strings[a_name] == "name")
                    if not is_name:
                        continue
                    if raw != _NO_ENTRY and raw < len(strings):
                        components.add((tag, strings[raw]))
                    elif dtype == _TYPE_STRING and value < len(strings):
                        components.add((tag, strings[value]))
                    break
        pos += size
    # ".Foo" and "Foo" are relative to the manifest's package
    return {(tag, package + name if name.startswith(".") else name if "." in name else f"{package}.{name}") for tag, name in components}


def apk_components(apk: Path) -> set[tuple[str, str]]:
    with zipfile.ZipFile(apk) as zf:
        return manifest_components(zf.read("AndroidManifest.xml"))


def added_components(stock_apk: Path, patched_apk: Path) -> list[str]:
    """Components the patched APK declares that the stock APK doesn't, as 'tag name' strings."""
    added = apk_components(patched_apk) - apk_components(stock_apk)
    return [f"{tag} {name}" for tag, name in sorted(added)]
