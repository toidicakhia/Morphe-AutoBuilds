"""FlareSolverr client for transparent Cloudflare bypass.

Adapted from vietanhbui2000/morphe-apps-builder's HttpClient.
When a request hits a Cloudflare challenge (403/503 or challenge markers),
it falls back to FlareSolverr (a browser automation service) to solve it.

FlareSolverr runs as a Docker service in CI on port 8192.
Set FLARESOLVERR_URL env var to override (default: http://localhost:8192/v1).
"""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


def _flaresolverr_url() -> str:
    return os.environ.get("FLARESOLVERR_URL", "http://localhost:8192/v1")


# Hosts that just failed through FlareSolverr are put in a cooldown so a run
# with dozens of builds does not keep paying the 45-60s challenge timeout for
# every app. The file is job-local (the runner workspace is fresh each run) and
# persists across separate `python -m src` build processes.
_DEFAULT_STATE_FILE = ".cache/flaresolverr_hosts.json"
_DEFAULT_HOST_COOLDOWN_SECONDS = 3600


def _state_path() -> Path:
    override = os.environ.get("FLARESOLVERR_STATE_FILE", "").strip()
    return Path(override or _DEFAULT_STATE_FILE)


def _host_cooldown_seconds() -> float:
    raw = os.environ.get("FLARESOLVERR_HOST_COOLDOWN_SECONDS")
    if raw is None or not raw.strip():
        return float(_DEFAULT_HOST_COOLDOWN_SECONDS)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return float(_DEFAULT_HOST_COOLDOWN_SECONDS)


def _host_key(url: str) -> str:
    """Group provider subdomains (reddit.en.aptoide.com -> aptoide.com)."""
    host = (urlparse(url).hostname or "").lower().strip(".")
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]
    labels = host.split(".")
    if len(labels) >= 2 and all(label for label in labels):
        return ".".join(labels[-2:])
    return host


def _read_host_state() -> dict:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _write_host_state(data: dict) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        logging.debug("Could not save FlareSolverr host cooldown state: %s", exc)


def host_in_cooldown(url: str) -> bool:
    """True when FlareSolverr recently failed for this provider's host."""
    key = _host_key(url)
    if not key:
        return False
    until = _read_host_state().get(key)
    try:
        return float(until) > time.time()
    except (TypeError, ValueError):
        return False


def _record_host_failure(url: str) -> None:
    key = _host_key(url)
    cooldown = _host_cooldown_seconds()
    if not key or cooldown <= 0:
        return
    now = time.time()
    state = {
        host: float(until)
        for host, until in _read_host_state().items()
        if isinstance(until, (int, float)) and float(until) > now
    }
    state[key] = now + cooldown
    _write_host_state(state)
    logging.info(
        "FlareSolverr bypass disabled for %s for %ds after repeated failures",
        key, int(cooldown),
    )


def _clear_host_failure(url: str) -> None:
    key = _host_key(url)
    if not key:
        return
    state = _read_host_state()
    if key in state:
        state.pop(key, None)
        _write_host_state(state)


def _is_available() -> bool:
    """Check if FlareSolverr service is reachable."""
    try:
        base = _flaresolverr_url().replace("/v1", "")
        req = urllib.request.Request(
            base, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def _is_cloudflare_challenge(status_code: int, text: str) -> bool:
    """Detect Cloudflare challenge from status code and response text."""
    if status_code in (403, 503):
        return True
    markers = [
        "Just a moment...",
        "cf-chl-bypass",
        "Checking your browser",
        "cloudflare-static",
        "Attention Required",
        "cf-turnstile",
    ]
    return any(m in text for m in markers)


def solve(url: str, timeout: int = 60, attempts: int = 2) -> dict | None:
    """Solve a Cloudflare challenge via FlareSolverr.

    The service is flaky under load: a single solve routinely answers HTTP 500
    or times out even though a retry moments later succeeds. Retry a couple of
    times before reporting failure, then put the provider's host in a job-local
    cooldown: a blocked provider (for example APKMirror on shared CI IPs) would
    otherwise cost every remaining build 45-60 seconds per challenge.

    Returns dict with 'html', 'cookies', 'user_agent', or None on failure.
    """
    if host_in_cooldown(url):
        logging.debug("FlareSolverr bypass skipped for %s (host in cooldown)", url)
        return None
    if not _is_available():
        logging.debug("FlareSolverr not available, skipping bypass")
        return None

    attempts = max(1, attempts)
    for attempt in range(attempts):
        result = _solve_once(url, timeout)
        if result:
            _clear_host_failure(url)
            return result
        if attempt < attempts - 1:
            logging.info(
                "FlareSolverr solve failed for %s (attempt %d/%d); retrying",
                url, attempt + 1, attempts,
            )
            time.sleep(5 * (attempt + 1))
    _record_host_failure(url)
    return None


def _solve_once(url: str, timeout: int) -> dict | None:
    try:
        payload = json.dumps({
            "cmd": "request.get",
            "url": url,
            "maxTimeout": timeout * 1000,
        }).encode("utf-8")
        req = urllib.request.Request(
            _flaresolverr_url(),
            data=payload,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
        )
        with urllib.request.urlopen(req, timeout=timeout + 10) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if data.get("status") != "ok":
                logging.warning(
                    f"FlareSolverr failed for {url}: {data.get('message', 'unknown')}")
                return None
            solution = data.get("solution", {})
            return {
                "html": solution.get("response", ""),
                "cookies": {
                    c["name"]: c["value"]
                    for c in solution.get("cookies", [])
                    if c.get("name")
                },
                "user_agent": solution.get("userAgent", ""),
                "url": solution.get("url", url),
            }
    except Exception as e:
        logging.warning(f"FlareSolverr error for {url}: {e}")
        return None


class FlareSolverrResponse:
    """Response-like object for FlareSolverr results."""

    def __init__(self, url: str, html: str, cookies: dict, status_code: int = 200,
                 user_agent: str | None = None):
        self.url = url
        self._html = html
        self.cookies = cookies
        self.status_code = status_code
        self.content = html.encode("utf-8", errors="ignore")
        self.text = html
        self.headers = {}
        self.user_agent = user_agent

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception(f"HTTP {self.status_code}")


def get_with_bypass(url: str, session=None, headers: dict | None = None,
                    timeout: int = 30) -> FlareSolverrResponse | None:
    """GET a URL, falling back to FlareSolverr on Cloudflare challenge.

    Args:
        url: URL to fetch
        session: requests-like session to try first (optional)
        headers: headers for the initial request
        timeout: timeout in seconds

    Returns:
        Response-like object, or None on complete failure.
    """
    # A bare-bones session often has no User-Agent, which some sites
    # (APKMirror) answer with a challenge even for clean IPs. Send a
    # browser UA by default so the direct request can succeed.
    if headers is None:
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}

    # Try normal request first
    if session is not None:
        try:
            resp = session.get(url, headers=headers, timeout=timeout)
            # Check for Cloudflare challenge
            text = ""
            try:
                text = resp.text[:5000] if hasattr(resp, 'text') else ""
            except Exception:
                pass
            if not _is_cloudflare_challenge(resp.status_code, text):
                return resp
            logging.info(f"Cloudflare challenge detected for {url}, trying FlareSolverr")
        except Exception as e:
            logging.debug(f"Direct request failed for {url}: {e}")

    # Fall back to FlareSolverr
    result = solve(url, timeout=timeout)
    if result and result["html"]:
        logging.info(f"FlareSolverr bypassed Cloudflare for {url}")
        return FlareSolverrResponse(
            url=result["url"],
            html=result["html"],
            cookies=result["cookies"],
            user_agent=result.get("user_agent"),
        )

    logging.warning(f"All fetch methods failed for {url}")
    return None
