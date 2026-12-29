import os
import re
import json
import time
import logging
from pathlib import Path
from bs4 import BeautifulSoup
from urllib.parse import quote
from src import session, utils

base_url = "https://www.apkmirror.com"
_blocked_by_cloudflare = False
_use_trawl = False
_main_page_cache: dict[str, tuple[int, bytes]] = {}


class ApkMirrorBlocked(RuntimeError):
    """APKMirror declined this runner before it served an application page."""


# A persistent 429 from APKMirror is remembered across the separate build
# processes of one job so every remaining app does not repeat the 15s backoff
# only to be rate-limited again. The state file is job-local (.cache/).
_DEFAULT_COOLDOWN_FILE = ".cache/apkmirror_cooldown.json"
_DEFAULT_COOLDOWN_SECONDS = 600


def _cooldown_path() -> Path:
    return Path(os.environ.get("APKMIRROR_STATE_FILE", "").strip() or _DEFAULT_COOLDOWN_FILE)


def _cooldown_seconds() -> float:
    raw = os.environ.get("APKMIRROR_COOLDOWN_SECONDS")
    if raw is None or not raw.strip():
        return float(_DEFAULT_COOLDOWN_SECONDS)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return float(_DEFAULT_COOLDOWN_SECONDS)


def _in_rate_limit_cooldown() -> bool:
    try:
        data = json.loads(_cooldown_path().read_text(encoding="utf-8"))
        return float(data.get("until", 0)) > time.time()
    except Exception:
        return False


def _record_rate_limit_cooldown() -> None:
    seconds = _cooldown_seconds()
    if seconds <= 0:
        return
    path = _cooldown_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"until": time.time() + seconds}), encoding="utf-8")
        os.replace(tmp, path)
        logging.warning(
            "APKMirror rate-limit cooldown active for %ds; later builds will skip APKMirror",
            int(seconds),
        )
    except Exception as exc:
        logging.debug("Could not save APKMirror cooldown state: %s", exc)


def _app_slug_candidates(config: dict) -> list[str]:
    """Return the small set of valid-looking APKMirror app slugs to try.

    On APKMirror the publisher slug and app slug are sometimes identical
    (for example ``/apk/pinterest/pinterest/``), while a human-readable app
    title can be much longer.  Trying the publisher as a final fallback fixes
    those genuine 404s without a site-wide search or browser automation.
    """
    candidates = [
        config.get("app_slug"),
        config.get("name"),
        config.get("org"),
    ]
    return list(dict.fromkeys(slug for slug in candidates if slug))


def _cf_get(url, allow_browser: bool = True, **kwargs):
    """Fetch with Cloudflare handling via the CI browser service.

    When APKMirror serves a Turnstile challenge, route the request through
    trawl (the browser-rendering service already in CI). Once a challenge is
    seen, stay in trawl mode for the rest of the build instead of abandoning
    APKMirror: cookies from the rendered page are reused, and trawl is used
    again if a later request gets challenged.

    `allow_browser=False` skips trawl/FlareSolverr for endpoints that are
    known to be challenged (APKMirror's search URLs) so a direct 403 fails
    fast instead of paying a 45-60s browser solve.
    """
    global _blocked_by_cloudflare, _use_trawl
    if _blocked_by_cloudflare or _in_rate_limit_cooldown():
        raise ApkMirrorBlocked("APKMirror blocked this runner earlier in the build")

    kwargs.setdefault("timeout", 20)

    def _via_trawl():
        """Render the page through trawl (the optional CI browser service) and sync cookies.

        This used to fall back to FlareSolverr when trawl was absent, duplicating
        the FlareSolverr attempt below: one challenge cost four solves (~4 min).
        Keep trawl-only here; `_via_flaresolverr` owns the FlareSolverr path.
        """
        from src import trawl

        rendered = trawl.fetch(url)
        if rendered:
            for name, value in rendered.cookies.items():
                session.cookies.set(name, value, domain=".apkmirror.com")
            ua = getattr(rendered, "user_agent", None)
            if ua:
                session.headers["User-Agent"] = ua
            logging.info("APKMirror page obtained through the CI browser service")
            return rendered
        return None

    def _via_flaresolverr():
        """Render the page through FlareSolverr (started by the CI workflows).

        The workflows already run FlareSolverr for the other providers, so use
        it as the second browser fallback when APKMirror serves a challenge.
        Its cookies are synced so the following page requests can go direct.
        """
        from src import flaresolverr

        result = flaresolverr.solve(url, timeout=60)
        if not result or not result.get("html"):
            return None
        html = result["html"]
        # FlareSolverr can report success while still returning the challenge
        # page (for example when the IP stays blocked). Never treat that as
        # content: the caller would cache "Just a moment..." as a release page.
        lowered = html.lower()
        if any(
            marker in lowered
            for marker in ("just a moment", "attention required", "verify you are human")
        ):
            logging.debug("FlareSolverr returned a challenge page for %s", url)
            return None
        cookies = result.get("cookies") or {}
        for name, value in cookies.items():
            session.cookies.set(name, value, domain=".apkmirror.com")
        # cf_clearance is bound to the User-Agent that solved the challenge.
        # Keep the session's UA in sync (as _via_trawl does) so subsequent
        # direct requests reuse the clearance instead of being challenged again.
        ua = result.get("user_agent")
        if ua:
            session.headers["User-Agent"] = ua
        logging.info("APKMirror page obtained through FlareSolverr")
        return flaresolverr.FlareSolverrResponse(
            url=result.get("url") or url,
            html=result["html"],
            cookies=cookies,
            user_agent=ua,
        )

    def _is_challenge(response) -> bool:
        if response.status_code != 403:
            return False
        body = response.text[:2000].lower()
        return response.headers.get("cf-mitigated") == "challenge" or "cloudflare" in body

    # If a previous request needed trawl, try direct first (cookies may hold),
    # then fall back to trawl without giving up on APKMirror.
    if _use_trawl:
        response = session.get(url, **kwargs)
        if not _is_challenge(response):
            return response
        if allow_browser:
            try:
                rendered = _via_trawl()
                if rendered:
                    return rendered
            except Exception as exc:
                logging.debug("APKMirror browser-service retry failed: %s", exc)

    response = session.get(url, **kwargs)
    for backoff in (5, 10):
        if response.status_code != 429:
            break
        delay = min(max(int(response.headers.get("Retry-After") or backoff), backoff), 15)
        logging.info(f"APKMirror rate-limited (429) on {url}; retrying in {delay}s")
        time.sleep(delay)
        response = session.get(url, **kwargs)
    if response.status_code == 429:
        _blocked_by_cloudflare = True
        _record_rate_limit_cooldown()
        logging.warning("APKMirror persisted in rate-limiting (429); skipping APKMirror for this build")
        raise ApkMirrorBlocked("APKMirror rate-limited (429)")
    if _is_challenge(response):
        if not allow_browser:
            logging.info(
                "APKMirror challenged %s (browser fallback disabled for this URL)",
                url,
            )
            raise ApkMirrorBlocked("APKMirror Cloudflare challenge")
        # CI jobs provide browser services: trawl (optional, TRAWL_URL) and
        # FlareSolverr (the service the workflows already start for the other
        # providers). Try them instead of giving up on APKMirror: the correct
        # build for apps such as Facebook is only served here, while the
        # fallback mirrors may only have a different upload of that version.
        # Each service is tried once: flaresolverr.solve() already retries
        # internally and puts repeatedly failing hosts in a cooldown, so a
        # hopeless challenge costs one solve instead of minutes per build.
        for label, browser in (("trawl", _via_trawl), ("FlareSolverr", _via_flaresolverr)):
            try:
                rendered = browser()
            except Exception as exc:
                logging.debug("APKMirror %s fallback failed: %s", label, exc)
                rendered = None
            if rendered:
                if label == "trawl":
                    _use_trawl = True
                return rendered
        logging.warning(
            "APKMirror served a Cloudflare challenge for %s and no browser "
            "service could fetch the page; skipping this page.",
            url,
        )
        raise ApkMirrorBlocked("APKMirror Cloudflare challenge")
    return response

def extract_base_version(version: str) -> str:
    """Extract base version from CLI version string which may include variant.
    
    E.g., "18.0.3.954559732-release-arm64-v8a" -> "18.0.3.954559732"
          "351.11 - Stable" -> "351.11"
    """
    cleaned = (version or "").strip()
    m = re.match(
        r'^(\d[\d.]*\d(?:\(\d+\)|\s+build\s+\d+)?)(?:\s*-\s*(?:stable|release|beta|alpha|arm64|armeabi|universal|x86|noarch|dpi).*)?$',
        cleaned,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip()
    # Fallback: split on known variant markers
    for marker in [' - stable', '-release-', '-beta-', '-alpha-', '-arm64', '-armeabi', '-universal-', '-x86', '-noarch']:
        if marker in cleaned.lower():
            idx = cleaned.lower().find(marker)
            return cleaned[:idx].strip()
    return cleaned


def _get_main_page(main_url: str) -> tuple[int, bytes]:
    """Fetch an app main page once per build process (shared across arches)."""
    if main_url in _main_page_cache:
        return _main_page_cache[main_url]
    try:
        response = _cf_get(main_url)
    except ApkMirrorBlocked:
        # Remember the blocked page for the rest of the process so the same
        # challenge is not requested again for every ABI/build attempt.
        _main_page_cache[main_url] = (0, b"")
        raise
    result = (response.status_code, response.content)
    _main_page_cache[main_url] = result
    return result


def get_build_number_for_version(version: str, config: dict) -> tuple[str | None, str]:
    """Fetch build number for a specific version from APKMirror.
    Returns (build_number, format_type) where format_type is 'parentheses' or 'build_suffix'.
    Returns the LOWEST build number found, since patches are typically made for initial builds."""
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        status, content = _get_main_page(main_url)
        if status == 200:
            soup = BeautifulSoup(content, "html.parser")
            # Collect all build numbers for this version
            builds_found = []
            for link in soup.find_all('a', href=True):
                text = link.get_text()
                if version in text:
                    # Format 1: "32.30.0(1575420)" -> parentheses
                    build_match = re.search(rf'{re.escape(version)}\((\d+)\)', text)
                    if build_match:
                        builds_found.append((build_match.group(1), 'parentheses'))
                    # Format 2: "6.6 build 006" -> build suffix
                    build_match = re.search(rf'{re.escape(version)}\s+build\s+(\d+)', text, re.IGNORECASE)
                    if build_match:
                        builds_found.append((build_match.group(1), 'build_suffix'))
            
            # Return the lowest build number (patches are typically for initial builds)
            if builds_found:
                # Sort by build number (as integer) and return the lowest
                builds_found.sort(key=lambda x: int(x[0]))
                return builds_found[0]
    except Exception as e:
        logging.debug(f"Could not fetch build number: {e}")
    return None, None

def discover_app_main_url(config: dict) -> str | None:
    """Use APKMirror's search endpoint to discover the correct main app page URL when
    the configured 'org/name' combination doesn't match APKMirror's actual URL slugs.
    
    For example, config has org='duolingo', name='duolingo' but the actual page is at
    /apk/duolingo/duolingo-duolingo/. This function searches APKMirror and finds the
    correct main page URL by matching the org and the package name (most reliable).
    
    Returns the full main page URL if found, or None if discovery fails."""
    try:
        org = config.get('org', '')
        name = config.get('name', '')
        package = config.get('package', '')
        
        # Build search query - use package name if available (most precise), else app name
        # Strip ".apk" or trailing dashes from name for cleaner search
        query_terms = []
        if package:
            query_terms.append(package)
        if name:
            query_terms.append(name.replace('-', ' '))
        
        for query in query_terms:
            search_url = f"{base_url}/?post_type=app_release&searchtype=app&s={quote(query)}"
            logging.info(f"Searching APKMirror for app: {search_url}")
            
            try:
                # APKMirror's search endpoint is challenged even for clean
                # requests; fail fast instead of spending a browser solve here.
                response = _cf_get(search_url, allow_browser=False)
                if response.status_code != 200:
                    continue
                
                soup = BeautifulSoup(response.content, "html.parser")
                
                # Find all /apk/{org}/{slug}/ links - these are candidate main app pages
                # We prioritize matches under the same 'org' as the config
                found_links = set()
                for link in soup.find_all('a', href=True):
                    href = link['href']
                    # Match pattern /apk/{org}/{slug}/ but NOT /apk/{org}/{slug}/{anything-else}
                    m = re.match(r'^(/apk/[a-z0-9._-]+/[a-z0-9._-]+/)$', href)
                    if m:
                        found_links.add(m.group(1))
                
                if not found_links:
                    continue
                
                # Prefer links under the configured org
                org_links = [link for link in found_links if link.startswith(f"/apk/{org}/")]
                
                # Among org-matching links, find the one most likely to be the right app
                # Strategy: pick one whose slug contains the configured name as a substring
                # If multiple, prefer the shorter slug (more "exact" match)
                candidates = org_links if org_links else list(found_links)
                
                # Filter candidates: prefer those containing 'name' in the slug
                name_matches = [link for link in candidates if name and name in link]
                if name_matches:
                    candidates = name_matches
                
                # Sort by slug length (shorter = more specific match)
                candidates.sort(key=lambda x: len(x))
                
                if candidates:
                    discovered = base_url + candidates[0]
                    logging.info(f"✓ Discovered main app page via search: {discovered}")
                    return discovered
            except ApkMirrorBlocked:
                raise
            except Exception as e:
                logging.debug(f"Error during search query '{query}': {e}")
                continue
        
        logging.debug("No matching app found via search")
        return None
        
    except Exception as e:
        logging.debug(f"Error in discover_app_main_url: {e}")
        return None

def _scrape_release_url_from_soup(
    soup,
    version: str,
    config: dict,
    build_number: str = None,
    build_format: str = None,
    allow_prerelease: bool = False,
    strict_app: bool = False,
) -> str | None:
    """Scan a BeautifulSoup-parsed APKMirror page for a release link matching the version.
    Returns the full release page URL if found, else None."""
    # Generate version variations (original + stripped of leading zeros like 26.04.05 -> 26.4.5)
    version_variants = [version]
    clean_v = ".".join(str(int(p)) if p.isdigit() else p for p in version.split('.'))
    if clean_v != version:
        version_variants.append(clean_v)

    app_slug = (config.get('name') or config.get('app_slug') or '').lower()
    org_slug = (config.get('org') or '').lower()
    release_prefix = (config.get('release_prefix') or '').lower()
    exclude = (config.get('exclude_variant') or '').lower()
    want_wear = "wear" in app_slug or "wear" in release_prefix
    want_tv = any(t in app_slug or t in release_prefix for t in ("android-tv", "-tv"))

    for v in version_variants:
        version_parts = v.split('.')
        # Match full exact version; only allow trimming a trailing '.0' (e.g. 2.5.0 -> 2.5),
        # never strip non-zero patch digits (6.7.9 -> 6.7 would falsely match 6.7.8).
        depths = [len(version_parts)]
        if len(version_parts) >= 3 and version_parts[-1] == '0':
            depths.append(len(version_parts) - 1)

        for i in depths:
            current_ver = ".".join(version_parts[:i])
            current_ver_dash = "-".join(version_parts[:i])

            candidates = []
            for link in soup.find_all('a', href=True):
                href = link['href'].lower()
                if not href.startswith('/apk/'):
                    continue
                # Prevent sibling Wear OS / Android TV variants from matching phone apps
                if not want_wear and re.search(r'(?:^|[/-])wear-os(?:[/-]|$)', href):
                    continue
                if not want_tv and re.search(r'(?:^|[/-])android-tv(?:[/-]|$)', href):
                    continue
                # Ensure the link belongs to this app (prevents matching sidebar popular links)
                exact_app_match = (
                    (app_slug and f"/{app_slug}/" in href)
                    or (release_prefix and f"/{release_prefix}-" in href)
                )
                belongs = exact_app_match or (
                    not strict_app and org_slug and f"/apk/{org_slug}/" in href
                )
                if (app_slug or org_slug or release_prefix) and not belongs:
                    continue

                if exclude and exclude in href:
                    continue
                if not allow_prerelease and re.search(r'(?:^|[/-])(?:beta|alpha)(?:[/-]|$)', href):
                    continue

                # Match bounded version, also allowing directly appended 5+ digit versionCodes
                # like busuu's 32-41-01667052-release slug.
                ver_pattern = re.escape(current_ver_dash)
                if not re.search(rf'(?:^|[/-]){ver_pattern}(?:[/-]|\d{{5,}}(?=[/-]|$)|$)', href):
                    continue

                tier = 1
                if build_number and i == len(version_parts):
                    if build_format == 'build_suffix':
                        if not re.search(rf'{ver_pattern}-build-0*{int(build_number)}(?:[/-]|$)', href):
                            continue
                        tier = 0
                    elif (
                        f"{current_ver_dash}{build_number}" in href
                        or f"{current_ver_dash}-{build_number}" in href
                        or f"({build_number})" in link.get_text()
                    ):
                        tier = 0

                app_priority = 0 if exact_app_match else 1
                priority = 0 if href.rstrip('/').endswith('-release') else 1
                candidates.append((tier, app_priority, priority, len(link['href']), link['href']))

            if candidates:
                candidates.sort()
                chosen = candidates[0][4]
                full_url = base_url + chosen
                logging.info(f"✓ Found release page on main listing for {current_ver}: {full_url}")
                return full_url

    return None

def _search_release_page_from_main(
    version: str,
    config: dict,
    build_number: str = None,
    build_format: str = None,
    allow_prerelease: bool = False,
) -> str | None:
    """Last-resort APKMirror search for a release page URL.

    APKMirror's search endpoints are Cloudflare-challenged for ordinary direct
    requests, so `_cf_get(..., allow_browser=False)` fails fast here instead of
    spending a 45-60s browser solve. Callers try the main listing and direct
    URL construction first.
    """
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        main_status = _main_page_cache.get(main_url, (0, b""))[0]
        search_cfg = config
        strict_search = main_status == 200

        # Discover an alternate main page only when the configured one failed.
        if main_status != 200:
            try:
                discovered_url = discover_app_main_url(config)
            except ApkMirrorBlocked as exc:
                logging.info("APKMirror app search blocked (%s); skipping discovery", exc)
                discovered_url = None
            if discovered_url and discovered_url != main_url:
                logging.info(f"Trying discovered main page: {discovered_url}")
                try:
                    d_resp = _cf_get(discovered_url)
                except ApkMirrorBlocked as exc:
                    logging.info("APKMirror discovered main page blocked (%s)", exc)
                    d_resp = None
                if d_resp is not None and d_resp.status_code == 200:
                    strict_search = True
                    disc_parts = discovered_url.rstrip("/").split("/")
                    if len(disc_parts) >= 2:
                        search_cfg = {**config, "name": disc_parts[-1]}
                    d_soup = BeautifulSoup(d_resp.content, "html.parser")
                    result = _scrape_release_url_from_soup(
                        d_soup, version, search_cfg, build_number, build_format, allow_prerelease
                    )
                    if result:
                        return result

        ver_query = f"{version} build {build_number}" if (build_number and build_format == "build_suffix") else version
        queries = []
        if config.get("package"):
            queries.append(f"{config['package']} {ver_query}")
        if config.get("name"):
            queries.append(f"{config['name'].replace('-', ' ')} {ver_query}")
        for q in dict.fromkeys(queries):
            if _blocked_by_cloudflare:
                break
            search_url = f"{base_url}/?post_type=app_release&searchtype=apk&s={quote(q)}"
            logging.info(f"Searching APKMirror releases: {search_url}")
            try:
                s_resp = _cf_get(search_url, allow_browser=False)
            except ApkMirrorBlocked as exc:
                logging.info("APKMirror release search blocked (%s); skipping search", exc)
                break
            if s_resp.status_code == 200:
                s_soup = BeautifulSoup(s_resp.content, "html.parser")
                result = _scrape_release_url_from_soup(
                    s_soup,
                    version,
                    search_cfg,
                    build_number,
                    build_format,
                    allow_prerelease,
                    strict_app=strict_search,
                )
                if result:
                    return result
        logging.debug(f"Could not find release page URL by searching for version {version}")
        return None
    except Exception as e:
        logging.debug(f"Error searching APKMirror for release URL: {e}")
        return None


def find_release_page_from_main(
    version: str,
    config: dict,
    build_number: str = None,
    build_format: str = None,
    allow_prerelease: bool = False,
    search: bool = True,
) -> str | None:
    """Scrape the main app listing page on APKMirror for a release URL.

    Strategy:
    1. Try the configured main page (org/name from config).
    2. If `search` is true, fall through to `_search_release_page_from_main`.

    Callers that can construct release URLs from config pass `search=False` and
    only use the search endpoints as a last resort, because those endpoints
    are Cloudflare-challenged while direct release URLs usually are not.
    """
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        try:
            main_status, main_content = _get_main_page(main_url)
        except ApkMirrorBlocked as exc:
            logging.info(f"Configured main page blocked: {main_url} ({exc})")
            main_status, main_content = 0, b""

        if main_status == 200:
            soup = BeautifulSoup(main_content, "html.parser")
            result = _scrape_release_url_from_soup(
                soup, version, config, build_number, build_format, allow_prerelease
            )
            if result:
                return result
            logging.debug(f"Main page accessible but no version match: {main_url}")
        else:
            logging.info(f"Configured main page returned {main_status}: {main_url}")

        if not search:
            return None
        return _search_release_page_from_main(
            version, config, build_number, build_format, allow_prerelease
        )
    except Exception as e:
        logging.debug(f"Error scraping main page for release URL: {e}")
        return None


def _has_version_token(text: str, ver: str) -> bool:
    if not text or not ver:
        return False
    for cand in (ver, ver.replace(".", "-")):
        if re.search(rf"(?<![\d.]){re.escape(cand)}(?![\d.])", text):
            return True
    return False


def _constructed_release_urls(
    version: str,
    config: dict,
    build_number: str = None,
    build_format: str = None,
) -> list[str]:
    """Build likely APKMirror release URLs from config slugs and the version."""
    version_parts = version.split('.')
    release_name = config.get('release_prefix') or config['name']
    app_slugs = _app_slug_candidates(config)
    org = config.get('org', '')

    url_depths = [len(version_parts)]
    if len(version_parts) >= 3 and version_parts[-1] == '0':
        url_depths.append(len(version_parts) - 1)

    release_patterns = []
    plain_patterns = []
    encoded_release_name = quote(release_name, safe='')
    encoded_org = quote(org, safe='')
    for i in url_depths:
        current_ver_str = "-".join(version_parts[:i])
        if build_number and i == len(version_parts):
            if build_format == 'build_suffix':
                current_ver_str = current_ver_str + "-build-" + build_number
            else:
                parts = version_parts[:i]
                parts[-1] = parts[-1] + build_number
                current_ver_str = "-".join(parts)
        # Versions like SoundCloud's "2026.12.04-release" already carry the
        # release suffix; do not build "...-release-release/" URLs.
        release_ver = current_ver_str
        if not release_ver.lower().endswith("-release"):
            release_ver = release_ver + "-release"

        for app_slug in app_slugs:
            encoded_name = quote(app_slug, safe='')
            release_patterns.append(
                f"{base_url}/apk/{org}/{encoded_name}/{encoded_release_name}-{release_ver}/"
            )
            if release_name != app_slug:
                release_patterns.append(
                    f"{base_url}/apk/{org}/{encoded_name}/{encoded_name}-{release_ver}/"
                )
            if org and org != release_name and org != app_slug:
                release_patterns.append(
                    f"{base_url}/apk/{org}/{encoded_name}/{encoded_org}-{release_ver}/"
                )
            plain_patterns.append(
                f"{base_url}/apk/{org}/{encoded_name}/{encoded_release_name}-{current_ver_str}/"
            )
            if release_name != app_slug:
                plain_patterns.append(
                    f"{base_url}/apk/{org}/{encoded_name}/{encoded_name}-{current_ver_str}/"
                )
            if org and org != release_name and org != app_slug:
                plain_patterns.append(
                    f"{base_url}/apk/{org}/{encoded_name}/{encoded_org}-{current_ver_str}/"
                )
    return list(dict.fromkeys(release_patterns + plain_patterns))


def _version_checks(
    version: str,
    build_number: str = None,
    build_format: str = None,
) -> list[str]:
    version_parts = version.split('.')
    checks = [version, version.replace('.', '-')]
    base = re.sub(r'[-_ ](?:release|stable)$', '', version, flags=re.IGNORECASE)
    if base != version:
        checks.append(base)
        checks.append(base.replace('.', '-'))
    if len(version_parts) >= 3 and version_parts[-1] == '0':
        trimmed = ".".join(version_parts[:-1])
        checks.append(trimmed)
        checks.append(trimmed.replace('.', '-'))
    if build_number:
        if build_format == 'build_suffix':
            checks.append(f"{version} build {build_number}")
            checks.append(f"{version.replace('.', '-')}-build-{build_number}")
        else:
            checks.append(f"{version}({build_number})")
    return list(dict.fromkeys(c for c in checks if c))

def get_download_link(version: str, app_name: str, config: dict, arch: str = None) -> str:
    global _blocked_by_cloudflare
    _blocked_by_cloudflare = False
    if not version:
        logging.error(f"No version provided for {app_name}")
        return None
    # Strip variant suffix from CLI version string (e.g., "18.0.3.954559732-release-arm64-v8a" -> "18.0.3.954559732")
    # The variant info is used for filtering, not URL construction.
    original_version = version
    want_prerelease = bool(re.search(r'(?:^|[-_. ])(?:beta|alpha)(?:$|[-_. ])', original_version, re.IGNORECASE))
    version = extract_base_version(version)
    if version != original_version:
        logging.info(f"Stripped variant from version: {original_version} -> {version}")
        
    target_arch = arch if (arch and arch != "universal") else config.get('arch', 'universal')
    
    criteria = [config['type'], target_arch, config['dpi']]
    
    # --- UNIVERSAL URL FINDER WITH VALIDATION ---
    # Extract build number if present (e.g., "32.30.0(1575420)" -> version="32.30.0", build="1575420")
    build_number = None
    build_format = None
    
    # Check for parentheses format: "32.30.0(1575420)"
    build_match = re.search(r'\((\d+)\)$', version)
    if build_match:
        build_number = build_match.group(1)
        build_format = 'parentheses'
        version = version[:build_match.start()]
    else:
        # Check for build suffix format: "6.6 build 002"
        build_match = re.search(r'\s+build\s+(\d+)$', version, re.IGNORECASE)
        if build_match:
            build_number = build_match.group(1)
            build_format = 'build_suffix'
            version = version[:build_match.start()]
        else:
            # Try to fetch build number from APKMirror for this version
            build_number, build_format = get_build_number_for_version(version, config)
            if build_number:
                logging.info(f"Found build number {build_number} for version {version} (format: {build_format})")

    if _blocked_by_cloudflare:
        return None

    version_checks = _version_checks(version, build_number, build_format)
    found_soup = None
    correct_version_page = False
    tried_urls: set[str] = set()

    def _consider_release_url(url: str) -> str | None:
        """Validate one release page URL. Returns 'ok', 'stop' or None."""
        nonlocal found_soup, correct_version_page
        if _blocked_by_cloudflare:
            return 'stop'
        if url in tried_urls:
            return None
        tried_urls.add(url)
        logging.info(f"Checking release URL: {url}")
        try:
            response = _cf_get(url)
        except ApkMirrorBlocked as exc:
            # One challenged page means the rest of this app's APKMirror URLs
            # will be challenged too; stop probing instead of hammering CF.
            logging.info(f"APKMirror challenge on {url} ({exc}); stopping URL probes")
            return 'stop'
        except Exception as e:
            logging.warning(f"Error checking {url}: {str(e)[:50]}")
            return None

        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            page_text = soup.get_text()
            has_variants = soup.find('div', class_='variants-table') is not None
            is_correct_page = False
            if has_variants:
                for check in version_checks:
                    if _has_version_token(page_text, check):
                        is_correct_page = True
                        break
                if not is_correct_page:
                    title_tag = soup.find('title')
                    headings = soup.find_all(['h1', 'h2', 'h3'])
                    for node in [*headings, *([title_tag] if title_tag else [])]:
                        node_text = node.get_text()
                        if any(_has_version_token(node_text, c) for c in version_checks):
                            is_correct_page = True
                            break
            if is_correct_page:
                logging.info(f"✓ Correct version page found: {response.url}")
                found_soup = soup
                correct_version_page = True
                return 'ok'
            logging.warning(f"Page found but not a variant release for version {version}: {url}")
            if has_variants and found_soup is None:
                found_soup = soup
                logging.warning("Saved as fallback page (may list multiple versions)")
            return None
        if response.status_code == 404:
            logging.info(f"URL not found (404): {url}")
            return None
        logging.warning(f"URL {url} returned status {response.status_code}")
        return None

    # --- PRIMARY APPROACH: Scrape the main app listing ---
    # This is reliable for current versions, but main pages only show the most
    # recent releases and are Cloudflare-challenged for some apps (Meta).
    scraped_url = None
    try:
        scraped_url = find_release_page_from_main(
            version, config, build_number, build_format,
            allow_prerelease=want_prerelease, search=False,
        )
    except ApkMirrorBlocked as exc:
        logging.info(f"APKMirror main page blocked for {app_name} v{version}: {exc}")
    status = None
    if scraped_url:
        logging.info(f"Trying scraped release URL: {scraped_url}")
        status = _consider_release_url(scraped_url)

    # --- FALLBACK: Construct URLs from config fields ---
    # Try these before APKMirror's search endpoint, which is Cloudflare-
    # challenged even for clean requests and used to make pinned/older
    # versions (reddit, adguard, proton-pass/mail) impossible to fetch.
    if status not in ('ok', 'stop') and not _blocked_by_cloudflare:
        logging.info("Scraping didn't find the page, falling back to URL construction...")
        for url in _constructed_release_urls(version, config, build_number, build_format):
            if _blocked_by_cloudflare:
                break
            status = _consider_release_url(url)
            if status in ('ok', 'stop'):
                break

    # --- LAST RESORT: APKMirror search/discovery ---
    if status not in ('ok', 'stop') and not _blocked_by_cloudflare:
        searched_url = _search_release_page_from_main(
            version, config, build_number, build_format, allow_prerelease=want_prerelease
        )
        if searched_url:
            logging.info(f"Trying searched release URL: {searched_url}")
            status = _consider_release_url(searched_url)

    # If we didn't find the exact version page but found a fallback
    if not correct_version_page and found_soup:
        logging.warning(f"Using fallback page for {app_name} {version} (may contain multiple versions)")

    if not found_soup:
        logging.error(f"Could not find any release page for {app_name} {version}")
        return None
    
    # --- VARIANT FINDER (scoped to variants-table first to avoid sidebar links) ---
    table = found_soup.find('div', class_='variants-table')
    rows = table.find_all('div', class_='table-row') if table else []
    if not rows:
        rows = [
            r for r in found_soup.find_all('div', class_='table-row')
            if any(
                ('-android-apk-download' in a['href'] or a['href'].rstrip('/').endswith('-download'))
                and not a['href'].endswith('#disqus_thread')
                for a in r.find_all('a', href=True)
            )
        ]
    download_page_url = None
    
    def _row_matches(
        row_text: str,
        type_override: str | None = None,
        *,
        ignore_dpi: bool = False,
        ignore_type: bool = False,
    ) -> bool:
        r = row_text.lower()
        if 'variant' in r and 'arch' in r and 'version' in r:
            return False  # Skip header row

        c_type = (type_override if type_override is not None else (config.get('type') or '')).lower()
        if not ignore_type and c_type and c_type not in r:
            return False

        c_vc = config.get('version_code')
        if c_vc and str(c_vc) not in row_text:
            return False

        t_arch = (target_arch or 'universal').lower()
        # Per-ABI build pin (Messenger): only the listed builds are
        # patch-supported; reject every other upload of this version.
        by_arch = config.get('version_code_by_arch') or {}
        want_vc = by_arch.get(t_arch) if isinstance(by_arch, dict) else None
        if want_vc and str(want_vc) not in row_text:
            return False
        if t_arch in ['universal', 'noarch']:
            if not any(a in r for a in ['universal', 'noarch', 'arm64-v8a', 'armeabi-v7a', 'arm64', 'arm']):
                return False
        elif t_arch not in r and 'universal' not in r and 'noarch' not in r:
            return False

        if ignore_dpi:
            return True

        c_dpi = (config.get('dpi') or 'nodpi').lower()
        if c_dpi in ['nodpi', '120-640dpi', 'all', '']:
            # All DPIs acceptable for universal/nodpi/bundle
            pass
        elif c_dpi not in r:
            dpi_num = re.fullmatch(r'(\d+)dpi', c_dpi)
            if dpi_num:
                target_dpi = int(dpi_num.group(1))
                in_range = any(
                    int(lo) <= target_dpi <= int(hi)
                    for lo, hi in re.findall(r'(\d+)-(\d+)dpi', r)
                )
                if not in_range:
                    return False
            else:
                return False

        # Some apps ship several builds of the same version for different
        # Android API levels (e.g. Facebook's Android 9+ and Android 11+
        # arm64-v8a bundles). Only the newer build is readable by the patch
        # set, so configs can require/exclude literal row text to pick it.
        required = (config.get('variant_require') or '').lower()
        if required and required not in r:
            return False
        excluded = (config.get('variant_exclude') or '').lower()
        if excluded and excluded in r:
            return False

        return True

    # Helper to find download link in a row
    def _extract_row_link(row) -> str | None:
        for a in row.find_all('a', href=True):
            href = a['href']
            if '-android-apk-download' in href or href.rstrip('/').endswith('-download'):
                if not href.endswith('#disqus_thread'):
                    return base_url + href
        link = row.find('a', class_='accent_color')
        if link and 'href' in link.attrs and not link['href'].endswith('#disqus_thread'):
            return base_url + link['href']
        return None

    def _arch_priority(row_text: str) -> int:
        r = row_text.lower()
        t_arch = (target_arch or 'universal').lower()
        if t_arch not in ('universal', 'noarch'):
            return 0 if t_arch in r else 1
        if 'universal' in r or 'noarch' in r:
            return 0
        if 'arm64-v8a' in r or 'arm64' in r:
            return 1
        return 2

    def _android_priority(row_text: str) -> int:
        """Prefer the newest Android baseline a variant targets.

        Facebook ships one arm64 bundle per minimum Android version (Android 9+,
        Android 11+, ...). HushFacebook (and newer patches generally) only work
        on the newer packaging, so the highest "Android N+" row must win over
        the first row that merely matches the ABI. Unknown/missing values sort
        last (0) so an explicit version always takes precedence.
        """
        versions = [int(n) for n in re.findall(r"android\s*(\d+)", row_text.lower())]
        return -max(versions) if versions else 0

    def _version_code_priority(row_text: str) -> int:
        """Prefer the build whose versionCode the patch bundle declares.

        APKMirror can list several uploads for one version string (different
        rollouts, e.g. 707615019 and 707615136). Patching the wrong upload
        fails on missing structures, so an exact match with the CLI's
        ``versionCodes:`` wins; otherwise prefer the newest (highest) code.
        """
        # Cell text runs together (e.g. "...707615136Download"), so digits must
        # only be bounded by other digits, not by \b.
        codes = [int(n) for n in re.findall(r"(?<!\d)\d{6,10}(?!\d)", row_text)]
        # Use the version as the CLI reported it: `version` has already been
        # stripped of variant/build suffixes further up, which would miss the
        # declared versionCode table.
        preferred = utils.preferred_version_code(target_arch, original_version)
        # Patch bundles that declare no versionCodes (e.g. HushMessenger)
        # still pin exact accepted builds via the app config.
        by_arch = config.get('version_code_by_arch') or {}
        t_arch2 = (target_arch or 'universal').lower()
        if isinstance(by_arch, dict) and by_arch.get(t_arch2):
            try:
                pinned = int(by_arch[t_arch2])
            except (TypeError, ValueError):
                pinned = None
            if pinned and pinned in codes:
                return -10**12
        if preferred and preferred in codes:
            return -10**12
        return -(max(codes) if codes else 0)

    def _best_row_link(
        require_version: bool = True,
        type_override: str | None = None,
        *,
        ignore_dpi: bool = False,
        ignore_type: bool = False,
    ) -> str | None:
        candidates = []
        for idx, row in enumerate(rows):
            row_text = row.get_text()
            if 'variant' in row_text.lower() and 'arch' in row_text.lower():
                continue
            if require_version and not _has_version_token(row_text, version):
                continue
            if _row_matches(
                row_text,
                type_override=type_override,
                ignore_dpi=ignore_dpi,
                ignore_type=ignore_type,
            ):
                link = _extract_row_link(row)
                if link:
                    candidates.append(
                        (
                            _arch_priority(row_text),
                            _android_priority(row_text),
                            _version_code_priority(row_text),
                            idx,
                            link,
                            row_text,
                        )
                    )
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
            chosen = candidates[0]
            logging.info(
                "APKMirror selected variant: %s", chosen[5].strip().replace("\n", " ")[:140]
            )
            return chosen[4]
        return None

    # Try exact version match first (preferring universal / arm64 over armeabi-only)
    download_page_url = _best_row_link(require_version=True)

    # Fall back from APK to BUNDLE on the exact release page when an app
    # migrated from standalone APKs to split APKM bundles (future-proofing).
    if not download_page_url and correct_version_page and (config.get('type') or '').lower() == 'apk':
        download_page_url = _best_row_link(require_version=True, type_override='bundle')
        if download_page_url:
            logging.info(f"APKMirror: using BUNDLE variant for {app_name} {version}")

    # On a confirmed exact release page, row text may omit the version string
    # if the release title carries it; never loosen version matching on multi-version fallbacks.
    if not download_page_url and correct_version_page:
        download_page_url = _best_row_link(require_version=False)

    # DPI is a soft preference for bundles: a row that omits the configured
    # range (or says "nodpi") still installs. Keep the arch requirement strict,
    # and only relax after the strict pass found nothing on an exact release page.
    if not download_page_url and correct_version_page:
        download_page_url = _best_row_link(require_version=False, ignore_dpi=True)
        if download_page_url:
            logging.warning(
                "APKMirror: no variant matched dpi %r for %s %s; selected on type+arch only",
                (config.get('dpi') or 'nodpi'), app_name, version,
            )

    # Some releases label split bundles as a different type than the config
    # expects (e.g. APK vs BUNDLE). Relax that too, but only as the last resort.
    if not download_page_url and correct_version_page:
        download_page_url = _best_row_link(require_version=False, ignore_dpi=True, ignore_type=True)
        if download_page_url:
            logging.warning(
                "APKMirror: no variant matched type %r for %s %s; selected the best arch row",
                (config.get('type') or ''), app_name, version,
            )

    if not download_page_url:
        logging.error(f"No variant found for {app_name} {version} with criteria {criteria}")
        logging.info(f"APKMirror: inspected {len(rows)} variant row(s)")
        for idx, row in enumerate(rows[:8]):
            logging.info(f"  row {idx}: {row.get_text(' ', strip=True)[:160]}")
        return None
    
    # --- STANDARD DOWNLOAD FLOW ---
    try:
        response = _cf_get(download_page_url)
        response.raise_for_status()
        content_size = len(response.content)
        logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> Variant Page")
        soup = BeautifulSoup(response.content, "html.parser")

        sub_url = soup.find('a', class_='downloadButton')
        if sub_url:
            final_download_page_url = base_url + sub_url['href']
            response = _cf_get(final_download_page_url)
            response.raise_for_status()
            content_size = len(response.content)
            logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> Download Page")
            soup = BeautifulSoup(response.content, "html.parser")

            button = soup.find('a', id='download-link')
            if button:
                return base_url + button['href']
    except Exception as e:
        logging.error(f"Error in download flow: {e}")

    return None

def get_architecture_criteria(arch: str) -> dict:
    """Map architecture names to APKMirror criteria"""
    arch_mapping = {
        "arm64-v8a": "arm64-v8a",
        "armeabi-v7a": "armeabi-v7a", 
        "universal": "universal"
    }
    return arch_mapping.get(arch, "universal")
    
def get_latest_version(app_name: str, config: dict) -> str:
    global _blocked_by_cloudflare
    _blocked_by_cloudflare = False
    # First try: get from main app page (e.g. /apk/org/name/)
    try:
        main_url = f"{base_url}/apk/{config['org']}/{config['name']}/"
        response = _cf_get(main_url)
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            for h5 in soup.find_all("h5", class_="appRowTitle"):
                row_text = h5.get_text(strip=True)
                if any(skip in row_text.lower() for skip in ["wear os", "daydream", "automotive", "android tv", "beta", "alpha"]):
                    continue
                match = re.search(r'(\d+(\.\d+)+)', row_text)
                if match:
                    return match.group(1)
    except Exception:
        pass
    
    # Original method (keep exactly as you had it)
    url = f"{base_url}/uploads/?appcategory={config['name']}"
    
    response = _cf_get(url)
    response.raise_for_status()
    content_size = len(response.content)
    logging.info(f"URL:{response.url} [{content_size}/{content_size}] -> \"-\" [1]")
    soup = BeautifulSoup(response.content, "html.parser")

    app_rows = soup.find_all("div", class_="appRow")
    version_pattern = re.compile(r'\d+(\.\d+)*(-[a-zA-Z0-9]+(\.\d+)*)*')

    for row in app_rows:
        title_h5 = row.find("h5", class_="appRowTitle")
        if not title_h5 or not title_h5.a:
            continue
        version_text = title_h5.a.get_text(strip=True) or ""
        if "alpha" not in version_text.lower() and "beta" not in version_text.lower():
            match = version_pattern.search(version_text)
            if match:
                version = match.group()
                version_parts = version.split('.')
                base_version_parts = []
                for part in version_parts:
                    if part.isdigit():
                        base_version_parts.append(part)
                    else:
                        break
                if base_version_parts:
                    base_version = '.'.join(base_version_parts)
                    
                    # Check for build number in parentheses like "32.30.0(1575420)"
                    build_match = re.search(r'\((\d+)\)', version_text)
                    if build_match:
                        build_number = build_match.group(1)
                        return f"{base_version}({build_number})"
                    
                    return base_version

    return None
