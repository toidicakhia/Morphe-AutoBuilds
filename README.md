<div align="center">

# 🔧 Morphe AutoBuilds — toidicakhia fork

[![Build](https://img.shields.io/github/actions/workflow/status/toidicakhia/Morphe-AutoBuilds/patch.yml?label=Build&style=for-the-badge&color=2ea44f)](https://github.com/toidicakhia/Morphe-AutoBuilds/actions/workflows/patch.yml)
[![Python Version](https://img.shields.io/badge/Python-3.11%2B-blue?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Latest release](https://img.shields.io/github/v/release/toidicakhia/Morphe-AutoBuilds?label=Latest%20release&style=for-the-badge&color=blue)](https://github.com/toidicakhia/Morphe-AutoBuilds/releases/tag/latest)

<p align="center">
  <strong>Config-driven patch builds for Android — 24 curated apps, single-job GitHub workflow</strong>
</p>

<p align="center">
A Python pipeline that downloads stock APKs from multiple mirrors, applies
community Morphe/ReVanced patch bundles, strips unused ABIs, and signs the
results with a consistent keystore — ready to install on non-rooted devices.
Built APKs are published to the fork's
<a href="https://github.com/toidicakhia/Morphe-AutoBuilds/releases/tag/latest">GitHub <code>latest</code> release</a>.
</p>

</div>

---

## 📦 Downloads

Pre-built APKs live in the [**`latest` release**](https://github.com/toidicakhia/Morphe-AutoBuilds/releases/tag/latest)
alongside a `manifest.json` describing every entry (app, source, arch,
version, filename). Pick the APK matching your device architecture:

* `universal` — one APK for every device
* `arm64-v8a` — 64-bit ARM only (most modern phones)
* `armeabi-v7a` — 32-bit ARM only

> ⚠️ These APKs are signed with this repo's public keystore (`keystore/public.jks`,
> password `public`). They will **not** update stock installs — uninstall the
> stock app first. GmsCore/MicroG is required for patched YouTube/YouTube Music
> to sign in.

---

## 📱 Supported apps (24)

Curated in [`patch-config.json`](patch-config.json). Architecture matrix in
[`arch-config.json`](arch-config.json) (apps not listed there build `universal`).

| App | Patch source | Architectures |
|---|---|---|
| TikTok | `hushfeed` (SysAdminDoc) | universal |
| YouTube | `morphe` | universal |
| YouTube Music | `morphe` | arm64-v8a, armeabi-v7a |
| Reddit | `morphe` | universal |
| Instagram | `hushgram` (SysAdminDoc) | arm64-v8a, armeabi-v7a |
| Pinterest | `hushpinterest` (SysAdminDoc) | universal |
| SoundCloud | `2kshoka` | universal |
| Facebook | `hushfacebook` (SysAdminDoc) | arm64-v8a, armeabi-v7a |
| Messenger | `hushmessenger` (SysAdminDoc) | arm64-v8a, armeabi-v7a |
| Pixiv | `piracola` | universal |
| Proton VPN | `hxreborn` | universal |
| Threads | `hushthreads` (SysAdminDoc) | arm64-v8a |
| Telegram | `rahul9999xda` | universal |
| Document Scanner | `paresh` | universal |
| Windscribe | `rushiranpise-dev` | universal |
| X (Twitter) | `piko-dev` | universal |
| AdGuard | `rushiranpise-dev` | universal |
| Proton Mail | `hxreborn` | universal |
| Proton Pass | `hxreborn` | universal |
| NetMonster | `toidicakhia` | universal |
| Speedtest | `rushiranpise-dev` | universal |
| Truecaller | `heval` | universal |
| Brave Browser | `dh6k` | universal |
| ES File Explorer | `rushiranpise-dev` | universal |

Per-app patch inclusions/exclusions live in `patches/<app>-<source>.txt`
(`+` force-include, `-` exclude; missing file = bundle defaults).

---

## ✨ Key features

* **Fully automated, single job.** One GitHub Actions job
  ([`.github/workflows/patch.yml`](.github/workflows/patch.yml)) runs the
  incremental planner, builds only what changed, and publishes to GitHub
  Releases. Runs daily at 06:00 UTC (13:00 ICT) via `schedule`, or manually
  from the Actions tab; use `force_full_rebuild` to rebuild everything, or
  `app_name`/`source`/`arch`/`version` for a one-off manual build.
* **Multi-source downloads.** APKMirror → APKPure → Aptoide → Uptodown →
  APKCombo/APKFab/androidapksbox, with automatic failover. Uptodown resolves
  through its mobile API (not behind the Turnstile challenge); APKMirror
  challenges fall back to FlareSolverr. See
  [Uptodown downloads](#uptodown-downloads-mobile-api).
* **Patch-compatible versions only.** The builder asks the patch CLI which app
  versions it supports and downloads those — never the store's latest blindly
  (that ships silently unpatched). If mirrors only offer a different
  `versionCode` build than the patches declare, the build fails loudly with
  the reason instead of producing a 0-patch APK.
* **ABI policy.** `universal → arm64-v8a → armeabi-v7a` preference order with
  fallback; wrong-ABI downloads are rejected, never shipped mislabelled.
  Split bundles (`.apkm`/`.xapk`/`.apks`) are merged with APKEditor before
  patching.
* **Play Store update protection.** TikTok / X builds get
  `android:versionCode = 2147483647` so Play doesn't offer stock updates over
  them ([details](#play-store-update-protection)).
* **Incremental releases.** [`scripts/check_app_updates.py`](scripts/check_app_updates.py)
  rebuilds an app only when its patch source changed, the patches declared a
  newer supported version, or (for version-agnostic bundles) the store shipped
  a newer app. Superseded APKs are pruned from the release on publish.
* **Local builds.** `scripts/build_all_local.sh` builds everything locally
  into `release-apks/` with per-build records for manifest regeneration.

---

## 🗂 Repository structure

```text
Morphe-AutoBuilds/
├── .github/workflows/
│   └── patch.yml            # Single-job build + GitHub release publish
├── apps/                    # Per-app download configs per mirror
│   ├── apkmirror/  apkpure/  uptodown/  aptoide/  apkcombo/  apkfab/  androidapksbox/
├── patches/                 # Per-app patch include/exclude rules (<app>-<source>.txt)
├── sources/                 # Patch-bundle sources (GitHub/GitLab/Codeberg releases)
├── src/                     # Build engine (downloader, mirrors, patcher, signing)
│   ├── __main__.py          # Build loop: download → merge → patch → strip → sign
│   ├── downloader.py        # Version/ABI selection policy, tool downloads
│   ├── utils.py             # versionCode parsing, zipalign, APK repair
│   └── play_updates.py      # Play Store update protection
├── scripts/
│   ├── check_app_updates.py # Incremental planner + manifest
│   ├── github_publish_release.py
│   ├── cleanup_old_apks.py  # Prune superseded versions from the release
│   ├── merge_manifest.py / record_build.py
│   └── build_all_local.sh   # Full local rebuild
├── keystore/public.jks      # Signing keystore (public, password: public)
├── arch-config.json         # Per-app architecture matrix
├── patch-config.json        # Curated app list (app_name + source)
└── requirements.txt
```

Tests live in [`tests/`](tests/) — offline regression suites for the planner,
versionCode handling, ABI fallback, Uptodown API, and Play-update protection:
`python -m pytest tests/ -q` (65 tests).

---

## ⚙️ Configuration

### 1. App selection — `patch-config.json`

```json
{ "patch_list": [ { "app_name": "youtube", "source": "morphe" } ] }
```

### 2. Architecture matrix — `arch-config.json`

Only apps needing split builds are listed; everything else builds `universal`.

```json
[ { "app_name": "youtube-music", "source": "morphe", "arches": ["arm64-v8a", "armeabi-v7a"] } ]
```

### 3. Download configs — `apps/<mirror>/<app>.json`

```json
{
  "org": "google-inc", "name": "youtube", "type": "APK",
  "arch": "universal", "dpi": "nodpi",
  "package": "com.google.android.youtube", "version": ""
}
```

* `"version": ""` = track latest patch-compatible version. A pinned version
  (e.g. `"21.35.448"`) builds exactly that; keep pins in sync across mirrors.
* Optional fork extensions: `"variant_require"` / `"variant_exclude"` /
  `"version_code"` (APKMirror), `"disabled": true` (skip a mirror for an app).

### 4. Patch selections — `patches/<app>-<source>.txt`

```text
+ Hide ads
- Custom branding
```

Lines starting with `#` are comments. Inline options pass through:
`+ Patch name {key=value}` → `-e "Patch name" -Okey=value`.

### 5. Patch-bundle sources — `sources/<source>.json`

Each source lists the patch bundle (`.mpp`) and the CLI jar to fetch from its
latest (or pinned `dev`) release on GitHub/GitLab/Codeberg.

### When an app cannot be built

Patch authors name the exact build they support (`versionCodes: …`). Mirrors
often publish a *different* upload under the same version string, and some patch
sources drop apps entirely. Neither is a pipeline defect, so:

* the auto (incremental) run **skips** that app with a `⚠️ SKIPPED <app>: …`
  block naming the required versionCode and what each source offered, keeps
  the previously published APK in place (and its old source signature, so the
  next run retries it), and the job still succeeds;
* manual single-app builds run with `STRICT_BUILD=true`, so the job fails
  when you ask for one app and it cannot be produced.

This means a red build now means a real pipeline problem, not upstream churn.

### Update detection

Patches-only policy: `scripts/check_app_updates.py` rebuilds an app **only
when its patch source changed** — the signature over the release tag/date/
assets flips — plus structural cases (new entry, no APK recorded, legacy
manifest missing `built_version`) and `force_full_rebuild`. App-version
signals alone (store-latest bumps, patches-list target bumps, config pin
edits) never trigger a rebuild: a patch release that adds support for a newer
app version flips the signature anyway. The patching CLI jar itself is
excluded from the signature by default (it ships several releases a day; set
`TOOL_SIGNATURE=minor|exact` to track it).

Pinned-version apps never rebuild from store bumps alone.

Publishing is GitHub-only: `scripts/github_publish_release.py` uploads to
the `latest` GitHub release and cleans up identity-based — a rebuilt
app/arch supersedes its older versions, untouched apps stay. (Upstream's
GitLab/Codeberg publishing workflows and scripts were removed from this
fork; GitLab/Codeberg remain supported only as patch-bundle *download*
sources, e.g. `paresh`.)


### ABI selection policy

Preference order `universal → arm64-v8a → armeabi-v7a`
(`src/downloader.py: ARCH_PRIORITY`/`fallback_arches`, build loop in
`src/__main__.py`). Explicit `arch-config.json` entries are honoured first;
a `universal` request for an ABI-split app (e.g. Facebook) builds the
configured ABIs instead of shipping a mislabelled APK. When a mirror
publishes several builds per version, the patch-declared `versionCode`
wins. Offline regression: `python tests/test_arch_fallback.py`.

### Uptodown downloads (mobile API)

Uptodown's website flow sits behind Cloudflare Turnstile, which shared CI IPs
cannot pass. Downloads resolve through the same anonymous API the official
app uses (as Obtainium does): `POST /eapi/auth/token` (HMAC-signed) →
`GET /eapi/apps/<code>/file/<id>/downloadUrl`. Implementation:
[`src/uptodown_api.py`](src/uptodown_api.py). Credentials are overridable via
`UPTODOWN_API_CLIENT_VERSION`, `UPTODOWN_API_HMAC_KEY`,
`UPTODOWN_API_USER_AGENT`, `UPTODOWN_API_HOST`. Regression:
`python tests/test_uptodown_api.py`.

### Play Store update protection

TikTok, Twitter and X builds set `android:versionCode` to `2147483647`
before alignment/signing, matching Morphe's **Disable Play Store updates**
patch. Package id, `versionName`, patch selection and signing key are
unchanged. It stops ordinary higher-version Play offers; it is not a
root-level detach. Returning to a stock/lower-versionCode build requires
uninstalling first. Requires a `zipalign` build with 16 KB page support
(`-P 16`) beside `apksigner`; older tools fall back to `-p`. Regression:
`python tests/test_play_updates.py`.

### Version identity (versionCode)

Mirrors publish several uploads under one version *name*. The patch CLI
declares exact builds (`[versionCodes: ARM64_V8A=…]`); downloads whose
`versionCode` differs are rejected with a logged reason and the next source
is tried. `src/utils.py:read_version_code` reads standalone APKs and the base
APK inside bundles. Regression: `python tests/test_version_code.py`.

---

## 🚀 Local builds

### Prerequisites

* Python 3.11+
* Java runtime (JRE 21)
* Android SDK build-tools (`apksigner`, `zipalign`) on `PATH`
  (16 KB-page `zipalign` preferred; older `-p` fallback included)
* `zip` utility

### Single app

```bash
venv/bin/pip install -r requirements.txt   # or: source venv/bin/activate
export APP_NAME=youtube SOURCE=morphe        # ARCH=arm64-v8a|armeabi-v7a|universal (optional)
python -m src
```

Output: `<app>-<arch>-<bundle>-v<version>.apk` in the repo root, signed with
`keystore/public.jks`.

### Full local rebuild + publish

```bash
bash scripts/build_all_local.sh    # builds every configured app → release-apks/
# then publish to the GitHub latest release:
GH_REPO=toidicakhia/Morphe-AutoBuilds GH_TOKEN=$(gh auth token) GITHUB_REPOSITORY=toidicakhia/Morphe-AutoBuilds \
  python scripts/merge_manifest.py # (if new_manifest.json present)
GH_REPO=toidicakhia/Morphe-AutoBuilds GH_TOKEN=$(gh auth token) GITHUB_REPOSITORY=toidicakhia/Morphe-AutoBuilds \
  python scripts/github_publish_release.py --apks-dir release-apks
```

> ⚠️ `gh` resolves the default repo from the `upstream` remote in some
> checkouts. Always pin `GH_REPO=toidicakhia/Morphe-AutoBuilds` when
> publishing so assets go to this fork, not upstream.

### GitHub Actions

`.github/workflows/patch.yml` ("Build") runs **daily at 06:00 UTC**
(13:00 ICT, `schedule` cron) plus manual dispatch:

* leave `app_name` empty for the auto (incremental planner) build;
  tick `force_full_rebuild` to rebuild everything;
* set `app_name` + `source` (+ optional `version`/`architecture`) for a
  manual single build, optionally replacing the APK in the `latest` release.

---

## 🔀 Fork notes

This is a curated fork of [RookieEnough/Morphe-AutoBuilds](https://github.com/RookieEnough/Morphe-AutoBuilds).
It keeps a deliberately small app list (24 apps), the SysAdminDoc `Hush*`
patch sources for Meta apps, `variant_require` mirror pinning, safe input
filenames for colon-containing APK names, Instagram stored native libs, and
the single-job GitHub workflow (no GitLab publishing). Upstream engine fixes
(versionCode-aware downloads, ABI fallback, Uptodown mobile API) are merged
in regularly:

```bash
git fetch upstream
git merge upstream/main   # resolve, keeping this fork's app list + workflow
```

---

## ⚠️ Disclaimer & legal

This repository is build automation only: it contains **no APKs, binaries, or
copyrighted media**. Builds are produced locally/in CI from third-party
sources for personal, educational use. Not affiliated with the Morphe team or
any app publisher. You are responsible for complying with the licences/ToS of
the apps and patch sources you use. Use at your own risk; experimental
features may break in app updates.

---

<div align="center">

**Built APKs: [toidicakhia/Morphe-AutoBuilds → latest release](https://github.com/toidicakhia/Morphe-AutoBuilds/releases/tag/latest)**

</div>
