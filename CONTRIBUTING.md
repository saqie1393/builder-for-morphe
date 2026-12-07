## [nvbangg/builder-for-morphe](https://github.com/nvbangg/builder-for-morphe)

<div align="center">
Here you will find a step-by-step technical guide on how to set up your environment, run the patching script, customize the build configuration, and contribute to the project's development.
</div>

## 🔄 Sync Upstream

The [Sync upstream workflow](../../actions/workflows/sync.yml) keeps your fork up to date with the upstream repository to pull in bug fixes and new features while still preserving your own configuration. It merges new commits automatically or opens a Pull Request if there are unresolvable conflicts.

**[Optional]** You can customize the sync behavior by adding the following variables and secrets to your repository:

| Name | Type | Description | Default |
|:---:|:---:|:---:|:---:|
| `IGNORE_SYNC_FILES` | [Variable](../../settings/variables/actions) | Space-separated list of file paths to preserve during sync. Example: `None` to sync everything; `config.toml sig.txt .github/workflows` to not sync workflow changes. | `config.toml sig.txt` |
| `UPSTREAM_URL` | [Variable](../../settings/variables/actions) | Overrides the upstream repository URL. | *Auto-detects fork parent* |
| `PAT_TOKEN` | [Secret](../../settings/secrets/actions) | Enables automatic syncing of changes in `.github/workflows/`. | *None* |

<details>
<summary>How to create and add the <code>PAT_TOKEN</code></summary>

By default, GitHub does not allow syncing changes in workflows, and you will have to `Sync fork` manually. If you still want to automatically sync these changes, you need to follow these steps:

1. Go to [**Fine-grained personal access tokens**](https://github.com/settings/personal-access-tokens) and click `Generate new token`.
2. Set **Token name** to `PAT_TOKEN`, set an appropriate **Expiration**, and under **Repository access**, select **Only select repositories** and choose your fork.
3. Grant these **Permissions**: `Contents` (Read and write), `Pull requests` (Read and write), `Workflows` (Read and write).
4. Click `Generate token` and copy the token value immediately.
5. In your fork, go to **Settings** → **Secrets and variables** → **Actions** → [**Secrets**](../../settings/secrets/actions) tab.
6. Click `New repository secret`, name it `PAT_TOKEN`, paste the token, and click `Add secret`.
</details>

---

## 💻 Build Locally

1. 📋 **Requirements**:

- [Git](https://git-scm.com/downloads)
- [Python](https://www.python.org/downloads/latest/python3.13)
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [Java](https://adoptium.net/temurin/releases?version=21&os=any&arch=any)

2. 📥 **Installation**:

```bash
git clone --depth 1 https://github.com/nvbangg/builder-for-morphe.git
cd builder-for-morphe
```

No further setup needed, as `uv` handles the Python environment and dependencies automatically.

3. ▶️ **Running**:

```bash
uv run main.py # build all apps
uv run main.py SomeApp # build a specific app
uv run main.py SomeApp arm64-v8a # build with arch override
uv run main.py clear # remove build/, temp/ and build.md
```

Output APKs are saved to `build/`.

> [!TIP]
> If a scraper encounters a Cloudflare challenge locally, run the solver in the background on port 8000:
> ```bash
> # Native with uv:
> git clone https://github.com/sarperavci/CloudflareBypassForScraping.git
> cd CloudflareBypassForScraping && uv run python server.py
>
> # Or via Docker:
> docker run -d -p 8000:8000 ghcr.io/sarperavci/cloudflarebypassforscraping:latest
> ```

## ⚙️ Configuration

All configuration lives in `config.toml` in the project root. Top-level keys define defaults inherited by every app entry. Each app is a TOML table.

```toml
[SomeApp]
apkmirror-dlurl = "https://www.apkmirror.com/apk/inc/app"
# github-dlurl = "https://github.com/owner/repo/releases/tag/app"

[SomeApp.patches]
# Simple form - fetches latest version, applies listed patches
"github:owner/some-patches" = ["Patch name A", "Patch name B"]

# Full form - pin a specific version and/or list patches to include
"github:owner/some-other-patches" = { version = "v1.2.3", include = ["Patch name C"] }
```

1. 📱 **Available options**:

| 🔑 Key | 📝 Description | 🔤 Default | 📌 Scope |
|:------:|:--------------:|:----------:|:--------:|
| `parallel-jobs` | Number of concurrent builds | `CPU count` | Global |
| `brand` | Used in output filenames | `Morphe` | Global / Per-app |
| `cli-version` | CLI version to fetch (`latest`, `dev`, or a specific version string) | `latest` | Global / Per-app |
| `cli-source` | GitHub or GitLab repo for CLI (`github:owner/repo` or `gitlab:owner/repo`) | `github:MorpheApp/morphe-desktop` | Global / Per-app |
| `strict-sigcheck` | Fail the build if an app is missing from `sig.txt` (see note below) | `true` | **Global only** |
| `app-name` | Display name used in output filename and build label | `table name (hyphens replaced by spaces)` | Per-app |
| `arch` | Target architecture (`all`, `both`, `arm64-v8a`, `armeabi-v7a`, `x86_64`, `x86`) | `all` | Per-app |
| `version` | Target version (`auto`, `latest`, `exp`, or a specific version string) - `latest` fetches the newest APK available in the download source, `exp` also considers experimental patch versions, `auto` only stable ones | `auto` | Per-app |
| `changelog-keywords` | List of keywords used to detect if this app was updated in the release notes | `[]` | Per-app |
| `apkmirror-dlurl` | APKMirror page URL | `-` | Per-app |
| `github-dlurl` | GitHub Releases page URL | `-` | Per-app |
| `exclusive-patches` | Only apply patches listed in `[AppName.patches]`, exclude everything else | `false` | Per-app |
| `patcher-args` | Extra arguments passed directly to Morphe CLI | `-` | Per-app |
| `skip-sigcheck` | Completely bypasses signature checks for this app (see note below) | `false` | **Per-app only** |
| `enabled` | Set to `false` to skip this entry | `true` | Per-app |
| `build-mode` | `apk` (non-root APK), `module` (root module zip for Magisk / KernelSU / APatch) or `both` (each in its own CI job) | `apk` (this repo's `config.toml` sets `both`) | Global / Per-app |
| `root-patcher-args` | patcher-args for the root variant only (replaces `patcher-args` there) | same as `patcher-args` | Per-app |
| `auto-patches` | Let the builder turn on the GmsCore/MicroG patch (non-root) and `Disable Play Store updates` by itself. `false` keeps the patch source's own default selection (root builds still turn GmsCore support off) | `true` | Per-app |
| `root-bridge` | Root module: rewrite the patched APK's code so the activities, broadcast receivers and content providers the patches add to the manifest work on root (see *Manifest components* below). Downloads smali/baksmali from Maven Central (SHA-256 pinned) and takes about a minute more per root build | `false` | Per-app |
| `root-stock` | How the root module carries the original app: `full` (one full stock APK) or `split` (original split APKs for one CPU type, patched APK without native libraries: much smaller) | `full` | Per-app |
| `patcher` | `auto` (Morphe for `.mpp` releases, Reseam for `.reseam` releases), `morphe` or `reseam` (fail if the patches don't match) | `auto` | Global / Per-app |
| `reseam-cli-source` | GitHub or GitLab repo for the Reseam CLI | `github:reseam/reseam` | Global / Per-app |
| `reseam-cli-version` | Reseam CLI version (`latest` or a tag like `v1.4.0`) | `latest` | Global / Per-app |

**`[AppName.patches]` table** - defines which patch bundles to use and which patches to apply from each:

| Field | Description | Default |
|:-----:|:-----------:|:-------:|
| key | Patch source (`github:owner/repo` or `gitlab:owner/repo`) | - |
| `version` | Version to fetch (`latest`, `dev`, or a specific tag) | `latest` |
| `include` | List of patch names to apply from this source. Empty list applies all patches | `[]` |
| `exclude` | List of patch names to explicitly disable from this source | `[]` |
| `trust` | Reseam only: the bundle signer's public key (64 hex characters). A bundle signed by another key is refused. Without it, the key from the release's `patches.json` is used (and must match the bundle) | - |

Each patch source is fetched exactly once and reused across all apps that reference the same `(source, version)` pair.

2. 🔏 **Signature verification flags**:

The build system includes two independent flags for controlling APK signature verification.

* `strict-sigcheck` **(Global root level only | Default: `true`)**  
Controls the strict requirement for `sig.txt`:
> - When set to `false`, the build will not fail if an app is missing from `sig.txt` (useful for forks and local testing). If a signature entry does exist, it is still verified normally.

* `skip-sigcheck` **(Per-app [AppName] level only | Default: `false`)**  
Acts as a total bypass of signature verification for one specific app.
> - When set to `true`, the build completely ignores `sig.txt` and native APK certificate checks for that app. Use this only for pre-modified APKs (e.g. with PairIP removed) where the original certificate is gone.


**How to add a signature entry to `sig.txt`** (only needed when `skip-sigcheck` is `false`):

> * **Method 1 (Quick):** Copy the original SHA-256 fingerprint directly from a trusted source like **APKMirror** (listed on every APK download page).
> * **Method 2 (Manual):** Use the provided toolchain on the original, unmodified APK: `java -jar apksigner.jar verify --print-certs <app.apk>`
> 
> Format for `sig.txt`: `<sha256-fingerprint>  <package.name>`

3. 🤖 **Smart Build**:

When `changelog-keywords` are defined for an application, the CI will only build that app if its keywords are found in the upstream patch release notes.

* `changelog-keywords` **(Per-app level only | Default: `[]`)**  
A list of keyword strings to search for in the release notes. If not specified, the app will always be built regardless of changelog content.

4. ➕ **Adding a new patch source**:

- Add your app entries to `config.toml` with a `[AppName.patches]` table pointing to your patch repo, and set `brand` accordingly (see the configuration table above for all available options).

5. 🌱 **Root and non-root variants** (`build-mode`):

Every app can be built as two independent variants:

| Variant | File | Installs as | Needs |
|:-------:|:----:|:-----------:|:-----:|
| non-root | `<app>-<brand>-nonroot-v<version>-<arch>.apk` (`.apks` for Reseam builds of split apps) | its own app (YouTube apps get a new package name through GmsCore support) | [MicroG-RE](https://github.com/MorpheApp/MicroG-RE/releases) for Google sign-in in YouTube apps |
| root | `<app>-<brand>-root-v<version>-<arch>.zip` | a Magisk / KernelSU / APatch module that bind-mounts the patched APK over the original app | root; no MicroG (the package name is kept) |

- `build-mode = "both"` builds both, `"apk"` only non-root, `"module"` only root. In CI each variant of each app (and each arch with `arch = "both"`) is a separate job, so one failing doesn't stop the others. The **Build APKs** workflow has a `variant` input (`both`, `nonroot`, `root`); locally use `uv run main.py <App> [arch] --variant nonroot|root`.
- **What makes a root build possible** (checked by the builder, not assumed):
  - The module installs the original app first (signed by its developer, so data is kept), then mounts the patched APK over its `base.apk`. With a **full stock APK** the module carries that APK (`root-stock = "full"`), or the original split APKs of one CPU type (`root-stock = "split"`). Apps that APKMirror only offers as **split bundles** (`.apkm`, e.g. Facebook, Instagram, X) always go the split way: the builder extracts the bundle's splits for this CPU type, Morphe converts the bundle (without its CPU split) into one patched APK, and the module carries the original splits. If a bundle keeps its native libraries in `base.apk` (no CPU split), the patched APK keeps them too. Reseam keeps bundles as split APKs (`.apks`), which can't be mounted, so Reseam builds of bundle-only apps are reported as `⚪ not supported`.
  - The package name must stay the same: Morphe builds disable the GmsCore/MicroG patch automatically, and Reseam builds use `reseam patch --mount`, which leaves out every patch that edits `AndroidManifest.xml` (and patches that depend on them).
  - The patches must work without manifest changes. A Reseam mount build that ends up with **no** applied patches is refused (`⚪ not supported`) instead of releasing a module that is really the stock app. Example: anddea v5's YouTube settings patch edits the manifest and everything depends on it, so a v5 YouTube root module is reported as not supported. This repo therefore builds YouTube and YT Music (both variants) from the [lavinhoque33 fork](https://github.com/lavinhoque33/revanced-patches) of the RVX patches, a Morphe `.mpp` bundle whose patches don't need manifest changes on root. The anddea v5 and v4.4.0-dev.9 entries stay in `config.toml`, disabled.
- **Manifest components**: a root module is mounted over the installed app, and Android only registers the activities, services, receivers and providers of the installed (original) manifest. Every root build compares the patched manifest with the stock one and logs a warning listing the components the patches add: the features that use them don't work on root. YouTube's RVX root module adds only extras (launcher icon aliases, PoToken service, a video-delay receiver) and works.
- **Root bridge** (`root-bridge = true`, on for X and Gboard): the builder rewrites the root module's code (smali/baksmali) so most added components work anyway, through the app's `AppComponentFactory`, which every modern app declares in its stock manifest and whose code comes from the mounted APK:
  - *Activities and receivers*: before every `startActivity`/`sendBroadcast`/`PendingIntent.get*` call in the app, an intent for an added class is pointed at an existing activity or receiver of the stock manifest (a "host": no own process, launch mode, task or permission; same theme when possible), with a category naming the real class. When Android creates the host, the factory creates the real class instead. Intents without the category are not touched, so the hosts keep working as before.
  - *Content providers* of the main process are created by the bridge when the app starts, and `ContentResolver.call`/`query` calls to their authorities go to them directly.
  - *Not bridgeable*: services (Android passes no intent when it creates one), quick settings tiles, new permissions and broadcasts that only Android sends. The build log lists what was bridged and what still won't work. If the bridge fails, the module is built without it (as before) and the log says why.
  - X (piko): settings, download folder picker and the download notification buttons work on root. Gboard: the Patches settings screen, its settings provider and the flag-store start-up work on root; the LAN FTP server, web clipboard sync and their tiles only work in the non-root APK.
- `root-patcher-args` sets other patcher-args for root builds only, if a patch you enable for non-root builds should not be in the module.
- `root-stock = "split"` makes much smaller modules (YouTube: about 140 MB instead of 330 MB). The patched APK is still built from the full stock APK, but without its native libraries (`lib/`), and the module carries the original Google-signed split APKs of the app's APKMirror bundle for this one CPU type (`base.apk`, `split_config.arm64_v8a.apk`, screen and language splits; the other CPU types are left out). On the phone the module installs those splits (same signature, data is kept), the app loads its native libraries from the installed CPU split, and the patched APK is mounted over `base.apk`. It needs one CPU type in `arch`, not `all`. Every split's signature is checked like the stock APK. If APKMirror has no split bundle of the version, or its native libraries are not in a CPU split (YT Music bundles keep them in `base.apk`), the module is built the `full` way instead (logged as a warning).
- The release notes list each file's size and SHA-256. If KernelSU / Magisk reports `Invalid checksum` or an invalid zip, the download on the phone is damaged (the release file itself is checked): compare the SHA-256 (e.g. in a file manager or `sha256sum` in Termux) and download it again.
- After flashing, turn off Play Store auto-updates for the app. The module description shows whether it is mounted; after an app update, flash the module of the new version.

```toml
build-mode = "both"            # all apps: non-root APK + root module

[YouTube-anddea]
build-mode = "apk"             # this app: non-root only
root-patcher-args = "-e 'Return YouTube Username'"
root-stock = "split"           # small root module (needs one CPU type in arch)
```

6. 🧩 **Morphe and Reseam patchers**:

Patch authors publish either Morphe bundles (`.mpp`) or Reseam bundles (`.reseam`). For every patch source the builder downloads the release and looks at its files: `.mpp` → [Morphe CLI](https://github.com/MorpheApp/morphe-desktop), `.reseam` → [Reseam CLI](https://github.com/reseam/reseam). anddea, for example, ships `.mpp` up to `v4.4.0-dev.9` and `.reseam` from `v5.0.0-dev.1`, so `version = "dev"` keeps working when anddea switches, and a pinned old tag still builds with Morphe. One app can't mix both kinds of sources.

- **Reseam CLI**: the official `reseam-linux-x64` binary from [reseam/reseam releases](https://github.com/reseam/reseam/releases), checked against the sha256 digest GitHub publishes for it. It needs Java 17+ (the workflow installs 21). Set `RESEAM_BIN` to use a binary you built yourself. Reseam's Java heap is set to `2g` unless you set `RESEAM_JVM_HEAP`.
- **Trust**: Reseam refuses bundles from signers you don't trust. Pin the key with `trust = "..."` in the patches table (`reseam bundle list <file>.reseam` prints it).
- **patcher-args**: write them Morphe-style; for Reseam they are translated: `-e 'Patch'` → `--enable`, `-d` → `--disable`, `-Okey=value` after `-e 'Patch'` → `--option "Patch.key=value"`, `--exclusive` → `--preset none`, `-f` → `--ignore-versions`. Reseam-only flags such as `--leave-out-failed` are passed through. Patch names and option keys must exist in the bundle you build with (`reseam bundle list --json` shows them).
- **Versions**: `version = "auto"` picks the app version most patches support (newest on a tie), like Morphe.
- **Root modules**: built with `reseam patch --mount`, which leaves out patches that edit the manifest (such as GmsCore support). Like every module, it needs a full stock APK, not a split bundle.
- **Split bundles**: when the stock app only exists as an `.apkm`, Reseam writes an `.apks` (install it with Reseam Manager or SAI); Morphe merges it into one `.apk`.
- **Signing**: Reseam signs only with **ECDSA P-256** keys (APK Signature Scheme v2, Android 7+), so it can't reuse the RSA key of Morphe builds. An app built by Morphe and the same app built by Reseam have different signatures: uninstall once when switching. Without `RESEAM_KEYSTORE_BASE64` and `RESEAM_KEYSTORE_PASS` every run signs with a new key and updates won't install. Two ways to create them:
  - **Without a PC** (phone only): the **Setup signing key** workflow creates the key on GitHub's runner and saves both secrets directly; the key never leaves GitHub and is never printed. GitHub's built-in token can't write secrets, so it needs a short-lived token once:
    1. github.com → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**. Expiration 7 days, *Only select repositories* → this repo, *Repository permissions* → **Secrets: Read and write** (nothing else).
    2. This repo → **Settings → Secrets and variables → Actions → New repository secret**: name `SECRETS_PAT`, value the token.
    3. **Actions → Setup signing key → Run workflow** (works in the GitHub mobile app). It refuses to replace an existing key unless you tick `overwrite`.
    4. Delete the `SECRETS_PAT` secret and the token afterwards.
  - **With a PC**: `uv run main.py reseam-keygen` writes `reseam.p12` (git-ignored) and prints its password; add `RESEAM_KEYSTORE_BASE64` (`base64 -w 0 reseam.p12`) and `RESEAM_KEYSTORE_PASS` as repository secrets.
  
  GitHub secrets can't be read back, so the key can't be downloaded later. If it is lost or replaced, the next build needs one uninstall. Root modules are not affected, because a mounted app keeps the original app's signature.

7. 📨 **Telegram upload (big files)**:

Add `TG_TOKEN` (bot token from @BotFather) and `TG_CHAT` (chat/channel id such as `-1001234567890`, or `@channelname`; the bot must be an admin of the channel) as repository secrets.

The normal Bot API only accepts files up to **50 MB**, which is too small for YouTube and most modules. With only `TG_TOKEN` and `TG_CHAT`, files up to 50 MB are uploaded and every larger file is posted as a message with a **download button that links to the GitHub release asset**. No extra setup is needed, and it works for every release.

To upload large files directly into Telegram instead (up to 2 GB), optionally add:

- `TG_API_ID` and `TG_API_HASH` (see [Creating your Telegram application](https://core.telegram.org/api/obtaining_api_id)):
  1. Open [my.telegram.org](https://my.telegram.org) and enter your phone number in international format. Telegram sends the login code **inside the Telegram app** (not by SMS). Only you type it; never share it.
  2. Click **API development tools** and fill in the form: any *App title* and *Short name* (letters/digits, 5–32 characters), platform *Other*. URL and description can stay empty.
  3. Copy **App api_id** (a number) and **App api_hash**. Telegram says not to share the api_hash, and it can't be revoked, so put it only into GitHub secrets.
  4. In the repository: **Settings → Secrets and variables → Actions → New repository secret**, once for `TG_API_ID` and once for `TG_API_HASH`. Leave `TG_TOKEN` and `TG_CHAT` as they are.

The bot then uploads over Telegram's MTProto protocol with [Telethon](https://docs.telethon.dev) (`client.start(bot_token=...)`), still as your bot, so files up to about 2 GB work. The api_id/api_hash only identify the "app"; no user account session is created or stored. Secrets are passed as environment variables and never printed. Without these two secrets, files over 50 MB (the Bot API limit) are sent as GitHub download links.

> If my.telegram.org doesn't open in your country, keep using the download-link mode above; it needs no API credentials. The API credentials can only be created by the account owner on my.telegram.org (the login code is sent to your Telegram app and must not be shared), so get them only from a network where that site opens for you.

8. 🔑 **Keystore**:

To sign APKs with a custom keystore, create a `.env` file in the project root:

```env
KEYSTORE_BASE64=<base64-encoded keystore>
KEYSTORE_PASS=<keystore password>
KEYSTORE_ALIAS=<keystore alias>
```

To encode an existing keystore:

```bash
base64 -w 0 my.keystore
```

On **GitHub Actions**, set `KEYSTORE_BASE64`, `KEYSTORE_PASS` and `KEYSTORE_ALIAS` as repository secrets under **Settings → Secrets and variables → Actions** instead of a `.env` file, as they are passed to the build automatically.

These secrets sign **Morphe** builds. Reseam builds use their own ECDSA keystore (`RESEAM_KEYSTORE_BASE64`/`RESEAM_KEYSTORE_PASS`, see the patchers section above).

If no keystore is configured, `morphe.keystore` is used as a fallback if it exists in the project root. If neither is present, the CLI signs with its built-in debug keystore. On **GitHub Actions** this means every release will have a different signature, making app updates **impossible**.

## 🤝 Contributing

1. 🐞 **Bug reports**:

For bugs in the **build script itself**, use the [Script Bug Report](https://github.com/krvstek/uni-apks/issues/new?template=script.yml) template. For bugs in **patched applications**, use the [Build Result Bug Report](https://github.com/krvstek/uni-apks/issues/new?template=build.yml) template.

2. **💡 Suggestions**:

Feature ideas belong in the [Discussions](https://github.com/krvstek/uni-apks/discussions) tab, as this keeps the issue tracker focused on bugs.

3. **🛠️ Pull Requests**:

Pull requests are welcome. AI-assisted contributions are accepted, but all changes must be manually reviewed before submitting, as you are responsible for every line you put your name on. I reserve the right to reject any contribution that does not align with the project's vision. By submitting a pull request, you agree to license your contribution under the terms of the GNU GPLv3 license.
