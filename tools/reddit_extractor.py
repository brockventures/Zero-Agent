#!/usr/bin/env python3
"""Reddit Discussion & Community Consensus Extractor for Zero.

Uses Google Search engine (via SerpApi) for 100% unblocked, authentic Reddit
discussions, thread links, and community consensus research without scraping blocks.
Defaults to recent posts (current year / past 12 months).
"""

import argparse
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("reddit_extractor")

BASE_URL = "https://serpapi.com/search.json"
TIMEOUT = 25
SECRETS_PATH = os.environ.get("SECRETS_PATH", "/secrets/env.json")
CACHE_DIR = Path(os.environ.get("REDDIT_CACHE_DIR", "/workspace/data/reddit_cache"))
CACHE_TTL_SECONDS = 3600 * 72  # 72-hour cache for research queries

_ALLOWED_REDDIT_HOSTS = frozenset({
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "redd.it",
    "m.reddit.com",
    "np.reddit.com",
})
_BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8 Pro) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)
_REDDIT_JSON_USER_AGENT = "Zero-Reddit-Extractor/2.1 (public thread reader)"

try:
    from serpapi_guard import acquire_quota
except ImportError:
    from tools.serpapi_guard import acquire_quota

try:
    from email_sanitizer import sanitize_web_text
except ImportError:
    from tools.email_sanitizer import sanitize_web_text


def get_api_key() -> str:
    """Retrieve SerpApi API key from environment or secrets file."""
    key = os.environ.get("SERPAPI_API_KEY", "")
    if not key and os.path.exists(SECRETS_PATH):
        try:
            with open(SECRETS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                key = data.get("SERPAPI_API_KEY", "")
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
            log.warning(f"Failed to read secrets file: {e}")
    return key


def _get_cache(cache_key: str) -> dict[str, Any] | None:
    """Retrieve cached JSON response if still valid within TTL."""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file = CACHE_DIR / f"{cache_key}.json"
        if cache_file.exists():
            with open(cache_file, "r", encoding="utf-8") as f:
                entry = json.load(f)
            if time.time() - entry.get("cached_at", 0) < CACHE_TTL_SECONDS:
                return entry.get("data")
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as e:
        log.debug(f"Cache read error: {e}")
    return None


def _set_cache(cache_key: str, data: dict[str, Any]) -> None:
    """Store JSON response into disk cache."""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_file = CACHE_DIR / f"{cache_key}.json"
        with open(cache_file, "w", encoding="utf-8") as f:
            json.dump({"cached_at": time.time(), "data": data}, f, indent=2)
    except (OSError, TypeError, ValueError) as e:
        log.debug(f"Cache write error: {e}")


def _query_serpapi(params: dict[str, Any], use_cache: bool = True) -> dict[str, Any]:
    """Query SerpApi with caching and error handling."""
    api_key = get_api_key()
    if not api_key:
        return {"error": "Missing SERPAPI_API_KEY. Configure in /secrets/env.json or environment."}

    params["api_key"] = api_key
    params["engine"] = "google"

    # Compute cache key from query params
    clean_params = {k: v for k, v in params.items() if k != "api_key"}
    cache_key = hashlib.sha256(json.dumps(clean_params, sort_keys=True).encode()).hexdigest()

    if use_cache:
        cached = _get_cache(cache_key)
        if cached is not None:
            return cached

    q_target = params.get("q", "")
    allowed, reason = acquire_quota("google", q_target, caller="reddit_extractor")
    if not allowed:
        return {"error": f"CircuitBreaker: {reason}"}

    query_str = urllib.parse.urlencode(params)
    full_url = f"{BASE_URL}?{query_str}"
    req = urllib.request.Request(full_url, headers={"User-Agent": "Zero-Reddit-Extractor/2.0"})

    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if use_cache and "error" not in data:
                _set_cache(cache_key, data)
            return data
    except urllib.error.HTTPError as e:
        return {"error": f"HTTP {e.code}: {e.read().decode('utf-8', errors='replace')}"}
    except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError) as e:
        return {"error": str(e)}


def search_reddit(
    query: str,
    subreddit: str | None = None,
    limit: int = 10,
    recency: str = "year",  # "year", "month", "week", "all", or explicit year string e.g. "2026"
    use_cache: bool = True
) -> dict[str, Any]:
    """Search Reddit threads with recency filtering (default: past 12 months / current year)."""
    # Build search query
    query_parts = []
    
    if subreddit:
        clean_sub = subreddit.replace("r/", "").strip()
        query_parts.append(f"site:reddit.com/r/{clean_sub}")
    else:
        query_parts.append("site:reddit.com")

    query_parts.append(query.strip())

    # Build search params
    params: dict[str, Any] = {
        "num": max(1, min(int(limit), 20)),
        "hl": "en",
        "gl": "us"
    }

    # Apply temporal filter
    current_year_str = str(datetime.now().year)
    if recency in ("year", current_year_str):
        params["tbs"] = "qdr:y"  # Past 12 months
    elif recency == "month":
        params["tbs"] = "qdr:m"  # Past month
    elif recency == "week":
        params["tbs"] = "qdr:w"  # Past week
    elif recency != "all":
        # Specific year or keyword
        query_parts.append(recency)

    params["q"] = " ".join(query_parts)

    raw_data = _query_serpapi(params, use_cache=use_cache)
    if "error" in raw_data:
        return {"ok": False, "error": raw_data["error"]}

    organic = raw_data.get("organic_results", [])
    threads: list[dict[str, Any]] = []

    for item in organic:
        link = item.get("link", "")
        # Filter for actual reddit comment/discussion threads
        if "reddit.com" not in link:
            continue

        raw_title = item.get("title", "").replace(" : r/", " - r/")
        raw_snippet = item.get("snippet", "")
        threads.append({
            "title": sanitize_web_text(raw_title),
            "link": link,
            "snippet": sanitize_web_text(raw_snippet),
            "displayed_link": item.get("displayed_link", ""),
            "date": item.get("date", ""),
            "position": item.get("position")
        })

    return {
        "ok": True,
        "query": params["q"],
        "recency": recency,
        "count": len(threads),
        "untrusted_boundary": '<untrusted_web_payload source="reddit">',
        "threads": threads[:limit]
    }


def _validate_reddit_url(raw_url: str) -> tuple[bool, urllib.parse.ParseResult | None, str]:
    """Validate that raw_url is an http(s) URL targeting an exact allowed public Reddit host."""
    clean = str(raw_url or "").strip()
    if not clean:
        return False, None, "Empty URL."
    try:
        parsed = urllib.parse.urlparse(clean)
    except ValueError as exc:
        return False, None, f"Invalid URL: {exc}"
    if parsed.scheme.lower() not in ("http", "https"):
        return False, None, f"Unsupported URL scheme: {parsed.scheme}"
    if "@" in (parsed.netloc or "") or parsed.username or parsed.password:
        return False, None, "URL userinfo is not allowed."
    host = (parsed.hostname or "").lower().strip("[]").rstrip(".")
    if host not in _ALLOWED_REDDIT_HOSTS:
        return False, None, f"Host '{host}' is not in allowed Reddit host list."
    return True, parsed, ""


class _RedditSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce allowed Reddit host validation on every HTTP redirect hop."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        ok, _, err = _validate_reddit_url(resolved)
        if not ok:
            raise urllib.error.HTTPError(
                resolved,
                code,
                f"Blocked redirect target: {err}",
                headers,
                fp,
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _normalize_canonical_reddit_url(raw_url: str) -> str:
    """Strip query strings, fragments, trailing .json, and trailing slashes from a Reddit URL."""
    parsed = urllib.parse.urlparse(raw_url.strip())
    host = (parsed.hostname or "www.reddit.com").lower().rstrip(".")
    path = (parsed.path or "").rstrip("/")
    if path.endswith(".json"):
        path = path[:-5].rstrip("/")
    if not path:
        path = "/"
    return f"https://{host}{path}"


def _extract_reddit_path_meta(raw_url: str) -> tuple[str, str, str]:
    """Extract (subreddit, post_id, slug) from a canonical Reddit thread URL path."""
    path = urllib.parse.urlparse(raw_url).path or ""
    m_sub = re.match(r"^/r/([^/]+)/comments/([^/]+)(?:/([^/]+))?", path)
    if m_sub:
        return f"r/{m_sub.group(1)}", m_sub.group(2), m_sub.group(3) or ""
    m_post = re.match(r"^/comments/([^/]+)(?:/([^/]+))?", path)
    if m_post:
        return "", m_post.group(1), m_post.group(2) or ""
    return "", "", ""


def _resolve_reddit_redirect(url: str) -> tuple[str, int | None, str | None]:
    """Resolve Reddit /s/ share links or redd.it URLs via HEAD with GET fallback."""
    opener = urllib.request.build_opener(_RedditSafeRedirectHandler())
    last_code: int | None = None
    last_err: str | None = None
    resolved_url = url

    for method in ("HEAD", "GET"):
        req = urllib.request.Request(
            resolved_url,
            headers={
                "User-Agent": _BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            method=method,
        )
        try:
            with opener.open(req, timeout=15) as resp:
                candidate = resp.geturl() or resolved_url
                ok, _, _ = _validate_reddit_url(candidate)
                if ok:
                    resolved_url = candidate
                if "/comments/" in (urllib.parse.urlparse(resolved_url).path or ""):
                    return resolved_url, None, None
                if method == "GET":
                    return resolved_url, None, None
        except urllib.error.HTTPError as exc:
            last_code = exc.code
            last_err = f"HTTP {exc.code}: {exc.reason}"
            candidate = exc.geturl() or ""
            if candidate:
                ok, _, _ = _validate_reddit_url(candidate)
                if ok:
                    resolved_url = candidate
            if method == "HEAD" and exc.code in (403, 405, 429, 501):
                continue
            return resolved_url, last_code, last_err
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            last_err = str(exc)
            if method == "HEAD":
                continue
            return resolved_url, last_code, last_err

    return resolved_url, last_code, last_err


def _fallback_pixel_browser(target_url: str) -> dict[str, Any]:
    """Fall back to local pixel_browser.py browse for HTTP 403/429 Reddit pages."""
    pixel_script = Path(__file__).resolve().parent / "pixel_browser.py"
    if not pixel_script.is_file():
        return {"ok": False, "error": f"pixel_browser.py not found at {pixel_script}"}
    try:
        proc = subprocess.run(
            [sys.executable, str(pixel_script), "browse", target_url, "--extract", "text"],
            shell=False,
            capture_output=True,
            text=True,
            timeout=35,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": f"pixel_browser fallback failed: {exc}"}

    if proc.returncode != 0:
        err_txt = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {"ok": False, "error": err_txt[:400]}

    stdout = proc.stdout or ""
    title = ""
    current_url = target_url
    content = stdout
    m_title = re.search(r"^Title:\s*(.+)$", stdout, re.MULTILINE)
    if m_title:
        title = sanitize_web_text(m_title.group(1).strip())
    m_url = re.search(r"^URL:\s*(.+)$", stdout, re.MULTILINE)
    if m_url:
        current_url = m_url.group(1).strip()
    marker = "--- Extracted Content ---"
    if marker in stdout:
        content = stdout.split(marker, 1)[1].strip()
    return {
        "ok": True,
        "title": title,
        "current_url": current_url,
        "content": sanitize_web_text(content),
    }


def fetch_reddit_url(url: str, max_comments: int = 8) -> dict[str, Any]:
    """Resolve and fetch a public Reddit thread or /s/ share URL cleanly."""
    ok, parsed, err = _validate_reddit_url(url)
    if not ok or parsed is None:
        return {"ok": False, "url": url, "error": err}

    host = (parsed.hostname or "").lower().rstrip(".")
    needs_redirect = host == "redd.it" or "/s/" in (parsed.path or "") or "/comments/" not in (parsed.path or "")
    redirect_code: int | None = None
    redirect_err: str | None = None
    resolved_url = url

    if needs_redirect:
        resolved_url, redirect_code, redirect_err = _resolve_reddit_redirect(url)
        ok_res, _, err_res = _validate_reddit_url(resolved_url)
        if not ok_res:
            return {
                "ok": False,
                "url": url,
                "error": err_res,
                "untrusted_boundary": '<untrusted_web_payload source="reddit">',
            }

    canonical_url = _normalize_canonical_reddit_url(resolved_url)
    subreddit, post_id, slug = _extract_reddit_path_meta(canonical_url)

    def _try_pixel_fallback(block_error: str) -> dict[str, Any]:
        pb = _fallback_pixel_browser(canonical_url)
        if pb.get("ok"):
            pb_url = pb.get("current_url") or canonical_url
            ok_pb_url, _, _ = _validate_reddit_url(pb_url)
            final_canon = _normalize_canonical_reddit_url(pb_url) if ok_pb_url else canonical_url
            pb_sub, pb_id, pb_slug = _extract_reddit_path_meta(final_canon)
            return {
                "ok": True,
                "source": "pixel_browser",
                "url": url,
                "canonical_url": final_canon,
                "subreddit": pb_sub or subreddit,
                "post_id": pb_id or post_id,
                "slug": pb_slug or slug,
                "title": pb.get("title", ""),
                "content": pb.get("content", ""),
                "untrusted_boundary": '<untrusted_web_payload source="reddit">',
            }
        return {
            "ok": False,
            "url": url,
            "canonical_url": canonical_url,
            "subreddit": subreddit,
            "post_id": post_id,
            "slug": slug,
            "error": block_error,
            "pixel_browser_error": pb.get("error", ""),
            "untrusted_boundary": '<untrusted_web_payload source="reddit">',
        }

    if redirect_code in (403, 429) and not post_id:
        return _try_pixel_fallback(redirect_err or f"HTTP {redirect_code}")

    canon_path = (urllib.parse.urlparse(canonical_url).path or "").rstrip("/")
    if not canon_path or canon_path == "/":
        return {
            "ok": False,
            "url": url,
            "canonical_url": canonical_url,
            "subreddit": subreddit,
            "post_id": post_id,
            "slug": slug,
            "error": redirect_err or "Could not resolve a Reddit thread path.",
            "untrusted_boundary": '<untrusted_web_payload source="reddit">',
        }

    opener = urllib.request.build_opener(_RedditSafeRedirectHandler())
    saw_block = redirect_code in (403, 429)
    last_error = redirect_err or "Failed to fetch Reddit JSON."

    for json_host in ("www.reddit.com", "old.reddit.com"):
        json_url = f"https://{json_host}{canon_path}.json?raw_json=1"
        req = urllib.request.Request(
            json_url,
            headers={
                "User-Agent": _REDDIT_JSON_USER_AGENT,
                "Accept": "application/json",
            },
        )
        try:
            with opener.open(req, timeout=TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, list) and payload:
                post_children = payload[0].get("data", {}).get("children", [])
                if post_children and isinstance(post_children[0], dict):
                    pdata = post_children[0].get("data", {})
                    comments: list[dict[str, Any]] = []
                    if len(payload) > 1 and isinstance(payload[1], dict):
                        for item in payload[1].get("data", {}).get("children", []):
                            if len(comments) >= max(0, int(max_comments)):
                                break
                            if not isinstance(item, dict) or item.get("kind") != "t1":
                                continue
                            cdata = item.get("data", {})
                            body = sanitize_web_text(cdata.get("body", ""))
                            if body:
                                comments.append({
                                    "author": cdata.get("author", ""),
                                    "score": cdata.get("score"),
                                    "body": body,
                                })
                    sub_val = pdata.get("subreddit_name_prefixed") or (
                        f"r/{pdata.get('subreddit')}" if pdata.get("subreddit") else subreddit
                    )
                    return {
                        "ok": True,
                        "source": "reddit_json",
                        "url": url,
                        "canonical_url": canonical_url,
                        "subreddit": sub_val,
                        "post_id": post_id or pdata.get("id", ""),
                        "slug": slug,
                        "title": sanitize_web_text(pdata.get("title", "")),
                        "author": pdata.get("author", ""),
                        "score": pdata.get("score"),
                        "num_comments": pdata.get("num_comments"),
                        "linked_url": pdata.get("url_overridden_by_dest") or pdata.get("url") or "",
                        "selftext": sanitize_web_text(pdata.get("selftext", "")),
                        "comments": comments,
                        "untrusted_boundary": '<untrusted_web_payload source="reddit">',
                    }
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}: {exc.reason}"
            if exc.code in (403, 429):
                saw_block = True
        except (urllib.error.URLError, OSError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
            last_error = str(exc)

    if saw_block:
        return _try_pixel_fallback(last_error)

    return {
        "ok": False,
        "url": url,
        "canonical_url": canonical_url,
        "subreddit": subreddit,
        "post_id": post_id,
        "slug": slug,
        "error": last_error,
        "untrusted_boundary": '<untrusted_web_payload source="reddit">',
    }


def main():
    parser = argparse.ArgumentParser(description="Zero Reddit Discussion Extractor (Google Engine)")
    subparsers = parser.add_subparsers(dest="action", required=True)

    search_p = subparsers.add_parser("search", help="Search Reddit discussions")
    search_p.add_argument("query", help="Search terms or topic")
    search_p.add_argument("-s", "--sub", "--subreddit", dest="subreddit", help="Subreddit filter (e.g. selfhosted, BuyItForLife)")
    search_p.add_argument("-n", "--limit", type=int, default=10, help="Maximum number of results (default: 10)")
    search_p.add_argument(
        "-t", "--recency",
        default="year",
        help="Recency filter: year, month, week, all, or 4-digit year (default: year / past 12 months)"
    )
    search_p.add_argument("--no-cache", action="store_true", help="Bypass cached results")

    fetch_p = subparsers.add_parser("fetch", help="Fetch a Reddit thread or resolve a /s/ share URL")
    fetch_p.add_argument("url", help="Reddit thread or /s/ share URL")
    fetch_p.add_argument("--max-comments", type=int, default=8, help="Maximum top comments to extract (default: 8)")
    fetch_p.add_argument("--json", action="store_true", help="Output JSON (default)")

    raw_argv = sys.argv[1:]
    if raw_argv and raw_argv[0].startswith(("http://", "https://")):
        raw_argv = ["fetch"] + raw_argv

    args = parser.parse_args(raw_argv)

    if args.action == "search":
        res = search_reddit(
            query=args.query,
            subreddit=args.subreddit,
            limit=args.limit,
            recency=args.recency,
            use_cache=not args.no_cache
        )
        print(json.dumps(res, indent=2))
    elif args.action == "fetch":
        res = fetch_reddit_url(
            url=args.url,
            max_comments=args.max_comments,
        )
        print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
