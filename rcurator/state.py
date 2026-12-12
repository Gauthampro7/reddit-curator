"""Pre-mutation snapshot persistence, live diffing, and rollback management."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
from typing import TYPE_CHECKING, Any

from rcurator.reddit_api import _partition_feed_subreddits

if TYPE_CHECKING:
    from rcurator.reddit_api import RedditAPIClient

_VALID_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
_CREATE_LOCK = threading.Lock()

logger = logging.getLogger(__name__)


def _clean_subreddit_name(raw: Any) -> str:
    """Normalize a subreddit entry (string or dict) and strip optional r/ prefix."""
    if raw is None:
        return ""
    if isinstance(raw, dict):
        raw = raw.get("name") or raw.get("display_name") or ""
    text = str(raw).strip()
    if not text:
        return ""
    return re.sub(r"^/?r/", "", text, flags=re.IGNORECASE).strip("/ ")


def _extract_manifest_subreddits(manifest: dict[str, Any]) -> list[str]:
    """Extract deduplicated desired subreddit names across anchors and domain priming."""
    raw_entries: list[Any] = []
    for key in ("anchor_subreddits", "domain_priming_subreddits", "tier1_systems_subreddits"):
        val = manifest.get(key)
        if isinstance(val, list):
            raw_entries.extend(val)

    desired: list[str] = []
    seen: set[str] = set()
    for entry in raw_entries:
        name = _clean_subreddit_name(entry)
        if not name:
            continue
        low = name.lower()
        if low not in seen:
            seen.add(low)
            desired.append(name)
    return desired


def _partition_feed_safe(
    feed_name: str,
    display_name: str,
    subreddits: list[Any],
) -> list[tuple[str, str, list[str]]]:
    """Partition >100-sub custom feeds, falling back gracefully on non-standard test names."""
    deduped: list[str] = []
    seen: set[str] = set()
    for sub in subreddits or []:
        clean = _clean_subreddit_name(sub)
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            deduped.append(clean)
    try:
        return _partition_feed_subreddits(feed_name, display_name, deduped)
    except ValueError:
        return [(feed_name, display_name or feed_name, deduped)]


def _normalize_subscription_list(subscriptions: list[Any] | dict[str, Any] | None) -> list[str]:
    if subscriptions is None:
        return []
    if isinstance(subscriptions, dict):
        out: list[str] = []
        for key, val in subscriptions.items():
            if isinstance(val, dict) and val.get("name"):
                cleaned = _clean_subreddit_name(val["name"])
            else:
                cleaned = _clean_subreddit_name(key)
            if cleaned:
                out.append(cleaned)
        return out
    if isinstance(subscriptions, list):
        return [cleaned for s in subscriptions if (cleaned := _clean_subreddit_name(s))]
    return []


def _coerce_non_negative_int(value: Any, fallback: int) -> int:
    if isinstance(value, bool) or value is None:
        return max(0, int(fallback))
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else max(0, int(fallback))
    except (TypeError, ValueError):
        return max(0, int(fallback))


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically and durably write JSON with strict 0600 file permissions."""
    tmp_name = f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    tmp_path = path.with_name(tmp_name)
    serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise OSError(
            f"Cannot create temporary snapshot file in {path.parent}: {exc}. "
            "Verify the snapshots directory is writable."
        ) from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


class SnapshotManager:
    """Manage 0700/0600 account state snapshots, manifest diffs, and rollbacks."""

    def __init__(self, root_dir: Path | str = Path(".curator_snapshots")) -> None:
        self.root_dir = Path(root_dir).expanduser().resolve()
        self.last_corrupted: list[dict[str, str]] = []

    def _ensure_root_dir(self) -> None:
        if self.root_dir.exists() and not self.root_dir.is_dir():
            raise ValueError(f"Snapshot root path is not a directory: {self.root_dir}")
        try:
            self.root_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root_dir, 0o700)
        except OSError as exc:
            raise OSError(
                f"Cannot initialize snapshot directory {self.root_dir}: {exc}. "
                "Verify directory permissions."
            ) from exc

    def _resolve_snapshot_path(self, snapshot_id: str) -> Path:
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise ValueError("Invalid snapshot_id: must be a non-empty string.")
        if "\x00" in snapshot_id or "/" in snapshot_id or "\\" in snapshot_id or ".." in snapshot_id:
            raise ValueError(f"Invalid snapshot_id {snapshot_id!r}: path traversal is forbidden.")

        stem = snapshot_id[:-5] if snapshot_id.endswith(".json") else snapshot_id
        if not _VALID_SNAPSHOT_ID_RE.fullmatch(stem):
            raise ValueError(
                f"Invalid snapshot_id {snapshot_id!r}: must match ^[A-Za-z0-9][A-Za-z0-9_-]{{0,127}}$."
            )

        candidate = (self.root_dir / f"{stem}.json").resolve()
        if not candidate.is_relative_to(self.root_dir) or candidate.parent != self.root_dir:
            raise ValueError(f"Invalid snapshot_id {snapshot_id!r}: resolved outside snapshot root.")
        return candidate

    def create_snapshot(
        self,
        username: str,
        subscriptions: list[str] | dict[str, Any],
        custom_feeds: list[dict[str, Any]],
        manifest: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a pre-mutation snapshot of subscriptions, custom feeds, and manifest."""
        self._ensure_root_dir()

        sub_list = _normalize_subscription_list(subscriptions)
        feeds_list = [f for f in (custom_feeds or []) if isinstance(f, dict)]
        manifest_name = str(manifest["name"]) if isinstance(manifest, dict) and manifest.get("name") else None

        with _CREATE_LOCK:
            now = datetime.now(timezone.utc)
            ts_slug = now.strftime("%Y%m%dT%H%M%S%fZ")
            user_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", (username or "unknown").strip())[:40] or "unknown"
            base_id = f"snapshot_{ts_slug}_{user_slug}"

            snapshot_id = base_id
            target_path = self._resolve_snapshot_path(snapshot_id)
            suffix = 1
            while target_path.exists():
                snapshot_id = f"{base_id}_{suffix}"
                target_path = self._resolve_snapshot_path(snapshot_id)
                suffix += 1

            created_at = now.isoformat()
            stored = {
                "snapshot_id": snapshot_id,
                "created_at": created_at,
                "username": username,
                "subscriptions_count": len(sub_list),
                "custom_feeds_count": len(feeds_list),
                "subscriptions": sub_list,
                "custom_feeds": feeds_list,
                "manifest_name": manifest_name,
                "manifest": manifest,
            }
            _write_private_json(target_path, stored)

        return {
            "snapshot_id": snapshot_id,
            "created_at": created_at,
            "username": username,
            "path": str(target_path),
            "subscriptions_count": len(sub_list),
            "custom_feeds_count": len(feeds_list),
            "subscriptions": sub_list,
            "custom_feeds": feeds_list,
            "manifest_name": manifest_name,
        }

    def list_corrupted_snapshots(self) -> list[dict[str, str]]:
        """Return metadata about any corrupted snapshot files skipped during the last listing."""
        return list(self.last_corrupted)

    def list_snapshots(self) -> list[dict[str, Any]]:
        """List valid snapshots sorted newest-first, safely skipping corrupted files."""
        self.last_corrupted = []
        if not self.root_dir.exists() or not self.root_dir.is_dir():
            return []

        summaries: list[dict[str, Any]] = []
        try:
            entries = list(self.root_dir.iterdir())
        except OSError as exc:
            logger.warning("Unable to read snapshots directory %s: %s", self.root_dir, exc)
            return []

        for entry in entries:
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                continue
            resolved = entry.resolve()
            if not resolved.is_relative_to(self.root_dir):
                continue
            try:
                data = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self.last_corrupted.append(
                    {"file": entry.name, "path": str(resolved), "reason": f"invalid JSON: {exc}"}
                )
                logger.warning("Skipping corrupted snapshot %s: %s", entry.name, exc)
                continue
            if not isinstance(data, dict):
                self.last_corrupted.append(
                    {"file": entry.name, "path": str(resolved), "reason": "JSON root is not an object"}
                )
                continue
            snap_id = data.get("snapshot_id")
            if not isinstance(snap_id, str) or not snap_id.strip():
                self.last_corrupted.append(
                    {"file": entry.name, "path": str(resolved), "reason": "missing snapshot_id"}
                )
                continue

            raw_subs = data.get("subscriptions", [])
            raw_feeds = data.get("custom_feeds", [])
            if not isinstance(raw_subs, (list, dict)) or not isinstance(raw_feeds, list):
                self.last_corrupted.append(
                    {
                        "file": entry.name,
                        "path": str(resolved),
                        "reason": "corrupted subscriptions or custom_feeds structure",
                    }
                )
                continue

            subs_len = len(raw_subs)
            feeds_len = len(raw_feeds)
            summaries.append(
                {
                    "snapshot_id": snap_id.strip(),
                    "created_at": str(data.get("created_at") or ""),
                    "username": str(data.get("username") or ""),
                    "subscriptions_count": _coerce_non_negative_int(
                        data.get("subscriptions_count"), subs_len
                    ),
                    "custom_feeds_count": _coerce_non_negative_int(
                        data.get("custom_feeds_count"), feeds_len
                    ),
                    "manifest_name": data.get("manifest_name"),
                    "path": str(resolved),
                }
            )

        summaries.sort(key=lambda item: (item["created_at"], item["snapshot_id"]), reverse=True)
        return summaries

    def load_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        """Load a snapshot by exact ID or 'latest', enforcing strict traversal & schema checks."""
        if snapshot_id == "latest":
            available = self.list_snapshots()
            if not available:
                if self.last_corrupted:
                    raise FileNotFoundError(
                        f"No valid snapshots found in {self.root_dir} "
                        f"({len(self.last_corrupted)} corrupted snapshot file(s) skipped)."
                    )
                raise FileNotFoundError(f"No snapshots found in {self.root_dir}.")
            snapshot_id = available[0]["snapshot_id"]

        target_path = self._resolve_snapshot_path(snapshot_id)
        if not target_path.is_file() or target_path.is_symlink():
            raise FileNotFoundError(f"Snapshot {snapshot_id!r} not found.")

        try:
            raw_text = target_path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(
                f"Corrupt snapshot file {snapshot_id!r} ({target_path}): invalid UTF-8 encoding. "
                "Select an earlier snapshot or delete the corrupted file."
            ) from exc
        except OSError as exc:
            raise OSError(f"Failed to read snapshot {snapshot_id!r} at {target_path}: {exc}") from exc

        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Corrupt snapshot file {snapshot_id!r} ({target_path}): malformed JSON at line "
                f"{exc.lineno}, column {exc.colno}. Select an earlier snapshot or delete the corrupted file."
            ) from exc

        if not isinstance(data, dict):
            raise ValueError(
                f"Corrupt snapshot file {snapshot_id!r} ({target_path}): expected a JSON object."
            )

        if "subscriptions" in data and not isinstance(data["subscriptions"], (list, dict)):
            raise ValueError(
                f"Corrupt snapshot file {snapshot_id!r} ({target_path}): 'subscriptions' must be a list or object."
            )
        if "custom_feeds" in data and not isinstance(data["custom_feeds"], list):
            raise ValueError(
                f"Corrupt snapshot file {snapshot_id!r} ({target_path}): 'custom_feeds' must be a list."
            )
        if not data.get("snapshot_id"):
            if "subscriptions" in data or "custom_feeds" in data:
                data["snapshot_id"] = target_path.stem
            else:
                raise ValueError(
                    f"Corrupt snapshot file {snapshot_id!r} ({target_path}): missing required snapshot fields."
                )

        data["path"] = str(target_path)
        return data

    def compute_diff(
        self,
        manifest: dict[str, Any],
        live_subs: list[str] | dict[str, Any],
        live_feeds: list[dict[str, Any]] | None,
        prune: bool = False,
        keep: set[str] | None = None,
    ) -> dict[str, Any]:
        """Compute exact subscription and custom-feed deltas between manifest and live state."""
        if not isinstance(manifest, dict):
            raise ValueError("Manifest must be a JSON object.")

        desired_subs = _extract_manifest_subreddits(manifest)
        desired_map = {s.lower(): s for s in desired_subs}

        live_map: dict[str, str] = {}
        for sub in _normalize_subscription_list(live_subs):
            if sub and sub.lower() not in live_map:
                live_map[sub.lower()] = sub

        to_subscribe = [v for k, v in desired_map.items() if k not in live_map]
        already_subscribed = [live_map[k] for k in desired_map if k in live_map]

        keep_lower = {
            cleaned.lower()
            for x in (keep or set())
            if (cleaned := _clean_subreddit_name(x))
        }
        to_unsubscribe: list[str] = []
        unmanaged_kept: list[str] = []
        for low, orig in live_map.items():
            if low not in desired_map:
                if prune and low not in keep_lower:
                    to_unsubscribe.append(orig)
                else:
                    unmanaged_kept.append(orig)

        safe_live_feeds = live_feeds if isinstance(live_feeds, list) else []
        live_feeds_map: dict[str, dict[str, Any]] = {}
        for f in safe_live_feeds:
            if isinstance(f, dict) and f.get("feed_name"):
                fname = str(f["feed_name"]).strip()
                if fname and fname.lower() not in live_feeds_map:
                    live_feeds_map[fname.lower()] = f

        custom_feeds_diff: dict[str, dict[str, Any]] = {}
        managed_feed_names_lower: set[str] = set()
        raw_manifest_feeds = manifest.get("custom_feeds")
        manifest_feeds = raw_manifest_feeds if isinstance(raw_manifest_feeds, list) else []
        for desired_feed in manifest_feeds:
            if not isinstance(desired_feed, dict) or not desired_feed.get("feed_name"):
                continue
            feed_name = str(desired_feed["feed_name"]).strip()
            display_name = str(desired_feed.get("display_name") or feed_name)
            raw_feed_subs = desired_feed.get("subreddits")
            raw_subs = list(raw_feed_subs) if isinstance(raw_feed_subs, list) else []

            for chunk_name, _chunk_display, final_subs in _partition_feed_safe(
                feed_name, display_name, raw_subs
            ):
                managed_feed_names_lower.add(chunk_name.lower())
                live_match = live_feeds_map.get(chunk_name.lower())
                if live_match is None:
                    custom_feeds_diff[chunk_name] = {
                        "action": "create",
                        "added_subreddits": final_subs,
                        "removed_subreddits": [],
                        "final_subreddits": final_subs,
                    }
                else:
                    raw_existing = live_match.get("subreddits")
                    existing_subs = [
                        cleaned
                        for s in (raw_existing if isinstance(raw_existing, list) else [])
                        if (cleaned := _clean_subreddit_name(s))
                    ]
                    existing_low: dict[str, str] = {}
                    for s in existing_subs:
                        if s.lower() not in existing_low:
                            existing_low[s.lower()] = s
                    desired_low = {s.lower(): s for s in final_subs}
                    added = [s for k, s in desired_low.items() if k not in existing_low]
                    removed = [s for k, s in existing_low.items() if k not in desired_low]
                    action = "unchanged" if (not added and not removed) else "update"
                    custom_feeds_diff[chunk_name] = {
                        "action": action,
                        "added_subreddits": added,
                        "removed_subreddits": removed,
                        "final_subreddits": final_subs,
                    }

        unmanaged_custom_feeds: list[str] = [
            str(f["feed_name"]).strip()
            for f in safe_live_feeds
            if isinstance(f, dict)
            and f.get("feed_name")
            and str(f["feed_name"]).strip().lower() not in managed_feed_names_lower
        ]

        has_changes = bool(
            to_subscribe
            or to_unsubscribe
            or any(entry["action"] != "unchanged" for entry in custom_feeds_diff.values())
        )
        return {
            "to_subscribe": to_subscribe,
            "already_subscribed": already_subscribed,
            "to_unsubscribe": to_unsubscribe,
            "unmanaged_kept": unmanaged_kept,
            "custom_feeds": custom_feeds_diff,
            "unmanaged_custom_feeds": unmanaged_custom_feeds,
            "has_changes": has_changes,
        }

    def rollback(
        self,
        snapshot_id: str,
        api_client: RedditAPIClient,
        dry_run: bool = False,
        allow_account_mismatch: bool = False,
    ) -> dict[str, Any]:
        """Restore subscriptions and custom feeds to the exact state stored in snapshot_id."""
        snapshot = self.load_snapshot(snapshot_id)
        resolved_id = str(snapshot["snapshot_id"])
        snap_user = str(snapshot.get("username") or "").strip()
        api_user = str(getattr(api_client, "username", "") or "").strip()
        if (
            not allow_account_mismatch
            and snap_user
            and api_user
            and snap_user.lower() != api_user.lower()
        ):
            raise ValueError(
                f"Account mismatch: snapshot {resolved_id!r} belongs to u/{snap_user}, "
                f"but active session is u/{api_user}. Pass allow_account_mismatch=True to override."
            )

        target_subs = _normalize_subscription_list(snapshot.get("subscriptions") or [])
        raw_target_feeds = snapshot.get("custom_feeds")
        target_feeds = [
            f for f in (raw_target_feeds if isinstance(raw_target_feeds, list) else []) if isinstance(f, dict)
        ]

        live_feeds = api_client.fetch_custom_feeds()
        sub_sync = api_client.sync_subscriptions(desired=target_subs, dry_run=dry_run, prune=True)

        phase_error: str | None = None
        restored_feeds: dict[str, dict[str, Any]] = {}
        skip_deletions = False
        if target_feeds:
            try:
                restored_feeds = api_client.sync_custom_feeds(target_feeds, dry_run=dry_run)
            except (RuntimeError, OSError, ValueError) as exc:
                phase_error = f"Custom feed restoration interrupted after subscription sync: {exc}"
                skip_deletions = True

        target_feed_names_lower: set[str] = {k.lower() for k in restored_feeds.keys()}
        for f in target_feeds:
            fname = str(f.get("feed_name") or "").strip()
            if not fname:
                continue
            dname = str(f.get("display_name") or fname)
            raw_fsubs = f.get("subreddits")
            fsubs = list(raw_fsubs) if isinstance(raw_fsubs, list) else []
            for chunk_name, _, _ in _partition_feed_safe(fname, dname, fsubs):
                target_feed_names_lower.add(chunk_name.lower())

        deleted_feeds: list[str] = []
        failed_deletions: list[str] = []
        if not skip_deletions:
            for live_feed in live_feeds or []:
                if not isinstance(live_feed, dict):
                    continue
                feed_name = str(live_feed.get("feed_name") or "").strip()
                if not feed_name or feed_name.lower() in target_feed_names_lower:
                    continue
                if dry_run:
                    deleted_feeds.append(feed_name)
                else:
                    target_ref = str(live_feed.get("path") or feed_name)
                    try:
                        deleted = api_client.delete_custom_feed(target_ref, dry_run=False)
                    except (ValueError, RuntimeError, OSError):
                        deleted = False
                    if deleted:
                        deleted_feeds.append(feed_name)
                    else:
                        failed_deletions.append(feed_name)

        failed_subs = list(sub_sync.get("failed", []))
        failed_feeds = {
            k: v for k, v in restored_feeds.items() if isinstance(v, dict) and v.get("status") == "failed"
        }
        feeds_ok = len(failed_feeds) == 0 and phase_error is None
        subs_ok = len(failed_subs) == 0
        result: dict[str, Any] = {
            "snapshot_id": resolved_id,
            "username": snap_user or api_user,
            "dry_run": dry_run,
            "restored_subscriptions": list(sub_sync.get("subscribed", [])),
            "removed_subscriptions": list(sub_sync.get("unsubscribed", [])),
            "restored_custom_feeds": restored_feeds,
            "deleted_custom_feeds": deleted_feeds,
            "failed_subscriptions": failed_subs,
            "failed_custom_feeds": failed_feeds,
            "failed_deletions": failed_deletions,
            "success": bool(subs_ok and feeds_ok and not failed_deletions),
        }
        if phase_error is not None:
            result["error"] = phase_error
        return result
