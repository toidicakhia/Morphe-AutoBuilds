"""Offline regression for APKMirror variant selection (Facebook 588 case).

CI renders the APKMirror release page through FlareSolverr, but the variant
rows for split bundles often omit the configured dpi range (they say "nodpi"),
which used to make the selector report "No variant found" and fall through to a
lower-quality mirror. These tests pin the graded matching behaviour.

Run with: python tests/test_apkmirror_variants.py
"""

import re
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import apkmirror  # noqa: E402

RELEASE = "https://www.apkmirror.com/apk/facebook-2/facebook/facebook-588-0-0-42-55-release/"
ARM64_PAGE = (
    "https://www.apkmirror.com/apk/facebook-2/facebook/facebook-588-0-0-42-55-arm64-download/"
)
V7_PAGE = (
    "https://www.apkmirror.com/apk/facebook-2/facebook/facebook-588-0-0-42-55-v7-download/"
)
ARM64_FILE = "https://www.apkmirror.com/final/facebook-arm64.apk"
V7_FILE = "https://www.apkmirror.com/final/facebook-v7.apk"

CONFIG = {
    "org": "facebook-2",
    "name": "facebook",
    "package": "com.facebook.katana",
    "type": "BUNDLE",
    "arch": "arm64-v8a",
    "dpi": "120-480dpi",
}


class FakeResponse:
    def __init__(self, status_code=200, html="", url="", headers=None):
        self.status_code = status_code
        self.content = html.encode("utf-8")
        self.text = html
        self.url = url
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _row(href, *cells):
    cells_html = "".join(f'<div class="table-cell">{cell}</div>' for cell in cells)
    return (
        f'<div class="table-row">{cells_html}'
        f'<a class="accent_color" href="{href}">Download</a></div>'
    )


def _release_html(*rows):
    header = _row("#", "Variant", "Arch", "Version")
    return (
        '<html><body><h1>Facebook 588.0.0.42.55</h1>'
        f'<div class="variants-table">{header}{"".join(rows)}</div>'
        "</body></html>"
    )


def _fake_cf_get(pages):
    def fake_get(url, **kwargs):
        if url in pages:
            return FakeResponse(html=pages[url], url=url)
        if url.endswith("-download/"):
            lowered = url.lower()
            code = re.search(r"code(\d+)", url)
            if code:
                tag = "code" + code.group(1)
            elif "a11" in lowered:
                tag = "a11"
            elif "a9" in lowered:
                tag = "a9"
            elif "arm64" in lowered:
                tag = "arm64"
            elif "v7" in lowered:
                tag = "v7"
            else:
                tag = "other"
            return FakeResponse(
                html=f'<html><body><a class="downloadButton" href="/go/{tag}">go</a></body></html>',
                url=url,
            )
        if "/go/" in url:
            tag = url.rstrip("/").rsplit("/", 1)[-1]
            return FakeResponse(
                html=(
                    '<html><body><a id="download-link" '
                    f'href="/final/facebook-{tag}.apk">get</a></body></html>'
                ),
                url=url,
            )
        return FakeResponse(status_code=404, url=url)

    return fake_get


def _resolve(config, release_html):
    with mock.patch.object(apkmirror, "get_build_number_for_version", lambda *a, **k: (None, None)), \
         mock.patch.object(apkmirror, "find_release_page_from_main", lambda *a, **k: RELEASE), \
         mock.patch.object(apkmirror, "_cf_get", _fake_cf_get({RELEASE: release_html})):
        return apkmirror.get_download_link("588.0.0.42.55", "facebook", dict(config))


def test_nodpi_bundle_rows_are_selected_on_type_and_arch():
    html = _release_html(
        _row("/apk/facebook-2/facebook/fb-588-arm64-download/", "Bundle", "arm64-v8a + armeabi-v7a", "nodpi", "Android 11+"),
        _row("/apk/facebook-2/facebook/fb-588-v7-download/", "Bundle", "armeabi-v7a", "nodpi", "Android 9+"),
    )
    link = _resolve(CONFIG, html)
    assert link and "arm64" in link, f"expected the arm64 variant, got {link}"


def test_relaxation_never_picks_a_lower_abi():
    # Only a 32-bit row exists; an arm64 build request must fail instead of
    # silently shipping the v7 variant.
    html = _release_html(
        _row("/apk/facebook-2/facebook/fb-588-v7-download/", "Bundle", "armeabi-v7a", "nodpi", "Android 9+"),
    )
    assert _resolve(CONFIG, html) is None


def test_type_mismatch_is_relaxed_as_a_last_resort():
    html = _release_html(
        _row("/apk/facebook-2/facebook/fb-588-arm64-download/", "APK", "arm64-v8a", "nodpi", "Android 11+"),
    )
    link = _resolve(CONFIG, html)
    assert link and "arm64" in link


def test_strict_dpi_match_is_still_preferred():
    html = _release_html(
        _row("/apk/facebook-2/facebook/fb-588-v7-download/", "Bundle", "armeabi-v7a", "120-480dpi", "Android 9+"),
        _row("/apk/facebook-2/facebook/fb-588-arm64-download/", "Bundle", "arm64-v8a", "120-480dpi", "Android 11+"),
    )
    link = _resolve(CONFIG, html)
    assert link and "arm64" in link


def test_newest_android_baseline_wins_for_the_same_abi():
    # Facebook ships one arm64 bundle per minimum Android version; the newer
    # packaging (which HushFacebook supports) must win even if listed second.
    html = _release_html(
        _row("/apk/facebook-2/facebook/fb-588-arm64-a9-download/", "Bundle", "arm64-v8a", "nodpi", "Android 9+"),
        _row("/apk/facebook-2/facebook/fb-588-arm64-a11-download/", "Bundle", "arm64-v8a", "nodpi", "Android 11+"),
    )
    link = _resolve(CONFIG, html)
    assert link and "facebook-a11.apk" in link, f"expected the Android 11+ bundle, got {link}"


def test_patch_declared_version_code_wins_over_row_order():
    # APKMirror lists several uploads for one version string; the patches were
    # built against 707615136, so that row must win over the first-listed one.
    from src import utils

    utils.remember_version_codes(
        "Most common compatible versions:\n\t588.0.0.42.55 "
        "[versionCodes: ARM64_V8A=707615136, ARMEABI_V7A=707615135] (123 patches)"
    )
    try:
        html = _release_html(
            _row(
                "/apk/facebook-2/facebook/fb-588-code707615019-download/",
                "Bundle", "arm64-v8a", "480dpi", "Android 11+", "707615019",
            ),
            _row(
                "/apk/facebook-2/facebook/fb-588-code707615136-download/",
                "Bundle", "arm64-v8a", "nodpi", "Android 11+", "707615136",
            ),
        )
        link = _resolve(CONFIG, html)
        assert link and "code707615136" in link, f"expected the patch build, got {link}"
    finally:
        utils.remember_version_codes("")


def test_cloudflare_fallback_does_not_solve_twice():
    """One APKMirror challenge must trigger one FlareSolverr solve, not four.

    When TRAWL_URL is unset (the CI setup), `_via_trawl` used to fall back to
    FlareSolverr itself and then `_via_flaresolverr` called it again, each with
    two internal attempts at ~45-60s each. That made every blocked APKMirror
    page cost ~4 minutes before falling back to another mirror.
    """
    import os
    from src import apkmirror, flaresolverr, trawl

    class Challenge:
        status_code = 403
        url = "https://www.apkmirror.com/apk/org/app/"
        text = "<title>Just a moment...</title>"
        content = text.encode("utf-8")
        headers = {"cf-mitigated": "challenge"}

    class FakeSession:
        def get(self, *args, **kwargs):
            return Challenge()

    solve_calls = []

    def fake_solve(url, timeout=60, attempts=2):
        solve_calls.append(url)
        return None

    previous_blocked = apkmirror._blocked_by_cloudflare
    try:
        with mock.patch.object(apkmirror, "session", FakeSession()), \
             mock.patch.object(trawl, "fetch", lambda *a, **k: None), \
             mock.patch.object(flaresolverr, "solve", fake_solve), \
             mock.patch.dict(os.environ, {"TRAWL_URL": ""}):
            try:
                apkmirror._cf_get(Challenge.url)
            except apkmirror.ApkMirrorBlocked:
                pass
            else:
                raise AssertionError("a challenge with no solver must raise ApkMirrorBlocked")
    finally:
        apkmirror._blocked_by_cloudflare = previous_blocked

    assert len(solve_calls) == 1, f"expected one FlareSolverr solve, got {len(solve_calls)}"


def test_constructed_release_url_avoids_challenged_search():
    """Older/pinned versions must use URL construction, not the search endpoint.

    Reddit 2026.40.0 is no longer on APKMirror's main listing, and the release
    search URL is Cloudflare-challenged even from a clean IP. Constructing
    /apk/redditinc/reddit/reddit-2026-40-0-release/ directly works.
    """
    main_url = "https://www.apkmirror.com/apk/redditinc/reddit/"
    release_url = "https://www.apkmirror.com/apk/redditinc/reddit/reddit-2026-40-0-release/"
    release_html = (
        '<html><body><h1>Reddit 2026.40.0</h1><div class="variants-table">'
        + _row(
            "/apk/redditinc/reddit/reddit-2026-40-0-release/reddit-2026-40-0-2-android-apk-download/",
            "Bundle", "arm64-v8a", "480-640dpi", "Android 10+", "2026.40.0",
        )
        + "</div></body></html>"
    )
    seen = []

    def fake_get(url, **kwargs):
        seen.append(url)
        if "post_type=app_release" in url or "searchtype=" in url:
            raise AssertionError(f"search endpoint must not be requested: {url}")
        if url == main_url:
            return FakeResponse(html="<html><body><h1>Reddit</h1></body></html>", url=url)
        if url == release_url:
            return FakeResponse(html=release_html, url=url)
        if url.endswith("-download/"):
            return FakeResponse(html='<a class="downloadButton" href="/go/x">go</a>', url=url)
        if "/go/" in url:
            return FakeResponse(
                html='<a id="download-link" href="/final/reddit.apk">get</a>',
                url=url,
            )
        return FakeResponse(status_code=404, url=url)

    config = {
        "org": "redditinc", "name": "reddit", "package": "com.reddit.frontpage",
        "type": "", "arch": "", "dpi": "",
    }
    apkmirror._main_page_cache.clear()
    try:
        with mock.patch.object(apkmirror, "_cf_get", fake_get):
            link = apkmirror.get_download_link("2026.40.0", "reddit", dict(config))
    finally:
        apkmirror._main_page_cache.clear()

    assert link == "https://www.apkmirror.com/final/reddit.apk", link
    assert release_url in seen


def test_challenged_main_page_still_tries_constructed_release_url():
    """A CF challenge on the main listing must not abort APKMirror for the app.

    Some apps' main pages are challenged while another URL (e.g. a release page)
    is fetchable. A single challenge used to set _blocked_by_cloudflare for the
    whole process and return None before URL construction ran.
    """
    from src import flaresolverr, trawl

    main_url = "https://www.apkmirror.com/apk/redditinc/reddit/"
    release_url = "https://www.apkmirror.com/apk/redditinc/reddit/reddit-2026-40-0-release/"
    release_html = (
        '<html><body><h1>Reddit 2026.40.0</h1><div class="variants-table">'
        + _row(
            "/apk/redditinc/reddit/reddit-2026-40-0-release/reddit-2026-40-0-2-android-apk-download/",
            "Bundle", "arm64-v8a", "480-640dpi", "Android 10+", "2026.40.0",
        )
        + "</div></body></html>"
    )
    challenge = FakeResponse(
        status_code=403,
        html="<title>Just a moment...</title>",
        url=main_url,
        headers={"cf-mitigated": "challenge"},
    )

    def fake_get(url, **kwargs):
        if url == main_url:
            return challenge
        if url == release_url:
            return FakeResponse(html=release_html, url=url)
        if url.endswith("-download/"):
            return FakeResponse(html='<a class="downloadButton" href="/go/x">go</a>', url=url)
        if "/go/" in url:
            return FakeResponse(
                html='<a id="download-link" href="/final/reddit.apk">get</a>',
                url=url,
            )
        return FakeResponse(status_code=404, url=url)

    config = {
        "org": "redditinc", "name": "reddit", "package": "com.reddit.frontpage",
        "type": "", "arch": "", "dpi": "",
    }
    apkmirror._main_page_cache.clear()
    try:
        with mock.patch.object(apkmirror, "_cf_get", fake_get), \
             mock.patch.object(trawl, "fetch", lambda *a, **k: None), \
             mock.patch.object(flaresolverr, "solve", lambda *a, **k: None):
            link = apkmirror.get_download_link("2026.40.0", "reddit", dict(config))
    finally:
        apkmirror._main_page_cache.clear()

    assert link == "https://www.apkmirror.com/final/reddit.apk", link
    assert apkmirror._blocked_by_cloudflare is False


def test_search_endpoints_never_use_browser_fallback():
    calls = []

    def fake_cf_get(url, allow_browser=True, **kwargs):
        calls.append((url, allow_browser))
        if "searchtype=" in url:
            raise apkmirror.ApkMirrorBlocked("APKMirror Cloudflare challenge")
        return FakeResponse(status_code=404, url=url)

    config = {"org": "o", "name": "n", "package": "p", "version": ""}
    apkmirror._main_page_cache.clear()
    with mock.patch.object(apkmirror, "_cf_get", fake_cf_get):
        assert apkmirror._search_release_page_from_main("1.0.0", config) is None

    search_calls = [(url, allow) for url, allow in calls if "searchtype=" in url]
    assert search_calls, "search should be attempted as last resort"
    assert all(allow is False for _, allow in search_calls)


def test_flaresolverr_bypass_syncs_user_agent_for_reuse():
    from src import flaresolverr, trawl

    class FakeCookies:
        def __init__(self):
            self.values = {}

        def set(self, name, value, domain=None):
            self.values[name] = value

    class FakeSession:
        def __init__(self):
            self.headers = {"User-Agent": "initial"}
            self.cookies = FakeCookies()
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(dict(self.headers))
            if len(self.calls) == 1:
                return FakeResponse(
                    status_code=403,
                    html="<title>Just a moment...</title>",
                    url=url,
                    headers={"cf-mitigated": "challenge"},
                )
            return FakeResponse(html="<html><body>ok</body></html>", url=url)

    fake_session = FakeSession()
    solve_calls = []

    def fake_solve(url, timeout=60, attempts=2):
        solve_calls.append(url)
        return {
            "html": "<html><body>solved</body></html>",
            "cookies": {"cf_clearance": "token"},
            "user_agent": "SolvedUA/1.0",
            "url": url,
        }

    previous_session = apkmirror.session
    previous_use_trawl = apkmirror._use_trawl
    try:
        apkmirror.session = fake_session
        apkmirror._use_trawl = False
        with mock.patch.object(trawl, "fetch", lambda *a, **k: None), \
             mock.patch.object(flaresolverr, "solve", fake_solve):
            first = apkmirror._cf_get("https://www.apkmirror.com/apk/a/")
            assert first.status_code == 200
            assert fake_session.headers["User-Agent"] == "SolvedUA/1.0"
            assert fake_session.cookies.values.get("cf_clearance") == "token"
            second = apkmirror._cf_get("https://www.apkmirror.com/apk/b/")
    finally:
        apkmirror.session = previous_session
        apkmirror._use_trawl = previous_use_trawl

    assert second.status_code == 200
    assert len(solve_calls) == 1, "solved cookies+UA must let the next request go direct"
    assert fake_session.calls[1]["User-Agent"] == "SolvedUA/1.0"


def test_fixed_app_configs_construct_the_canonical_release_urls():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    expectations = {
        "adguard": ("4.14.68", "https://www.apkmirror.com/apk/adguard-software-limited/adguard/adguard-for-android-4-14-68-release/"),
        "brave-browser": ("1.101.67", "https://www.apkmirror.com/apk/brave-software/brave-browser/brave-private-web-browser-vpn-1-101-67-release/"),
        "netmonster": ("5.5.0", "https://www.apkmirror.com/apk/michal-mrocek/netmonster/netmonster-5-5-0-release/"),
        "proton-pass": ("1.43.0", "https://www.apkmirror.com/apk/proton-technologies-ag/proton-pass-password-manager/password-manager-proton-pass-1-43-0-release/"),
        "proton-vpn": ("5.22.38.0", "https://www.apkmirror.com/apk/proton-technologies-ag/protonvpn-secure-and-free-vpn/proton-vpn-secure-fast-vpn-5-22-38-0-release/"),
        "speedtest": ("7.1.2", "https://www.apkmirror.com/apk/ookla/speedtest/speedtest-by-ookla-7-1-2-release/"),
        "telegram": ("13.4.6", "https://www.apkmirror.com/apk/telegram-fz-llc/telegram/telegram-13-4-6-release/"),
        "threads": ("458.0.0.54.164", "https://www.apkmirror.com/apk/instagram/threads-an-instagram-app/threads-458-0-0-54-164-release/"),
        "tiktok": ("48.3.3", "https://www.apkmirror.com/apk/tiktok-pte-ltd/tik-tok-including-musical-ly/tiktok-videos-shop-live-48-3-3-release/"),
        "truecaller": ("26.49.9", "https://www.apkmirror.com/apk/true-software-scandinavia-ab/truecaller-caller-id-block/truecaller-spam-call-blocker-26-49-9-release/"),
        "x-new": ("12.53.0-prod.01", "https://www.apkmirror.com/apk/x-corp/twitter/x-12-53-0-prod-01-release/"),
        "instagram": ("460.0.0.45.74", "https://www.apkmirror.com/apk/instagram/instagram-instagram/instagram-460-0-0-45-74-release/"),
        "pinterest": ("14.47.0", "https://www.apkmirror.com/apk/pinterest/pinterest-one-destination-for-a-world-of-inspiration/pinterest-14-47-0-release/"),
        "reddit": ("2026.40.0", "https://www.apkmirror.com/apk/redditinc/reddit/reddit-2026-40-0-release/"),
    }
    for app, (version, expected) in expectations.items():
        config = json.loads((root / "apps" / "apkmirror" / f"{app}.json").read_text())
        urls = apkmirror._constructed_release_urls(version, config)
        assert urls and urls[0] == expected, f"{app}: {urls[:3]}"


def test_version_ending_in_release_does_not_duplicate_suffix():
    config = {"org": "soundcloud", "name": "soundcloud-soundcloud", "release_prefix": "soundcloud-the-music-you-love"}
    urls = apkmirror._constructed_release_urls("2026.12.04-release", config)
    assert urls[0] == "https://www.apkmirror.com/apk/soundcloud/soundcloud-soundcloud/soundcloud-the-music-you-love-2026-12-04-release/"


def test_persisted_429_cooldown_skips_later_processes():
    import tempfile

    class FakeCookies:
        def __init__(self):
            self.values = {}

        def set(self, name, value, domain=None):
            self.values[name] = value

    class FakeSession:
        def __init__(self):
            self.headers = {}
            self.cookies = FakeCookies()
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append(url)
            return FakeResponse(status_code=429, html="", url=url)

    fake_session = FakeSession()
    previous_session = apkmirror.session
    previous_blocked = apkmirror._blocked_by_cloudflare
    previous_use_trawl = apkmirror._use_trawl
    with tempfile.TemporaryDirectory() as tmp:
        state = Path(tmp) / "apkmirror_cooldown.json"
        try:
            apkmirror.session = fake_session
            apkmirror._blocked_by_cloudflare = False
            apkmirror._use_trawl = False
            with mock.patch.object(apkmirror, "_cooldown_path", lambda: state), \
                 mock.patch.object(apkmirror.time, "sleep", lambda *_: None):
                try:
                    apkmirror._cf_get("https://www.apkmirror.com/apk/a/")
                except apkmirror.ApkMirrorBlocked:
                    pass
                else:
                    raise AssertionError("persistent 429 must raise ApkMirrorBlocked")
                assert state.exists()
                first_calls = len(fake_session.calls)
                # Simulate the next `python -m src` build process: the
                # in-process flag is reset, but the job-local cooldown stays.
                apkmirror._blocked_by_cloudflare = False
                try:
                    apkmirror._cf_get("https://www.apkmirror.com/apk/b/")
                except apkmirror.ApkMirrorBlocked:
                    pass
                else:
                    raise AssertionError("cooldown must block APKMirror for later builds")
                assert len(fake_session.calls) == first_calls
        finally:
            apkmirror.session = previous_session
            apkmirror._blocked_by_cloudflare = previous_blocked
            apkmirror._use_trawl = previous_use_trawl


def main():
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")


if __name__ == "__main__":
    main()
