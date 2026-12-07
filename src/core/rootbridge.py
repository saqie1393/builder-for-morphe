# ---------------------------------------------------------
# Root bridge for components added by patches.
# Added to builder-for-morphe as a modification of uni-apks (GNU GPLv3).
# See the AUTHORS file in the root directory for details.
# ---------------------------------------------------------
"""
A root module mounts the patched APK over the installed app. Android only knows the components
(activities, receivers, providers, services) of the installed app's own manifest, so the ones the
patches add don't exist on the phone: their settings screens can't open, their notification
buttons do nothing, their content providers never start.

The bridge rewrites the patched APK's code so that those components run without being registered:

* activities and receivers: every intent the app sends to an added class is pointed at an
  existing ("host") activity or receiver of the stock manifest, with a category that names the real
  class. The app's AppComponentFactory (declared in the stock manifest, its code comes from the
  mounted APK) then creates the real class in place of the host.
* content providers: the added providers of the main process are created by hand when the app
  starts, and ContentResolver.call/query calls to their authorities go to them directly.

Services, quick settings tiles, permissions and broadcasts that only Android sends (e.g. package
replaced) can't be bridged, those features still don't work on root.

The code is rewritten with smali/baksmali (BSD-3-Clause, https://github.com/JesusFreke/smali),
downloaded from Maven Central and checked against pinned SHA-256 hashes.
"""

import hashlib
import re
import shutil
import struct
import subprocess
import threading
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from src.core.axml import full_class_name, manifest_elements
from src.core.config import TEMP_DIR
from src.core.logger import pr
from src.core.network import NetworkManager

SMALI_VERSION = "2.5.2"
_MAVEN = "https://repo1.maven.org/maven2/"
_JARS: dict[str, str] = {
    "org/smali/smali/2.5.2/smali-2.5.2.jar": "136c5c4653d6531bd7b6f10f35f8691cb96432e727d30b4d5579826ee01e9419",
    "org/smali/baksmali/2.5.2/baksmali-2.5.2.jar": "1ed236266d7dc4907aade0b19a34f77efac25342b63c8ace52e579039941b389",
    "org/smali/dexlib2/2.5.2/dexlib2-2.5.2.jar": "5a5c8982d8bd7d6e3bb1a0713049e3c78b719ec32b20f6b619885cec30a0dd61",
    "org/smali/util/2.5.2/util-2.5.2.jar": "4f580a9cff3ebb83cb3fd20bec88e37e4f183796ca652732992611620282daea",
    "antlr/antlr/2.7.7/antlr-2.7.7.jar": "88fbda4b912596b9f56e8e12e580cc954bacfb51776ecfddd3e18fc1cf56dc4c",
    "org/antlr/antlr-runtime/3.5.2/antlr-runtime-3.5.2.jar": "ce3fc8ecb10f39e9a3cddcbb2ce350d272d9cd3d0b1e18e6fe73c3b9389c8734",
    "org/antlr/stringtemplate/3.2.1/stringtemplate-3.2.1.jar": "f66ce72e965e5301cb0f020e54d2ba6ad76feb91b3cbfc30dbbf00c06a6df6d7",
    "com/google/guava/guava/27.1-android/guava-27.1-android.jar": "686404f2d1d4d221911f96bd627ff60dac2226a5dfa6fb8ba517073eb97ec0ef",
    "com/google/guava/failureaccess/1.0.1/failureaccess-1.0.1.jar": "a171ee4c734dd2da837e4b16be9df4661afab72a41adaf31eb84dfdaf936ca26",
    "com/beust/jcommander/1.64/jcommander-1.64.jar": "156be736199c990321d9ff77090b199629cfc9865e2d6c13f7cd291bb1641817",
    "com/google/code/findbugs/jsr305/3.0.2/jsr305-3.0.2.jar": "766ad2a0783f2687962c8ad74ceecc38a28b9f72a2d085ee438b7813e928d0c7",
}
_jar_lock = threading.Lock()

BRIDGE_CLASS = "Lapp/morphe/rootbridge/RootBridge;"
CATEGORY_PREFIX = "app.morphe.rootbridge.target:"
_MAX_REFS = 65536  # method references one dex file can hold
# dex format version -> the lowest API level smali writes it for
_API_FOR_DEX = {"035": 23, "037": 24, "038": 26, "039": 28}

# Attributes a host may have: anything else (process, launchMode, taskAffinity, permission, ...)
# would change how the bridged activity or receiver runs
_HOST_ACTIVITY_ATTRS = frozenset({"name", "exported", "theme", "label", "icon", "roundIcon", "configChanges", "windowSoftInputMode",
                                  "hardwareAccelerated", "resizeableActivity", "excludeFromRecents", "enabled", "directBootAware",
                                  "supportsRtl", "description", "screenOrientation"})
_HOST_RECEIVER_ATTRS = frozenset({"name", "exported", "enabled", "directBootAware", "label", "icon", "description"})

# Methods whose Intent (or Intent[]) arguments start an activity, send a broadcast or wrap one in a PendingIntent
_INTENT_METHODS = frozenset({
    "startActivity", "startActivityForResult", "startActivityIfNeeded", "startActivities", "startActivityFromFragment",
    "startActivityFromChild", "startActivityAsUser", "startActivityForResultAsUser", "startActivitiesAsUser",
    "sendBroadcast", "sendOrderedBroadcast", "sendBroadcastAsUser", "sendOrderedBroadcastAsUser", "sendStickyBroadcast",
    "sendBroadcastWithMultiplePermissions", "getActivity", "getActivities", "getBroadcast", "getActivityAsUser", "getBroadcastAsUser",
})
_RESOLVER = "Landroid/content/ContentResolver;"
_RESOLVER_CALLS = {
    ("call", "Landroid/net/Uri;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;"): "callUri",
    ("call", "Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;"): "callAuthority",
    ("query", "Landroid/net/Uri;[Ljava/lang/String;Ljava/lang/String;[Ljava/lang/String;Ljava/lang/String;"): "query",
}

_INVOKE_RE = re.compile(r"^(\s*)invoke-(virtual|super|direct|static|interface)(/range)? \{([^}]*)\}, (L[^;\s]+;)->([^(\s]+)\(([^)]*)\)(\S+)\s*$")
_TYPE_RE = re.compile(r"\[*(?:[ZBSCIFJDV]|L[^;]+;)")
_METHOD_REF_RE = re.compile(r"L[^;\s]+;->[^\s(:]+\([^)]*\)\[*(?:[ZBSCIFJDV]|L[^;\s]+;)")
_CLASS_RE = re.compile(r"^\.class [^\n]*?(L[^;\s]+;)", re.M)
_METHOD_DEF_RE = re.compile(r"^\.method [^\n]*?([^\s(]+\([^)]*\)\S+)\s*$", re.M)
_SUPER_RE = re.compile(r"^\.super (L[^;\s]+;)", re.M)


class BridgeError(Exception):
    pass


@dataclass
class BridgePlan:
    package: str
    factory: str = ""  # the stock manifest's appComponentFactory (dotted)
    activities: dict[str, str] = field(default_factory=dict)  # added class -> host class
    receivers: dict[str, str] = field(default_factory=dict)
    providers: dict[str, str] = field(default_factory=dict)  # added class -> authority
    unbridged: list[str] = field(default_factory=list)  # 'tag name' of what stays without effect

    @property
    def bridged(self) -> list[str]:
        return [f"activity {n}" for n in self.activities] + [f"receiver {n}" for n in self.receivers] + [f"provider {n}" for n in self.providers]


# ---------------------------------------------------------------- plan

def _elements(apk: Path) -> list[tuple[str, dict]]:
    with zipfile.ZipFile(apk) as zf:
        return manifest_elements(zf.read("AndroidManifest.xml"))


def plan_bridge(stock_apk: Path, patched_apk: Path) -> BridgePlan:
    """Work out which added components can be bridged, and through which hosts."""
    stock, patched = _elements(stock_apk), _elements(patched_apk)
    package = next((str(a.get("package", "")) for t, a in stock if t == "manifest"), "")
    app = next((a for t, a in stock if t == "application"), {})
    plan = BridgePlan(package=package)
    factory = app.get("appComponentFactory")
    if isinstance(factory, str) and factory:
        plan.factory = full_class_name(package, factory)

    def comps(elements: list[tuple[str, dict]], tags: set[str]) -> dict[tuple[str, str], dict]:
        return {(t, full_class_name(package, a["name"])): a for t, a in elements if t in tags and isinstance(a.get("name"), str)}

    tags = {"activity", "activity-alias", "receiver", "service", "provider"}
    stock_comps, patched_comps = comps(stock, tags), comps(patched, tags)
    # stock components with an <intent-filter> (filters only appear inside components, right after their start)
    filtered: set[str] = set()
    current = ""
    for t, a in stock:
        if t in tags:
            current = full_class_name(package, str(a.get("name", "")))
        elif t == "intent-filter" and current:
            filtered.add(current)
    added = [(key, attrs) for key, attrs in patched_comps.items() if key not in stock_comps]
    stock_perms = {a.get("name") for t, a in stock if t.startswith("uses-permission")}
    perms = sorted({str(a.get("name")) for t, a in patched if t.startswith("uses-permission") and a.get("name") not in stock_perms})

    def hosts(tag: str, allowed: frozenset[str]) -> list[tuple[str, dict]]:
        return [(name, a) for (t, name), a in stock_comps.items()
                if t == tag and a.get("enabled", 1) != 0 and set(a) <= allowed]

    act_hosts, rcv_hosts = hosts("activity", _HOST_ACTIVITY_ATTRS), hosts("receiver", _HOST_RECEIVER_ATTRS)
    used: Counter[str] = Counter()

    def pick(cands: list[tuple[str, dict]], target: dict) -> str | None:
        if not cands:
            return None
        # same theme (or both the app's) first, then not exported, then unused, then the plainest
        def score(c: tuple[str, dict]) -> tuple:
            name, a = c
            # no intent filter first: newer Android may block explicit intents that don't match the target's filters
            return (name in filtered, a.get("theme") != target.get("theme"), "screenOrientation" in a,
                    a.get("exported", 0) != 0, used[name], len(a), name)
        best = min(cands, key=score)[0]
        used[best] += 1
        return best

    for (tag, name), attrs in sorted(added, key=lambda x: x[0]):
        if tag == "activity" and (host := pick(act_hosts, attrs)):
            plan.activities[name] = host
        elif tag == "receiver" and (host := pick(rcv_hosts, attrs)):
            plan.receivers[name] = host
        elif tag == "provider" and "process" not in attrs and isinstance(attrs.get("authorities"), str):
            plan.providers[name] = attrs["authorities"].split(";")[0]
        elif tag != "activity-alias":  # launcher icon aliases: the stock icons stay
            plan.unbridged.append(f"{tag} {name}")
    plan.unbridged += [f"permission {p}" for p in perms]
    return plan


# ---------------------------------------------------------------- tools

def ensure_smali(net: NetworkManager) -> list[Path]:
    """The smali/baksmali jars (and their libraries), cached in the temp dir."""
    out_dir = TEMP_DIR / f"smali-{SMALI_VERSION}"
    jars: list[Path] = []
    with _jar_lock:
        for rel, sha in _JARS.items():
            dest = out_dir / rel.rsplit("/", 1)[1]
            if not dest.exists():
                net.download(_MAVEN + rel, dest)
            digest = hashlib.sha256(dest.read_bytes()).hexdigest()
            if digest != sha:
                dest.unlink(missing_ok=True)
                raise BridgeError(f"{dest.name}: SHA-256 {digest} does not match the pinned {sha}")
            jars.append(dest)
    return jars


def _java(jars: list[Path], main: str, *args: str | int | Path, timeout: int = 1800) -> None:
    cp = ":".join(str(j) for j in jars)
    res = subprocess.run(["java", "-Xss8m", "-cp", cp, main, *(str(a) for a in args)], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        tail = "\n".join((res.stderr or res.stdout).strip().splitlines()[-15:])
        raise BridgeError(f"{main.rsplit('.', 2)[-2]} failed: {tail}")


def _dex_info(data: bytes) -> tuple[str, int]:
    """(format version, method reference count) from a dex header."""
    if data[:4] != b"dex\n":
        raise BridgeError("not a dex file")
    return data[4:7].decode(), struct.unpack_from("<I", data, 0x58)[0]


# ---------------------------------------------------------------- code rewriting

def _param_types(desc: str) -> list[str]:
    return _TYPE_RE.findall(desc)


def _registers(regs: str, is_range: bool) -> list[int] | None:
    regs = regs.strip()
    if not regs:
        return []
    try:
        if is_range:
            a, b = (r.strip() for r in regs.split(".."))
            if not (a.startswith("v") and b.startswith("v")):
                return None
            return list(range(int(a[1:]), int(b[1:]) + 1))
        out = []
        for r in regs.split(","):
            r = r.strip()
            if not r.startswith("v"):
                return None
            out.append(int(r[1:]))
        return out
    except ValueError:
        return None


def _rewrite_smali(text: str, bridge_providers: bool) -> tuple[str, int]:
    """Insert the bridge calls into one class. Returns the new text and the number of changes."""
    if "Landroid/content/Intent;" not in text and _RESOLVER not in text:
        return text, 0
    out: list[str] = []
    changes = 0
    for line in text.split("\n"):
        m = _INVOKE_RE.match(line)
        if m:
            indent, kind, rng, regs_s, cls, name, params, ret = m.groups()
            types = _param_types(params)
            if name in _INTENT_METHODS and ("Landroid/content/Intent;" in types or "[Landroid/content/Intent;" in types):
                regs = _registers(regs_s, bool(rng))
                if regs is not None:
                    slot = 0 if kind == "static" else 1
                    for t in types:
                        if slot < len(regs) and t in ("Landroid/content/Intent;", "[Landroid/content/Intent;"):
                            meth = "fix(Landroid/content/Intent;)V" if t[0] == "L" else "fixAll([Landroid/content/Intent;)V"
                            r = regs[slot]
                            out.append(f"{indent}invoke-static/range {{v{r} .. v{r}}}, {BRIDGE_CLASS}->{meth}")
                            changes += 1
                        slot += 2 if t in ("J", "D") else 1
            elif bridge_providers and cls == _RESOLVER and kind == "virtual" and (name, params) in _RESOLVER_CALLS:
                # same registers, the resolver becomes the first argument of the static bridge method
                line = f"{indent}invoke-static{rng or ''} {{{regs_s}}}, {BRIDGE_CLASS}->{_RESOLVER_CALLS[(name, params)]}({_RESOLVER}{params}){ret}"
                changes += 1
        out.append(line)
    return "\n".join(out), changes


_FACTORY_METHODS = {
    "activity": ("instantiateActivity", "Ljava/lang/ClassLoader;Ljava/lang/String;Landroid/content/Intent;", "Landroid/app/Activity;"),
    "receiver": ("instantiateReceiver", "Ljava/lang/ClassLoader;Ljava/lang/String;Landroid/content/Intent;", "Landroid/content/BroadcastReceiver;"),
    "service": ("instantiateService", "Ljava/lang/ClassLoader;Ljava/lang/String;Landroid/content/Intent;", "Landroid/app/Service;"),
    "provider": ("instantiateProvider", "Ljava/lang/ClassLoader;Ljava/lang/String;", "Landroid/content/ContentProvider;"),
    "application": ("instantiateApplication", "Ljava/lang/ClassLoader;Ljava/lang/String;", "Landroid/app/Application;"),
}


def _prologue(kind: str, regs: int, providers: bool) -> list[str]:
    """Code run on entry to a factory method that has `regs` registers (the parameters are the last ones)."""
    lines = []
    if providers and kind in ("activity", "receiver", "service", "provider"):
        lines.append(f"    invoke-static {{}}, {BRIDGE_CLASS}->init()V")
    if kind in ("activity", "receiver"):
        name, intent = regs - 2, regs - 1
        lines += [f"    invoke-static/range {{v{name} .. v{intent}}}, {BRIDGE_CLASS}->target(Ljava/lang/String;Landroid/content/Intent;)Ljava/lang/String;",
                  f"    move-result-object v{name}"]
    return lines


def _patch_factory(classes: dict[str, Path], factory: str, kinds: list[str], providers: bool) -> set[Path]:
    """Hook the AppComponentFactory: returns the smali files it changed."""
    desc = "L" + factory.replace(".", "/") + ";"
    if desc not in classes:
        raise BridgeError(f"the app's AppComponentFactory {factory} is not in the patched APK")
    changed: set[Path] = set()
    for kind in kinds:
        meth, params, ret = _FACTORY_METHODS[kind]
        sig = f"{meth}({params}){ret}"
        # the class (the factory or one of its parents in the app) that declares the method
        cur = desc
        target_file = None
        while cur in classes:
            text = classes[cur].read_text(encoding="utf-8")
            if re.search(rf"^\.method [^\n]*?\b{re.escape(sig)}\s*$", text, re.M):
                target_file = classes[cur]
                break
            sm = _SUPER_RE.search(text)
            if not sm:
                break
            cur = sm.group(1)
        if target_file is not None:
            text = target_file.read_text(encoding="utf-8")
            lines = text.split("\n")
            out: list[str] = []
            i = 0
            while i < len(lines):
                line = lines[i]
                out.append(line)
                if line.startswith(".method ") and line.rstrip().endswith(sig):
                    if " abstract " in line or " native " in line:
                        raise BridgeError(f"{sig} is abstract in {target_file.stem}")
                    j = i + 1
                    while not lines[j].strip().startswith(".registers"):
                        out.append(lines[j])
                        j += 1
                    regs = int(lines[j].split()[1])
                    out.append(lines[j])
                    out += _prologue(kind, regs, providers)
                    i = j + 1
                    if kind == "application":
                        # remember the Application object: providers are started once it's attached
                        while not lines[i].startswith(".end method"):
                            rm = re.match(r"^(\s*)return-object (v\d+)\s*$", lines[i])
                            if rm:
                                out.append(f"{rm.group(1)}invoke-static/range {{{rm.group(2)} .. {rm.group(2)}}}, {BRIDGE_CLASS}->setApp(Ljava/lang/Object;)V")
                            out.append(lines[i])
                            i += 1
                    continue
                i += 1
            target_file.write_text("\n".join(out), encoding="utf-8")
            changed.add(target_file)
        else:
            # not declared in the app: add an override that calls the parent's
            text = classes[desc].read_text(encoding="utf-8")
            sm = _SUPER_RE.search(text)
            if not sm:
                raise BridgeError(f"{factory} has no .super")
            nparams = 1 + len(_param_types(params))
            regs = nparams + 1
            first = regs - nparams
            args = ", ".join(f"v{first + k}" for k in range(nparams))
            body = [f".method public {sig}", f"    .registers {regs}", *_prologue(kind, regs, providers),
                    f"    invoke-super {{{args}}}, {sm.group(1)}->{sig}", "    move-result-object v0"]
            if kind == "application":
                body.append(f"    invoke-static {{v0}}, {BRIDGE_CLASS}->setApp(Ljava/lang/Object;)V")
            body += ["    return-object v0", ".end method", ""]
            classes[desc].write_text(text.rstrip("\n") + "\n\n" + "\n".join(body), encoding="utf-8")
            changed.add(classes[desc])
    return changed


def _smali_str(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def bridge_smali(plan: BridgePlan) -> str:
    """The RootBridge class: the host table and the runtime half of the bridge."""
    b = BRIDGE_CLASS
    host_lines: list[str] = []
    for i, (target, host) in enumerate(sorted({**plan.activities, **plan.receivers}.items())):
        host_lines += [f'    const-string v0, "{_smali_str(target)}"',
                       "    invoke-virtual {p0, v0}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z",
                       "    move-result v1",
                       f"    if-eqz v1, :next_{i}",
                       f'    const-string v0, "{_smali_str(host)}"',
                       "    return-object v0",
                       f"    :next_{i}"]
    start_lines: list[str] = []
    for cls, auth in sorted(plan.providers.items()):
        start_lines += [f'    const-string v1, "{_smali_str(cls)}"',
                        f'    const-string v2, "{_smali_str(auth)}"',
                        f"    invoke-static {{v0, v1, v2, v3}}, {b}->start(Landroid/app/Application;Ljava/lang/String;Ljava/lang/String;Ljava/util/HashMap;)V"]
    nl = "\n"
    return f""".class public final {b}
.super Ljava/lang/Object;
.source "RootBridge"

# Generated by builder-for-morphe: runs the components that the patches added to the manifest
# on a root install, where Android only knows the stock manifest.

.field private static sApp:Landroid/app/Application;
.field private static volatile sInit:Z
.field private static volatile sProviders:Ljava/util/HashMap;

.method public constructor <init>()V
    .registers 1
    invoke-direct {{p0}}, Ljava/lang/Object;-><init>()V
    return-void
.end method

# the stock component that stands in for an added class, or null
.method public static host(Ljava/lang/String;)Ljava/lang/String;
    .registers 3
    if-nez p0, :check
    const/4 v0, 0x0
    return-object v0
    :check
{nl.join(host_lines)}
    const/4 v0, 0x0
    return-object v0
.end method

# point an intent for an added activity or receiver at its host, remember the real class in a category
.method public static fix(Landroid/content/Intent;)V
    .registers 5
    if-eqz p0, :ret
    :try_start_0
    invoke-virtual {{p0}}, Landroid/content/Intent;->getComponent()Landroid/content/ComponentName;
    move-result-object v0
    if-eqz v0, :ret
    invoke-virtual {{v0}}, Landroid/content/ComponentName;->getClassName()Ljava/lang/String;
    move-result-object v1
    invoke-static {{v1}}, {b}->host(Ljava/lang/String;)Ljava/lang/String;
    move-result-object v2
    if-eqz v2, :ret
    invoke-virtual {{v0}}, Landroid/content/ComponentName;->getPackageName()Ljava/lang/String;
    move-result-object v3
    invoke-virtual {{p0, v3, v2}}, Landroid/content/Intent;->setClassName(Ljava/lang/String;Ljava/lang/String;)Landroid/content/Intent;
    const-string v3, "{CATEGORY_PREFIX}"
    invoke-virtual {{v3, v1}}, Ljava/lang/String;->concat(Ljava/lang/String;)Ljava/lang/String;
    move-result-object v3
    invoke-virtual {{p0, v3}}, Landroid/content/Intent;->addCategory(Ljava/lang/String;)Landroid/content/Intent;
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :ret
    :ret
    return-void
.end method

.method public static fixAll([Landroid/content/Intent;)V
    .registers 4
    if-eqz p0, :ret
    array-length v0, p0
    const/4 v1, 0x0
    :loop
    if-ge v1, v0, :ret
    aget-object v2, p0, v1
    invoke-static {{v2}}, {b}->fix(Landroid/content/Intent;)V
    add-int/lit8 v1, v1, 0x1
    goto :loop
    :ret
    return-void
.end method

# AppComponentFactory: the class to create for the host className, given the intent that starts it
.method public static target(Ljava/lang/String;Landroid/content/Intent;)Ljava/lang/String;
    .registers 6
    if-eqz p1, :keep
    :try_start_0
    invoke-virtual {{p1}}, Landroid/content/Intent;->getCategories()Ljava/util/Set;
    move-result-object v0
    if-eqz v0, :keep
    invoke-interface {{v0}}, Ljava/util/Set;->iterator()Ljava/util/Iterator;
    move-result-object v0
    :loop
    invoke-interface {{v0}}, Ljava/util/Iterator;->hasNext()Z
    move-result v1
    if-eqz v1, :keep
    invoke-interface {{v0}}, Ljava/util/Iterator;->next()Ljava/lang/Object;
    move-result-object v1
    check-cast v1, Ljava/lang/String;
    const-string v2, "{CATEGORY_PREFIX}"
    invoke-virtual {{v1, v2}}, Ljava/lang/String;->startsWith(Ljava/lang/String;)Z
    move-result v3
    if-eqz v3, :loop
    invoke-virtual {{v2}}, Ljava/lang/String;->length()I
    move-result v3
    invoke-virtual {{v1, v3}}, Ljava/lang/String;->substring(I)Ljava/lang/String;
    move-result-object v1
    invoke-static {{v1}}, {b}->host(Ljava/lang/String;)Ljava/lang/String;
    move-result-object v2
    if-eqz v2, :keep
    invoke-virtual {{v2, p0}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v3
    if-eqz v3, :keep
    return-object v1
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :keep
    :keep
    return-object p0
.end method

.method public static setApp(Ljava/lang/Object;)V
    .registers 2
    instance-of v0, p0, Landroid/app/Application;
    if-eqz v0, :ret
    check-cast p0, Landroid/app/Application;
    sput-object p0, {b}->sApp:Landroid/app/Application;
    :ret
    return-void
.end method

# start the added content providers of the main process, once the Application is attached
.method public static init()V
    .registers 4
    sget-boolean v0, {b}->sInit:Z
    if-nez v0, :ret
    sget-object v0, {b}->sApp:Landroid/app/Application;
    if-eqz v0, :ret
    :try_start_0
    invoke-virtual {{v0}}, Landroid/app/Application;->getBaseContext()Landroid/content/Context;
    move-result-object v1
    if-eqz v1, :ret
    const/4 v1, 0x1
    sput-boolean v1, {b}->sInit:Z
    invoke-static {{}}, Landroid/app/Application;->getProcessName()Ljava/lang/String;
    move-result-object v1
    invoke-virtual {{v0}}, Landroid/app/Application;->getPackageName()Ljava/lang/String;
    move-result-object v2
    invoke-virtual {{v2, v1}}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
    move-result v1
    if-eqz v1, :ret
    new-instance v3, Ljava/util/HashMap;
    invoke-direct {{v3}}, Ljava/util/HashMap;-><init>()V
{nl.join(start_lines)}
    sput-object v3, {b}->sProviders:Ljava/util/HashMap;
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :ret
    :ret
    return-void
.end method

.method private static start(Landroid/app/Application;Ljava/lang/String;Ljava/lang/String;Ljava/util/HashMap;)V
    .registers 7
    :try_start_0
    invoke-virtual {{p0}}, Landroid/app/Application;->getClassLoader()Ljava/lang/ClassLoader;
    move-result-object v0
    invoke-virtual {{v0, p1}}, Ljava/lang/ClassLoader;->loadClass(Ljava/lang/String;)Ljava/lang/Class;
    move-result-object v0
    invoke-virtual {{v0}}, Ljava/lang/Class;->newInstance()Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/content/ContentProvider;
    new-instance v1, Landroid/content/pm/ProviderInfo;
    invoke-direct {{v1}}, Landroid/content/pm/ProviderInfo;-><init>()V
    iput-object p2, v1, Landroid/content/pm/ProviderInfo;->authority:Ljava/lang/String;
    iput-object p1, v1, Landroid/content/pm/PackageItemInfo;->name:Ljava/lang/String;
    invoke-virtual {{p0}}, Landroid/app/Application;->getPackageName()Ljava/lang/String;
    move-result-object v2
    iput-object v2, v1, Landroid/content/pm/PackageItemInfo;->packageName:Ljava/lang/String;
    invoke-virtual {{p0}}, Landroid/app/Application;->getApplicationInfo()Landroid/content/pm/ApplicationInfo;
    move-result-object v2
    iput-object v2, v1, Landroid/content/pm/ComponentInfo;->applicationInfo:Landroid/content/pm/ApplicationInfo;
    invoke-virtual {{v0, p0, v1}}, Landroid/content/ContentProvider;->attachInfo(Landroid/content/Context;Landroid/content/pm/ProviderInfo;)V
    invoke-virtual {{p3, p2, v0}}, Ljava/util/HashMap;->put(Ljava/lang/Object;Ljava/lang/Object;)Ljava/lang/Object;
    :try_end_0
    .catch Ljava/lang/Throwable; {{:try_start_0 .. :try_end_0}} :err
    return-void
    :err
    move-exception v0
    const-string v1, "MorpheRootBridge"
    invoke-static {{v1, p1, v0}}, Landroid/util/Log;->w(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I
    return-void
.end method

.method private static provider(Ljava/lang/String;)Landroid/content/ContentProvider;
    .registers 3
    sget-object v0, {b}->sProviders:Ljava/util/HashMap;
    if-eqz v0, :none
    if-eqz p0, :none
    invoke-virtual {{v0, p0}}, Ljava/util/HashMap;->get(Ljava/lang/Object;)Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/content/ContentProvider;
    return-object v0
    :none
    const/4 v0, 0x0
    return-object v0
.end method

.method public static callUri(Landroid/content/ContentResolver;Landroid/net/Uri;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    .registers 6
    if-eqz p1, :real
    invoke-virtual {{p1}}, Landroid/net/Uri;->getAuthority()Ljava/lang/String;
    move-result-object v0
    invoke-static {{v0}}, {b}->provider(Ljava/lang/String;)Landroid/content/ContentProvider;
    move-result-object v0
    if-eqz v0, :real
    invoke-virtual {{v0, p2, p3, p4}}, Landroid/content/ContentProvider;->call(Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    move-result-object v0
    return-object v0
    :real
    invoke-virtual {{p0, p1, p2, p3, p4}}, Landroid/content/ContentResolver;->call(Landroid/net/Uri;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    move-result-object v0
    return-object v0
.end method

.method public static callAuthority(Landroid/content/ContentResolver;Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    .registers 6
    invoke-static {{p1}}, {b}->provider(Ljava/lang/String;)Landroid/content/ContentProvider;
    move-result-object v0
    if-eqz v0, :real
    invoke-virtual {{v0, p2, p3, p4}}, Landroid/content/ContentProvider;->call(Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    move-result-object v0
    return-object v0
    :real
    invoke-virtual {{p0, p1, p2, p3, p4}}, Landroid/content/ContentResolver;->call(Ljava/lang/String;Ljava/lang/String;Ljava/lang/String;Landroid/os/Bundle;)Landroid/os/Bundle;
    move-result-object v0
    return-object v0
.end method

.method public static query(Landroid/content/ContentResolver;Landroid/net/Uri;[Ljava/lang/String;Ljava/lang/String;[Ljava/lang/String;Ljava/lang/String;)Landroid/database/Cursor;
    .registers 13
    if-eqz p1, :real
    invoke-virtual {{p1}}, Landroid/net/Uri;->getAuthority()Ljava/lang/String;
    move-result-object v0
    invoke-static {{v0}}, {b}->provider(Ljava/lang/String;)Landroid/content/ContentProvider;
    move-result-object v1
    if-eqz v1, :real
    move-object v2, p1
    move-object v3, p2
    move-object v4, p3
    move-object v5, p4
    move-object v6, p5
    invoke-virtual/range {{v1 .. v6}}, Landroid/content/ContentProvider;->query(Landroid/net/Uri;[Ljava/lang/String;Ljava/lang/String;[Ljava/lang/String;Ljava/lang/String;)Landroid/database/Cursor;
    move-result-object v0
    return-object v0
    :real
    invoke-virtual/range {{p0 .. p5}}, Landroid/content/ContentResolver;->query(Landroid/net/Uri;[Ljava/lang/String;Ljava/lang/String;[Ljava/lang/String;Ljava/lang/String;)Landroid/database/Cursor;
    move-result-object v0
    return-object v0
.end method
"""


# ---------------------------------------------------------------- dex limits

def _class_refs(path: Path) -> tuple[str, set[str]]:
    text = path.read_text(encoding="utf-8")
    cm = _CLASS_RE.search(text)
    if not cm:
        raise BridgeError(f"{path.name}: no .class line")
    cls = cm.group(1)
    refs = set(_METHOD_REF_RE.findall(text))
    refs.update(f"{cls}->{sig}" for sig in _METHOD_DEF_RE.findall(text))
    return cls, refs


def _fit_dex(src_dir: Path, overflow_dir: Path, limit: int = _MAX_REFS) -> int:
    """Move classes out of src_dir until its method references fit one dex file. Returns how many moved."""
    per_class: dict[Path, set[str]] = {}
    total: Counter[str] = Counter()
    for f in src_dir.rglob("*.smali"):
        _, refs = _class_refs(f)
        per_class[f] = refs
        total.update(refs)
    count = len(total)
    if count <= limit:
        return 0
    moved = 0
    # biggest classes first: they free the most references that nothing else uses
    for f in sorted(per_class, key=lambda p: len(per_class[p]), reverse=True):
        if count <= limit - 16:
            break
        for r in per_class[f]:
            total[r] -= 1
            if total[r] == 0:
                count -= 1
        dest = overflow_dir / f.relative_to(src_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(f, dest)
        moved += 1
    return moved


# ---------------------------------------------------------------- APK

def _dex_names(names: list[str]) -> list[str]:
    def num(n: str) -> int:
        m = re.fullmatch(r"classes(\d*)\.dex", n)
        return int(m.group(1) or 1) if m else 0
    return sorted((n for n in names if num(n)), key=num)


_SIG_FILE = re.compile(r"^META-INF/([^/]+\.(SF|RSA|DSA|EC)|MANIFEST\.MF)$", re.I)


def _write_apk(src_apk: Path, out_apk: Path, replaced: dict[str, Path]) -> None:
    """Copy the APK with the given dex entries replaced or added. Uncompressed entries keep
    their alignment (4 bytes, native libraries 16 KiB); the stale signature files are dropped."""
    with zipfile.ZipFile(src_apk) as zin, zipfile.ZipFile(out_apk, "w") as zout:
        done: set[str] = set()
        for info in zin.infolist():
            if _SIG_FILE.match(info.filename):
                continue
            new = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            new.compress_type = info.compress_type
            new.external_attr = info.external_attr
            new.create_system = info.create_system
            if info.filename in replaced:
                data = replaced[info.filename].read_bytes()
                new.compress_type = zipfile.ZIP_DEFLATED
                done.add(info.filename)
            else:
                data = zin.read(info)
            new.extra = b""
            if new.compress_type == zipfile.ZIP_STORED:
                align = 16384 if info.filename.endswith(".so") else 4
                assert zout.fp is not None
                offset = zout.fp.tell() + 30 + len(info.filename.encode("utf-8"))
                pad = (-offset) % align
                if pad:
                    # 0xd935 is the alignment extra field zipalign/apksigner use; needs at least 6 bytes
                    pad_len = pad if pad >= 6 else pad + align
                    new.extra = struct.pack("<HHH", 0xD935, pad_len - 4, align) + b"\0" * (pad_len - 6)
            zout.writestr(new, data, compresslevel=6 if new.compress_type == zipfile.ZIP_DEFLATED else None)
        for name, path in replaced.items():
            if name not in done:
                zout.write(path, name, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)


def apply_bridge(patched_apk: Path, out_apk: Path, plan: BridgePlan, jars: list[Path], work: Path) -> None:
    """Write a copy of patched_apk with the bridge built in."""
    if not plan.factory:
        raise BridgeError("the app declares no appComponentFactory in its manifest, there's nothing to hook")
    with zipfile.ZipFile(patched_apk) as zf:
        dex_names = _dex_names(zf.namelist())
        if not dex_names:
            raise BridgeError("no classes.dex")
        versions: dict[str, str] = {}
        refs: dict[str, int] = {}
        for name in dex_names:
            raw = work / name
            raw.write_bytes(zf.read(name))
            versions[name], refs[name] = _dex_info(raw.read_bytes()[:0x70])

    src: dict[str, Path] = {}
    classes: dict[str, Path] = {}
    for name in dex_names:
        out = work / f"smali_{name[:-4]}"
        _java(jars, "org.jf.baksmali.Main", "d", "--parameter-registers", "false", "--accessor-comments", "false",
              "-a", _API_FOR_DEX.get(versions[name], 28), "-o", out, work / name)
        (work / name).unlink()
        if not out.is_dir():
            raise BridgeError(f"baksmali wrote nothing for {name}")
        src[name] = out
        for f in out.rglob("*.smali"):
            # the first dex wins when a class is in more than one, as on the phone
            with f.open(encoding="utf-8") as fh:
                cm = _CLASS_RE.search(fh.readline())
            if cm and cm.group(1) not in classes:
                classes[cm.group(1)] = f

    changed: set[str] = set()
    calls = 0
    bridge_providers = bool(plan.providers)
    for name, out in src.items():
        for f in out.rglob("*.smali"):
            text = f.read_text(encoding="utf-8")
            new, n = _rewrite_smali(text, bridge_providers)
            if n:
                f.write_text(new, encoding="utf-8")
                calls += n
                changed.add(name)

    kinds = (["activity"] if plan.activities else []) + (["receiver"] if plan.receivers else [])
    if bridge_providers:
        kinds += ["service", "provider", "application"]
    for f in _patch_factory(classes, plan.factory, kinds, bridge_providers):
        changed.update(n for n, d in src.items() if d in f.parents)
    pr(f"Root bridge: {calls} intent/resolver call sites rewritten in {len(changed)} of {len(dex_names)} dex files")

    # the new dex: the bridge class, plus whatever no longer fits the dex files that grew
    extra = work / "smali_bridge"
    bridge_file = extra / "app/morphe/rootbridge/RootBridge.smali"
    bridge_file.parent.mkdir(parents=True)
    bridge_file.write_text(bridge_smali(plan), encoding="utf-8")
    extra_api = 23
    for name in sorted(changed):
        if moved := _fit_dex(src[name], extra):
            pr(f"Root bridge: moved {moved} classes out of {name} (dex method limit)")
            extra_api = max(extra_api, _API_FOR_DEX.get(versions[name], 28))
    extra_refs: set[str] = set()
    for f in extra.rglob("*.smali"):
        extra_refs |= _class_refs(f)[1]
    if len(extra_refs) > _MAX_REFS:
        raise BridgeError("the bridge dex is over the method limit")

    replaced: dict[str, Path] = {}
    out_dir = work / "dex"
    out_dir.mkdir()
    for name in sorted(changed):
        dest = out_dir / name
        _java(jars, "org.jf.smali.Main", "a", "-a", _API_FOR_DEX.get(versions[name], 28), "-o", dest, src[name])
        if not dest.is_file():
            raise BridgeError(f"smali wrote no {name}")
        replaced[name] = dest
    last = int(dex_names[-1][len("classes"):-len(".dex")] or 1)
    bridge_name = f"classes{last + 1}.dex"
    _java(jars, "org.jf.smali.Main", "a", "-a", extra_api, "-o", out_dir / bridge_name, extra)
    if not (out_dir / bridge_name).is_file():
        raise BridgeError(f"smali wrote no {bridge_name}")
    replaced[bridge_name] = out_dir / bridge_name
    _write_apk(patched_apk, out_apk, replaced)
