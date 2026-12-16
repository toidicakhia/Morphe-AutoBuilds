"""Offline tests for APK identity derivation in scripts/cleanup_old_apks.py.

The identity prefix (everything before the final -v{version}) decides which
release assets are superseded older versions of a freshly uploaded APK.
Versions with letter suffixes (12.50.0-prod.01, 2026.12.03-release) must
still resolve to the same identity as their successors, or stale APKs
accumulate in the release forever; arch tokens (arm64-v8a / armeabi-v7a)
must not be mistaken for the version marker.

Run with: python tests/test_cleanup_old_apks.py
"""

import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
helpers = runpy.run_path(str(ROOT / "scripts" / "cleanup_old_apks.py"))
identity_prefix = helpers["identity_prefix"]


def test_plain_versions_share_identity():
    assert identity_prefix("youtube-arm64-v8a-morphe-v21.35.448.apk") == "youtube-arm64-v8a-morphe"
    assert identity_prefix("youtube-arm64-v8a-morphe-v20.26.46.apk") == "youtube-arm64-v8a-morphe"


def test_letter_suffixed_versions_share_identity():
    old = identity_prefix("x-new-universal-piko-patches-v12.48.1-prod.01.apk")
    new = identity_prefix("x-new-universal-piko-patches-v12.50.0-prod.01.apk")
    assert old == new == "x-new-universal-piko-patches"
    assert identity_prefix("soundcloud-universal-morphe-patches-v2026.12.03-release.apk") == (
        "soundcloud-universal-morphe-patches"
    )


def test_arch_tokens_are_not_the_version_marker():
    assert identity_prefix("facebook-armeabi-v7a-morphe-patches-v589.0.0.103.55.apk") == (
        "facebook-armeabi-v7a-morphe-patches"
    )
    assert identity_prefix("youtube-music-arm64-v8a-morphe-v9.35.54.apk") == (
        "youtube-music-arm64-v8a-morphe"
    )


def test_arches_have_distinct_identities():
    ids = {
        identity_prefix("facebook-arm64-v8a-morphe-patches-v589.0.0.103.55.apk"),
        identity_prefix("facebook-armeabi-v7a-morphe-patches-v589.0.0.103.55.apk"),
        identity_prefix("facebook-universal-morphe-patches-v589.0.0.103.55.apk"),
    }
    assert len(ids) == 3


def test_no_version_marker_falls_back_to_stem():
    assert identity_prefix("hush-unpacker-0.28.0.apk") == "hush-unpacker-0.28.0"
    assert identity_prefix("some-tool.apk") == "some-tool"


def test_identity_is_case_insensitive():
    assert identity_prefix("YouTube-Universal-Morphe-V21.35.448.APK") == "youtube-universal-morphe"
