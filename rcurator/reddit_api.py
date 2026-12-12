"""Pooled Reddit OAuth API client with rate-limit throttling and retry backoff."""

from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import logging
import math
import random
import re
import time
from typing import Any, Mapping

import requests
from requests.adapters import HTTPAdapter

_BASE_URL = "https://oauth.reddit.com"
_FEED_NAME_RE = re.compile(r"^[a-z0-9_]{1,50}$")
_MULTI_PATH_RE = re.compile(r"^/user/[A-Za-z0-9_-]{1,64}/m/[A-Za-z0-9_]{1,50}/?$")
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_SKIP_POST_FALLBACK_STATUSES = frozenset({200, 201, 400, 401, 403, 429, 500, 502, 503, 504})
_VALID_VISIBILITIES = frozenset({"private", "public", "hidden"})
_MAX_CUSTOM_FEED_SUBS = 100

logger = logging.getLogger(__name__)


class RedditAPIError(RuntimeError):
    """Structured error raised when a Reddit OAuth API call fails unrecoverably."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        endpoint: str | None = None,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.endpoint = endpoint
        self.code = code
        self.hint = hint


def _get_header(headers: Mapping[str, Any] | None, name: str) -> str | None:
    """Case-insensitive header lookup supporting both CaseInsensitiveDict and plain dict mocks."""
    if not headers:
        return None
    direct = headers.get(name)
    if direct is not None:
        return str(direct)
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target and value is not None:
            return str(value)
    return None


def _clean_subreddit_name(raw: Any) -> str:
    """Normalize subreddit input by stripping whitespace and optional leading r/ or /r/."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        raw = raw.get("name") or raw.get("display_name") or ""
    text = str(raw).strip()
    if not text:
        return ""
    return re.sub(r"^/?r/", "", text, flags=re.IGNORECASE).strip("/ ")


def _parse_retry_after(raw_value: str) -> float | None:
    """Parse RFC 7231 Retry-After header (numeric seconds or HTTP-date)."""
    text = raw_value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, 60.0)
        return None
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = (dt - datetime.now(timezone.utc)).total_seconds()
    return min(max(0.0, delta), 60.0)


def _extract_error_detail(resp: requests.Response) -> str:
    """Extract a concise, human-readable error message from a Reddit HTTP response."""
    try:
        body = resp.json() if getattr(resp, "text", "") else None
    except ValueError:
        body = None
    if isinstance(body, dict):
        json_block = body.get("json")
        if isinstance(json_block, dict):
            errors = json_block.get("errors")
            if isinstance(errors, list) and errors:
                return str(errors)[:300]
        parts = [
            str(body[k]).strip()
            for k in ("explanation", "message", "reason", "error")
            if body.get(k) not in (None, "")
        ]
        if parts:
            return " — ".join(dict.fromkeys(parts))[:300]
    raw_text = str(getattr(resp, "text", "") or "").strip()
    return raw_text[:300] if raw_text else f"HTTP {resp.status_code}"


def validate_feed_name(feed_name: str) -> str:
    """Validate that a custom feed slug matches Reddit's ^[a-z0-9_]{1,50}$ rule."""
    if not isinstance(feed_name, str) or not _FEED_NAME_RE.fullmatch(feed_name):
        raise ValueError(
            f"Invalid custom feed name {feed_name!r}; must match ^[a-z0-9_]{{1,50}}$."
        )
    return feed_name


def _partition_feed_subreddits(
    feed_name: str,
    display_name: str,
    subreddits: list[Any],
) -> list[tuple[str, str, list[str]]]:
    """Split a custom feed exceeding 100 subreddits into valid <=100-item chunks."""
    validate_feed_name(feed_name)

    deduped: list[str] = []
    seen: set[str] = set()
    for sub in subreddits or []:
        clean = _clean_subreddit_name(sub)
        if not clean:
            continue
        low = clean.lower()
        if low not in seen:
            seen.add(low)
            deduped.append(clean)

    if len(deduped) <= _MAX_CUSTOM_FEED_SUBS:
        return [(feed_name, display_name or feed_name, deduped)]

    chunks: list[tuple[str, str, list[str]]] = []
    for idx, offset in enumerate(range(0, len(deduped), _MAX_CUSTOM_FEED_SUBS), start=1):
        sub_slice = deduped[offset : offset + _MAX_CUSTOM_FEED_SUBS]
        if idx == 1:
            chunk_name = feed_name
            chunk_display = display_name or feed_name
        else:
            suffix = f"_{idx}"
            base = feed_name[: 50 - len(suffix)]
            chunk_name = f"{base}{suffix}"
            base_display = display_name or feed_name
            chunk_display = f"{base_display} ({idx})"
        chunks.append((chunk_name, chunk_display, sub_slice))
    return chunks


def _normalize_subreddit_record(data: dict[str, Any]) -> dict[str, Any]:
    name = _clean_subreddit_name(data.get("display_name") or data.get("name") or "")
    fullname = str(data.get("name") or "")
    if not fullname.startswith("t5_") and data.get("id"):
        fullname = f"t5_{data['id']}"
    raw_subs = data.get("subscribers")
    try:
        subscribers = int(raw_subs) if raw_subs is not None and not isinstance(raw_subs, bool) else 0
    except (TypeError, ValueError):
        subscribers = 0
    return {
        "name": name,
        "fullname": fullname,
        "subscribers": max(0, subscribers),
        "over18": bool(data.get("over18", False)),
        "public_description": str(data.get("public_description") or ""),
        "url": str(data.get("url") or f"/r/{name}/"),
    }


class RedditAPIClient:
    """Pooled Reddit OAuth API client with proactive rate-limit awareness."""

    def __init__(
        self,
        access_token: str,
        username: str,
        *,
        max_retries: int = 4,
        timeout: float = 15.0,
        session: requests.Session | None = None,
    ) -> None:
        if not isinstance(access_token, str) or not access_token.strip():
            raise ValueError("access_token must be a non-empty string.")
        if not isinstance(username, str) or not username.strip():
            raise ValueError("username must be a non-empty string.")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int):
            raise ValueError(f"max_retries must be a non-negative integer, got {max_retries!r}.")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ValueError(f"timeout must be a positive finite number, got {timeout!r}.")

        self.access_token = access_token.strip()
        self.username = username.strip()
        self.max_retries = max(0, int(max_retries))
        self.timeout = float(timeout)

        if session is not None:
            self.session = session
        else:
            self.session = requests.Session()
            adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10)
            self.session.mount("https://", adapter)
            self.session.mount("http://", adapter)

        self.session.headers.update(
            {
                "Authorization": f"Bearer {self.access_token}",
                "User-Agent": f"linux:reddit-curator:2.0.0 (by /u/{self.username})",
            }
        )

    def _compute_retry_delay(self, attempt: int, response: requests.Response | None = None) -> float:
        if response is not None:
            retry_after = _get_header(response.headers, "Retry-After")
            if retry_after is not None:
                parsed = _parse_retry_after(retry_after)
                if parsed is not None:
                    return parsed
        base = min(30.0, 1.0 * (2**attempt))
        return base * random.uniform(0.5, 1.0)

    def _apply_proactive_ratelimit(self, response: requests.Response) -> None:
        remaining_raw = _get_header(response.headers, "x-ratelimit-remaining")
        if remaining_raw is None:
            return
        try:
            remaining = float(remaining_raw)
        except (TypeError, ValueError):
            return
        if not math.isfinite(remaining):
            return
        if remaining < 2.0:
            reset_raw = _get_header(response.headers, "x-ratelimit-reset")
            sleep_for = 1.0
            if reset_raw is not None:
                try:
                    parsed_reset = float(reset_raw)
                    if math.isfinite(parsed_reset):
                        sleep_for = max(0.1, min(parsed_reset, 60.0))
                except (TypeError, ValueError):
                    sleep_for = 1.0
            logger.info(
                "Reddit API proactive rate-limit throttle (remaining=%.1f); sleeping %.2fs.",
                remaining,
                sleep_for,
            )
            time.sleep(sleep_for)

    def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> requests.Response:
        url = endpoint if endpoint.startswith("http") else f"{_BASE_URL}{endpoint}"
        merged_params = dict(params or {})
        merged_params["raw_json"] = 1

        last_exc: requests.RequestException | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self.session.request(
                    method=method.upper(),
                    url=url,
                    params=merged_params,
                    data=data,
                    timeout=self.timeout,
                )
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    time.sleep(self._compute_retry_delay(attempt))
                    continue
                raise

            if resp.status_code in _RETRYABLE_STATUS_CODES and attempt < self.max_retries:
                time.sleep(self._compute_retry_delay(attempt, resp))
                continue

            self._apply_proactive_ratelimit(resp)
            return resp

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Unreachable retry loop exit")

    def _parse_json_response(self, resp: requests.Response, endpoint: str) -> Any:
        """Validate HTTP status and parse JSON, raising structured RedditAPIError on failure."""
        status = int(resp.status_code)
        if status == 401:
            hint = "Reload https://www.reddit.com in your debugging browser and ensure you are signed in."
            raise RedditAPIError(
                f"Reddit OAuth session expired or unauthorized (HTTP 401) calling {endpoint}. {hint}",
                status_code=401,
                endpoint=endpoint,
                code="reddit_unauthorized",
                hint=hint,
            )
        if status == 403:
            hint = "Verify your Reddit session is active and your account is not restricted."
            raise RedditAPIError(
                f"Reddit API rejected access (HTTP 403) calling {endpoint}: {_extract_error_detail(resp)}",
                status_code=403,
                endpoint=endpoint,
                code="reddit_forbidden",
                hint=hint,
            )
        if status == 429:
            hint = "Reddit rate limit reached. Wait 60 seconds and retry."
            raise RedditAPIError(
                f"Reddit API rate limit exceeded (HTTP 429) on {endpoint} after retries. {hint}",
                status_code=429,
                endpoint=endpoint,
                code="reddit_rate_limited",
                hint=hint,
            )
        if status >= 500:
            hint = "Reddit servers are temporarily unavailable; retry in a moment."
            raise RedditAPIError(
                f"Reddit API server error (HTTP {status}) on {endpoint}: {_extract_error_detail(resp)}",
                status_code=status,
                endpoint=endpoint,
                code="reddit_server_error",
                hint=hint,
            )
        if status >= 400:
            raise RedditAPIError(
                f"Reddit API request to {endpoint} failed (HTTP {status}): {_extract_error_detail(resp)}",
                status_code=status,
                endpoint=endpoint,
                code="reddit_http_error",
            )
        try:
            return resp.json()
        except ValueError as exc:
            hint = "Reddit returned a non-JSON response (possible CDN or maintenance page); retry shortly."
            raise RedditAPIError(
                f"Reddit API returned invalid JSON for {endpoint} (HTTP {status}): {exc}",
                status_code=status,
                endpoint=endpoint,
                code="reddit_invalid_json",
                hint=hint,
            ) from exc

    def fetch_all_subscriptions(self, max_pages: int = 50) -> dict[str, dict[str, Any]]:
        """Paginate all user subreddit subscriptions with cycle protection."""
        if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages <= 0:
            raise ValueError(f"max_pages must be a positive integer, got {max_pages!r}.")

        subscriptions: dict[str, dict[str, Any]] = {}
        seen_cursors: set[str] = set()
        after: str | None = None

        for page_idx in range(max_pages):
            params: dict[str, Any] = {"limit": 100}
            if after is not None:
                params["after"] = after

            try:
                resp = self._request("GET", "/subreddits/mine/subscriber", params=params)
            except requests.RequestException as exc:
                hint = "Check your internet connection and verify https://oauth.reddit.com is reachable."
                raise RedditAPIError(
                    f"Network error fetching Reddit subscriptions (page {page_idx + 1}): {exc}",
                    endpoint="/subreddits/mine/subscriber",
                    code="reddit_network_error",
                    hint=hint,
                ) from exc
            payload = self._parse_json_response(resp, "/subreddits/mine/subscriber")
            listing = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(listing, dict):
                break

            children = listing.get("children")
            if isinstance(children, list):
                for child in children:
                    if not isinstance(child, dict):
                        continue
                    sub_data = child.get("data")
                    if not isinstance(sub_data, dict):
                        continue
                    record = _normalize_subreddit_record(sub_data)
                    if record["name"]:
                        subscriptions[record["name"].lower()] = record

            next_after = listing.get("after")
            if not next_after:
                break
            cursor = str(next_after)
            if cursor in seen_cursors:
                # Cycle guard against repeated pagination cursors.
                logger.warning("Stopped subscription pagination due to repeated cursor %r.", cursor)
                break
            if page_idx + 1 >= max_pages:
                logger.warning(
                    "Subscription pagination reached max_pages=%d with more pages remaining (%d loaded).",
                    max_pages,
                    len(subscriptions),
                )
                break
            seen_cursors.add(cursor)
            after = cursor

        return subscriptions

    def fetch_custom_feeds(self) -> list[dict[str, Any]]:
        """Fetch all user custom feeds (multis) via /api/multi/mine."""
        try:
            resp = self._request("GET", "/api/multi/mine")
        except requests.RequestException as exc:
            hint = "Check your internet connection and verify https://oauth.reddit.com is reachable."
            raise RedditAPIError(
                f"Network error fetching custom feeds: {exc}",
                endpoint="/api/multi/mine",
                code="reddit_network_error",
                hint=hint,
            ) from exc
        payload = self._parse_json_response(resp, "/api/multi/mine")
        if not isinstance(payload, list):
            return []

        feeds: list[dict[str, Any]] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            data = item.get("data") if isinstance(item.get("data"), dict) else item
            if not isinstance(data, dict):
                continue
            raw_subs = data.get("subreddits")
            sub_names: list[str] = []
            if isinstance(raw_subs, list):
                for entry in raw_subs:
                    cleaned = _clean_subreddit_name(entry)
                    if cleaned:
                        sub_names.append(cleaned)

            feeds.append(
                {
                    "feed_name": str(data.get("name") or ""),
                    "display_name": str(data.get("display_name") or data.get("name") or ""),
                    "path": str(data.get("path") or ""),
                    "description_md": str(data.get("description_md") or ""),
                    "icon_name": str(data.get("icon_name") or ""),
                    "visibility": str(data.get("visibility") or "private"),
                    "subreddits": sub_names,
                }
            )
        return feeds

    def _mutate_subscription(self, action: str, sr_name: str) -> tuple[bool, int | None, str]:
        try:
            resp = self._request(
                "POST",
                "/api/subscribe",
                data={"action": action, "sr_name": sr_name, "api_type": "json"},
            )
        except requests.RequestException as exc:
            return False, None, f"Network error during {action} for r/{sr_name}: {exc}"

        if resp.status_code not in (200, 201, 204):
            return False, resp.status_code, _extract_error_detail(resp)

        try:
            body = resp.json() if getattr(resp, "text", "") else {}
        except ValueError:
            body = {}
        if isinstance(body, dict):
            json_block = body.get("json")
            errors = json_block.get("errors", []) if isinstance(json_block, dict) else []
            if isinstance(errors, list) and errors:
                return False, resp.status_code, str(errors)
            if body.get("error"):
                return False, resp.status_code, _extract_error_detail(resp)
        return True, resp.status_code, ""

    def sync_subscriptions(
        self,
        desired: list[str],
        dry_run: bool = False,
        prune: bool = False,
        keep: set[str] | None = None,
    ) -> dict[str, Any]:
        """Delta-sync subscriptions against live account state, with opt-in pruning."""
        live = self.fetch_all_subscriptions()

        desired_map: dict[str, str] = {}
        for sub in desired or []:
            clean = _clean_subreddit_name(sub)
            if clean and clean.lower() not in desired_map:
                desired_map[clean.lower()] = clean

        already_subscribed = [live[k]["name"] for k in desired_map if k in live]
        to_subscribe = [v for k, v in desired_map.items() if k not in live]

        keep_lower = {
            cleaned.lower()
            for x in (keep or set())
            if (cleaned := _clean_subreddit_name(x))
        }
        to_unsubscribe: list[str] = []
        kept_unmanaged: list[str] = []
        for low, record in live.items():
            if low not in desired_map:
                if prune and low not in keep_lower:
                    to_unsubscribe.append(record["name"])
                else:
                    kept_unmanaged.append(record["name"])

        if dry_run:
            return {
                "dry_run": True,
                "already_subscribed": already_subscribed,
                "subscribed": to_subscribe,
                "unsubscribed": to_unsubscribe,
                "kept_unmanaged": kept_unmanaged,
                "failed": [],
            }

        subscribed: list[str] = []
        unsubscribed: list[str] = []
        failed: list[dict[str, Any]] = []

        for sub in to_subscribe:
            ok, status_code, err = self._mutate_subscription("sub", sub)
            if ok:
                subscribed.append(sub)
            else:
                failed.append(
                    {"name": sub, "action": "sub", "status_code": status_code, "error": err}
                )

        for sub in to_unsubscribe:
            ok, status_code, err = self._mutate_subscription("unsub", sub)
            if ok:
                unsubscribed.append(sub)
            else:
                failed.append(
                    {"name": sub, "action": "unsub", "status_code": status_code, "error": err}
                )

        return {
            "dry_run": False,
            "already_subscribed": already_subscribed,
            "subscribed": subscribed,
            "unsubscribed": unsubscribed,
            "kept_unmanaged": kept_unmanaged,
            "failed": failed,
        }

    def sync_custom_feeds(
        self,
        feeds: list[dict[str, Any]],
        dry_run: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Create or update custom feeds with validation and >100-subreddit splitting."""
        results: dict[str, dict[str, Any]] = {}
        user_lower = self.username.lower()

        for idx, feed in enumerate(feeds or []):
            if not isinstance(feed, dict):
                err_key = f"<invalid_feed_{idx}>"
                results[err_key] = {
                    "status": "failed",
                    "http_code": None,
                    "endpoint": f"/api/multi/user/{user_lower}/m/{err_key}",
                    "path": f"/user/{user_lower}/m/{err_key}",
                    "subreddits": [],
                    "error": f"Custom feed entry at index {idx} must be an object, got {type(feed).__name__}.",
                }
                continue

            raw_name = str(feed.get("feed_name") or "").strip()
            display_name = str(feed.get("display_name") or raw_name)
            description_md = str(feed.get("description_md") or "")
            icon_name = str(feed.get("icon_name") or "")
            raw_visibility = str(feed.get("visibility") or "private").strip().lower()
            visibility = raw_visibility if raw_visibility in _VALID_VISIBILITIES else "private"
            raw_subs = feed.get("subreddits")
            subreddits = list(raw_subs) if isinstance(raw_subs, list) else []

            try:
                partitions = _partition_feed_subreddits(raw_name, display_name, subreddits)
            except ValueError as exc:
                err_key = raw_name or f"<empty_{idx}>" if "<empty>" in results else (raw_name or "<empty>")
                results[err_key] = {
                    "status": "failed",
                    "http_code": None,
                    "endpoint": f"/api/multi/user/{user_lower}/m/{err_key}",
                    "path": f"/user/{user_lower}/m/{err_key}",
                    "subreddits": [c for s in subreddits if (c := _clean_subreddit_name(s))],
                    "error": str(exc),
                }
                continue

            for chunk_name, chunk_display, chunk_subs in partitions:
                multipath = f"/user/{user_lower}/m/{chunk_name}"
                endpoint = f"/api/multi{multipath}"

                if dry_run:
                    results[chunk_name] = {
                        "status": "dry_run",
                        "http_code": None,
                        "endpoint": endpoint,
                        "path": multipath,
                        "subreddits": chunk_subs,
                        "error": None,
                    }
                    continue

                model_payload = {
                    "display_name": chunk_display,
                    "description_md": description_md,
                    "icon_name": icon_name,
                    "key_color": "#CEE3F8",
                    "visibility": visibility,
                    "weighting_scheme": "classic",
                    "subreddits": [{"name": s} for s in chunk_subs],
                }
                form_data = {"model": json.dumps(model_payload)}

                try:
                    resp = self._request("PUT", endpoint, data=form_data)
                    if resp.status_code not in _SKIP_POST_FALLBACK_STATUSES:
                        resp = self._request("POST", endpoint, data=form_data)
                except requests.RequestException as exc:
                    results[chunk_name] = {
                        "status": "failed",
                        "http_code": None,
                        "endpoint": endpoint,
                        "path": multipath,
                        "subreddits": chunk_subs,
                        "error": f"Network error syncing custom feed '{chunk_name}': {exc}",
                    }
                    continue

                if resp.status_code in (200, 201):
                    resp_path = multipath
                    try:
                        body = resp.json()
                        if isinstance(body, dict):
                            data_block = body.get("data")
                            if isinstance(data_block, dict) and data_block.get("path"):
                                resp_path = str(data_block["path"])
                    except ValueError:
                        pass
                    results[chunk_name] = {
                        "status": "success",
                        "http_code": resp.status_code,
                        "endpoint": endpoint,
                        "path": resp_path,
                        "subreddits": chunk_subs,
                        "error": None,
                    }
                else:
                    results[chunk_name] = {
                        "status": "failed",
                        "http_code": resp.status_code,
                        "endpoint": endpoint,
                        "path": multipath,
                        "subreddits": chunk_subs,
                        "error": _extract_error_detail(resp),
                    }

        return results

    def delete_custom_feed(self, path_or_name: str, dry_run: bool = False) -> bool:
        """Delete a custom feed by validated path (/user/.../m/...) or validated feed_name."""
        if not isinstance(path_or_name, str) or not path_or_name.strip():
            raise ValueError("Custom feed path or name must be a non-empty string.")
        cleaned = path_or_name.strip()
        if cleaned.startswith("/user/"):
            if ".." in cleaned or "?" in cleaned or "#" in cleaned or not _MULTI_PATH_RE.fullmatch(cleaned):
                raise ValueError(
                    f"Invalid custom feed path {path_or_name!r}; expected '/user/<username>/m/<feed_name>'."
                )
            endpoint = f"/api/multi{cleaned.rstrip('/')}"
        else:
            validate_feed_name(cleaned)
            endpoint = f"/api/multi/user/{self.username.lower()}/m/{cleaned}"
        if dry_run:
            return True
        try:
            resp = self._request("DELETE", endpoint)
        except requests.RequestException:
            return False
        return resp.status_code in (200, 204)

    def search_subreddits(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        """Search Reddit communities via /subreddits/search?raw_json=1."""
        if not isinstance(query, str) or not query.strip():
            return []
        if isinstance(limit, bool):
            raise ValueError("limit must be an integer.")
        bounded_limit = max(1, min(int(limit), 100))
        try:
            resp = self._request(
                "GET",
                "/subreddits/search",
                params={"q": query.strip(), "limit": bounded_limit},
            )
        except requests.RequestException as exc:
            hint = "Check your internet connection and verify https://oauth.reddit.com is reachable."
            raise RedditAPIError(
                f"Network error searching Reddit subreddits for {query!r}: {exc}",
                endpoint="/subreddits/search",
                code="reddit_network_error",
                hint=hint,
            ) from exc
        payload = self._parse_json_response(resp, "/subreddits/search")
        listing = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(listing, dict):
            return []

        results: list[dict[str, Any]] = []
        children = listing.get("children")
        if isinstance(children, list):
            for child in children:
                if not isinstance(child, dict):
                    continue
                sub_data = child.get("data")
                if isinstance(sub_data, dict):
                    rec = _normalize_subreddit_record(sub_data)
                    if rec["name"]:
                        results.append(rec)
        return results
