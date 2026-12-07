## [nvbangg/builder-for-morphe](https://github.com/nvbangg/builder-for-morphe)

<div align="center">

[![Typing SVG](https://readme-typing-svg.demolab.com/?font=Google+Sans&size=25&duration=3000&pause=2000&color=&center=true&vCenter=true&random=false&width=550&lines=%F0%9F%93%A6+Build+APKs+from+Morphe+patch+sources)](#-build-your-own-apks)<br>
You can use [this repository](https://github.com/nvbangg/builder-for-morphe) to automatically build patched APKs from [Morphe](https://morphe.software) patch sources on every new update.

</div>

<details>
<summary id="features"><b>🔥 Features</b></summary>

- 🚀 **Easy to use:** easily [build your own APKs](#-build-your-own-apks) just by customizing [`config.toml`](config.toml) (no extra setup required).
- 🧩 **Many pre-configured apps:** just set `enabled = true` for the apps you want.
- 🏗️ **Template support:** use this repository as a [template](https://github.com/new?template_name=builder-for-morphe&template_owner=nvbangg) for private builds or personal development.
- 🔁 **[Automatic upstream sync](CONTRIBUTING.md#-sync-upstream):** pull in bug fixes and new features while still preserving your own configuration.
- 🌱 **Root and non-root builds:** every app as an installable APK and, where the app supports it, as a Magisk / KernelSU / APatch module ([details](CONTRIBUTING.md#%EF%B8%8F-configuration)).
- 🔄 **Auto-updates:** supports automatic updates through [Obtainium](https://github.com/ImranR98/Obtainium) using releases from your own fork.
- ✨ **And much more!**
</details>

## 🤖 Build Your Own APKs

1. 🍴 `Fork` [this repo](https://github.com/nvbangg/builder-for-morphe) (don't forget to ⭐ `Star` and 👀 `Watch` it)
   - ⚙️ **[Optional]** Customize the apps you want in [`config.toml`](config.toml)
2. 🚀 Run the [CI workflow](../../actions/workflows/ci.yml) (make sure workflows are enabled first)
3. ⬇️ Download your APKs from [Releases](../../releases)

<details>
<summary><b>⬇️ Step-by-step Visual Guide</b></summary>
<br>

<div align="center">

<img src="images/guide-1.png" width="450" />
<img src="images/guide-2.png" width="450" />
<img src="images/guide-3.png" width="450" />
<img src="images/guide-4.png" width="450" />
<img src="images/guide-5.png" width="450" />
<img src="images/guide-6.png" width="450" />
<img src="images/guide-7.png" width="450" />
<img src="images/guide-8.png" width="450" />
<img src="images/guide-9.png" width="450" />

</div>
</details>

## 📚 Documentation & Contributing

<details>
<summary><b>🔄 Obtainium Setup Visual Guide</b></summary>
<br>

In step 3, enter the APK prefix (e.g. `youtube`, `yt-music`, `x-twitter`, etc.) to filter the app you want.

<div align="center">

<img src="images/obtainium-guide.png" width="450" />

</div>
</details>

For full configuration reference, setup and contributing guide, see [CONTRIBUTING.md](CONTRIBUTING.md).

For all Morphe resources, patch bundles and community projects, visit [nvbangg/awesome-morphe](https://github.com/nvbangg/awesome-morphe).

### 🧩 Patchers & third-party tools

The builder picks the patcher from the files a patch release ships (`patcher = "auto"`): Morphe for `.mpp` bundles, Reseam for `.reseam` bundles. See [CONTRIBUTING.md](CONTRIBUTING.md#-configuration) for details. These tools are downloaded unmodified from their official releases at build time and run as separate programs.

| Tool | Used for | Official links | License |
|:----:|:--------:|:--------------:|:-------:|
| **Morphe** | Morphe CLI (`morphe-desktop-*-all.jar`) for `.mpp` patch bundles | [morphe.software](https://morphe.software) · [MorpheApp/morphe-desktop](https://github.com/MorpheApp/morphe-desktop) · [Documentation](https://github.com/MorpheApp/morphe-documentation) | GPL-3.0 |
| **Reseam** | Reseam CLI (`reseam-linux-x64`) for `.reseam` patch bundles (e.g. anddea v5+) | [reseam.app](https://reseam.app) · [reseam/reseam](https://github.com/reseam/reseam) · [CLI docs](https://reseam.app/docs) ([source](https://github.com/reseam/reseam/tree/main/crates/cli/docs)) | AGPL-3.0-or-later (+ [NOTICE](https://github.com/reseam/reseam/blob/main/NOTICE)) |
| **anddea patches** | ReVanced Extended patches (Morphe up to v4.x, Reseam from v5.0.0) | [anddea/revanced-patches](https://github.com/anddea/revanced-patches) | GPL-3.0 |
| **RVX patches (lavinhoque33 fork)** | ReVanced Extended patches for YouTube / YT Music used by this config (Morphe `.mpp`, root-mount compatible) | [lavinhoque33/revanced-patches](https://github.com/lavinhoque33/revanced-patches) | GPL-3.0 |
| **Gboard patches** | Gboard patches used by this config (Morphe `.mpp`) | [jasonwu1994/Gboard-patches](https://github.com/jasonwu1994/Gboard-patches) | GPL-3.0 |
| **smali / baksmali** | Rewrites root module code for `root-bridge` (downloaded from Maven Central, SHA-256 pinned) | [JesusFreke/smali](https://github.com/JesusFreke/smali) | BSD-3-Clause |
| **Hushfacebook** | Facebook patches used by this config (Morphe `.mpp`) | [SysAdminDoc/Hushfacebook](https://github.com/SysAdminDoc/Hushfacebook) | GPL-3.0 |
| **Telethon** | Uploading files over 50 MB to Telegram (MTProto) | [telethon.dev](https://telethon.dev) · [Docs](https://docs.telethon.dev) · [Source (Codeberg)](https://codeberg.org/Lonami/Telethon) | MIT |
| **Telegram API** | `TG_API_ID` / `TG_API_HASH` for Telethon | [my.telegram.org](https://my.telegram.org) · [Creating your Telegram application](https://core.telegram.org/api/obtaining_api_id) · [Bot API](https://core.telegram.org/bots/api) | - |

---

## ℹ️ About

<div align="center"><i>

Maintained with ❤️ by **[@nvbangg](https://github.com/nvbangg)** (syncing upstream from [krvstek/uni-apks](https://github.com/krvstek/uni-apks) with the changes mentioned in the [Features](#features) section)  
⭐ Star [this repository](https://github.com/nvbangg/builder-for-morphe) if you find it useful!

</i></div>

<details>
<summary><h3>⚖️ License & Copyright</h3></summary>

This project is open-source and distributed under the **[GNU GPLv3](LICENSE)** license. You are free to use, modify, and redistribute this software, but you **must** keep all original and new copyright notices intact.

> **Copyright (C) 2026 [nvbangg](https://github.com/nvbangg)** (for all [modifications](https://github.com/nvbangg/builder-for-morphe/commits/main/?author=nvbangg) by nvbangg in [builder-for-morphe](https://github.com/nvbangg/builder-for-morphe), and those in [contributions](https://github.com/krvstek/uni-apks/commits/main/?author=nvbangg) and [co-authored commits](https://github.com/search?q=repo%3Akrvstek%2Funi-apks+Co-authored-by%3A+nvbangg&type=commits))  
> **Copyright (C) 2026 [krvstek](https://github.com/krvstek)** (for the original [uni-apks](https://github.com/krvstek/uni-apks) codebase)  
> **Authors:** See the list of [Contributors](https://github.com/nvbangg/builder-for-morphe/graphs/contributors) for their source code contributions, and see [icons/README.md](icons/README.md) for asset sources.

</details>

<details>
<summary><h3>⚠️ Disclaimer</h3></summary>

- [This project](https://github.com/nvbangg/builder-for-morphe) is not affiliated with [Morphe](https://morphe.software/), [Reseam](https://reseam.app), [Telegram](https://telegram.org) or any authors mentioned here.
- This project is intended for educational and research purposes only, and is not responsible for any issues arising from its use.
- This repository does not provide pre-patched APKs; it is only a tool to conveniently use publicly available patch bundles via GitHub Actions to ensure security and transparency.
</details>
