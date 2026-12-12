"""Local HTTP studio server and backend adapter for reddit-curator.

Provides a zero-external-dependency ``ThreadingHTTPServer`` bound strictly to
loopback addresses with DNS-rebinding guards, per-boot CSRF protection, path
traversal validation, in-memory upload caps, and workspace blocklists.
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import math
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8420
DEFAULT_CDP_PORT = 9222
MAX_UPLOAD_BYTES = 15 * 1024 * 1024  # 15 MiB hard cap
MAX_JSON_BODY_BYTES = 8 * 1024 * 1024

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LOOPBACK_HOST_HEADERS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})

SENSITIVE_SYSTEM_DIRS: tuple[str, ...] = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/root",
    "/var",
    "/boot",
)

SENSITIVE_HOME_REL_DIRS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".config/gcloud",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    ".config/reddit-curator",
    ".local/share/keyrings",
    ".password-store",
)

MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".txt": "text/plain; charset=utf-8",
}

_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_CUSTOM_PRESET_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,48}$")
_RESERVED_PRESET_KEYS = frozenset({"save"})
_SECRET_KEYS = frozenset(
    {"access_token", "cookies", "cookie", "token_v2", "oauth_token", "github_token", "authorization"}
)

_BROWSER_RECOVERY_HINT = (
    "Click 'Open Reddit Browser' (or launch Chromium/Chrome/Brave with --remote-debugging-port) "
    "and sign in to https://www.reddit.com, then retry."
)
_MANIFEST_SCHEMA_HINT = (
    "Provide a JSON object containing at least one non-empty list under "
    "'anchor_subreddits', 'domain_priming_subreddits', or 'custom_feeds'."
)


def _default_error_code(status: int) -> str:
    mapping = {
        400: "BAD_REQUEST",
        403: "FORBIDDEN",
        404: "NOT_FOUND",
        405: "METHOD_NOT_ALLOWED",
        408: "REQUEST_TIMEOUT",
        409: "CONFLICT",
        411: "LENGTH_REQUIRED",
        413: "PAYLOAD_TOO_LARGE",
        422: "UNPROCESSABLE_ENTITY",
        429: "RATE_LIMITED",
        500: "INTERNAL_ERROR",
        503: "SERVICE_UNAVAILABLE",
        504: "TIMEOUT",
    }
    return mapping.get(int(status), "REQUEST_ERROR")


def _default_error_hint(status: int, code: str) -> str:
    code_hints = {
        "INVALID_HOST": "Access Web Studio only via a loopback address (127.0.0.1, localhost, or [::1]).",
        "INVALID_ORIGIN": "Send requests only from the local Web Studio page on loopback.",
        "INVALID_CSRF": "Refresh the studio page or fetch GET /api/status to obtain a fresh X-Curator-Token.",
        "FORBIDDEN_PATH": "Choose a path inside $HOME or /tmp that is not a protected system or credential directory.",
        "METHOD_NOT_ALLOWED": "Use the HTTP method listed in the Allow response header for this endpoint.",
        "PRESET_NOT_FOUND": "Fetch GET /api/presets to see the list of available built-in and custom preset IDs.",
        "INVALID_PRESET_KEY": "Use a lowercase slug (2-49 chars) matching ^[a-z0-9][a-z0-9_-]{1,48}$, e.g. 'my_systems_diet'.",
        "BUILTIN_PRESET_IMMUTABLE": "Built-in presets cannot be overwritten. Choose a different custom preset key.",
        "PRESET_EXISTS": "Pass 'overwrite': true to replace the existing custom preset, or choose a different key.",
        "SNAPSHOT_NOT_FOUND": "Run a live sync first to record a snapshot, or check GET /api/snapshots.",
        "BROWSER_NOT_FOUND": "Install Chromium, Google Chrome, or Brave (RPM or Flatpak), or set browser selection to Auto.",
        "CORRUPT_PRESET": "Repair or restore the preset JSON file in presets/ and retry.",
        "CORRUPT_SNAPSHOT": "Select a different snapshot from GET /api/snapshots or remove the damaged snapshot file.",
        "INVALID_JSON": "Send a valid UTF-8 JSON object without trailing commas, NaN, or Infinity literals.",
        "INCOMPLETE_BODY": "Retry the request and ensure the full payload matches Content-Length.",
        "INVALID_MANIFEST": _MANIFEST_SCHEMA_HINT,
        "INVALID_CDP_PORT": "Enter an integer port between 1024 and 65535 (default: 9222).",
        "WORKSPACE_NOT_FOUND": "Verify the local workspace directory exists under $HOME or /tmp and is readable.",
        "EMPTY_UPLOAD": "Select a non-empty .pdf, .txt, .md, or .tex resume file to upload.",
        "INVALID_MULTIPART": "Send either a valid multipart/form-data upload with a file field or raw bytes with X-Filename.",
        "RESUME_PARSE_ERROR": "Upload a valid .pdf, .txt, .md, or .tex resume file (up to 15 MiB).",
        "OPERATION_IN_PROGRESS": "Wait for the active live sync or rollback operation to finish before starting another.",
        "LENGTH_REQUIRED": "Include an explicit Content-Length header rather than chunked transfer encoding.",
        "PAYLOAD_TOO_LARGE": "Reduce the file or JSON payload size below the configured limit and retry.",
        "GITHUB_RATE_LIMITED": (
            "Add an optional GitHub Personal Access Token to raise the API limit from 60 to 5,000 req/hr, "
            "or generate offline using a topic query, resume, or local workspace."
        ),
        "GITHUB_USER_NOT_FOUND": "Double-check the GitHub username spelling or use another signal source.",
        "GITHUB_UNAVAILABLE": "Check internet connectivity or generate offline using a topic query, resume, or local workspace.",
        "CDP_UNAVAILABLE": _BROWSER_RECOVERY_HINT,
        "NETWORK_UNAVAILABLE": "Check your local browser CDP connection and internet access, then retry.",
        "ONTOLOGY_UNAVAILABLE": "Verify curator_data/subreddit_ontology.json exists and contains valid JSON.",
        "DEPENDENCY_UNAVAILABLE": "Reinstall or verify the rcurator package modules and restart Web Studio.",
        "BROWSER_LAUNCH_FAILED": "Check that no conflicting process owns the debug port or try a different CDP port.",
        "TIMEOUT": "Retry the operation or check that the browser/network is responsive.",
    }
    if code in code_hints:
        return code_hints[code]
    status_int = int(status)
    if status_int == 400:
        return "Check the request parameters and JSON payload format, then retry."
    if status_int == 403:
        return "Verify local loopback headers, CSRF token, and allowed paths."
    if status_int == 404:
        return "Verify the requested route or resource identifier exists."
    if status_int == 503:
        return "Verify the required local browser or service is running, or use an offline dry-run."
    if status_int == 504:
        return "Retry the operation after confirming the browser or network is responsive."
    return "Retry the request or restart the local Web Studio server if the problem persists."


def build_error_payload(
    status: int,
    message: str,
    *,
    code: str | None = None,
    hint: str | None = None,
) -> dict[str, Any]:
    """Build a consistent, user-friendly JSON error envelope."""
    resolved_code = (code or _default_error_code(int(status))).strip().upper()
    clean_msg = _sanitize_error_message(message, "Request error.")
    resolved_hint = _sanitize_error_message(hint or "", "") or _default_error_hint(int(status), resolved_code)
    return {
        "ok": False,
        "error": clean_msg,
        "code": resolved_code,
        "hint": resolved_hint,
    }


class StudioHTTPError(Exception):
    """Structured HTTP error raised during request validation or dispatch."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = int(status)
        self.message = message
        self.code = code or _default_error_code(self.status)
        self.hint = hint or _default_error_hint(self.status, self.code)

    def to_payload(self) -> dict[str, Any]:
        return build_error_payload(self.status, self.message, code=self.code, hint=self.hint)


def validate_loopback_bind_host(host: str) -> str:
    """Validate that the bind address is strictly loopback."""
    normalized = (host or "").strip()
    if normalized not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refusing non-loopback bind address {host!r}; only 127.0.0.1, localhost, or ::1 are allowed."
        )
    return normalized


def validate_host_header(host_header: str | None) -> bool:
    """Verify the HTTP Host header names a loopback host with optional valid port."""
    if not host_header:
        return False
    raw = host_header.strip().lower()
    if not raw or any(ch.isspace() for ch in raw):
        return False

    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[: end + 1]
        rest = raw[end + 1 :]
        if host_part != "[::1]":
            return False
        if not rest:
            return True
        if not rest.startswith(":"):
            return False
        port_str = rest[1:]
        return port_str.isdigit() and 1 <= int(port_str) <= 65535

    if ":" in raw:
        parts = raw.split(":")
        if len(parts) != 2:
            return False
        host_part, port_str = parts
        if host_part not in ("127.0.0.1", "localhost"):
            return False
        return port_str.isdigit() and 1 <= int(port_str) <= 65535

    return raw in ("127.0.0.1", "localhost")


def validate_origin_header(origin_header: str | None) -> bool:
    """Verify Origin header (when provided) comes from a loopback HTTP(S) origin."""
    if origin_header is None:
        return True
    raw = origin_header.strip()
    if not raw or raw.lower() == "null":
        return False
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _is_relative_to_any(candidate: Path, bases: list[Path]) -> bool:
    for base in bases:
        try:
            if candidate == base or candidate.is_relative_to(base):
                return True
        except ValueError:
            continue
    return False


def validate_workspace_path(raw_path: str) -> Path:
    """Validate a user-supplied workspace directory against sensitive blocklists.

    Blocks system directories and sensitive credential/browser directories under
    ``$HOME``, and restricts scanning strictly to existing directories inside
    ``$HOME`` or ``/tmp`` (including Fedora Silverblue/Atomic ``/var/home``).
    """
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "Workspace path must be a non-empty string.",
            code="INVALID_PARAMETER",
            hint="Enter an absolute or ~/ directory path under $HOME or /tmp.",
        )

    expanded = os.path.expanduser(raw_path.strip())
    lexical = Path(os.path.abspath(expanded))
    try:
        resolved = Path(expanded).resolve()
    except OSError as exc:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            f"Invalid workspace path: {exc}",
            code="INVALID_PARAMETER",
            hint="Verify the workspace directory path syntax and permissions.",
        ) from exc

    system_bases = [Path(d) for d in SENSITIVE_SYSTEM_DIRS]
    system_bases.extend(Path(d).resolve() for d in SENSITIVE_SYSTEM_DIRS if Path(d).exists())

    home_raw = Path(os.path.expanduser("~"))
    home_path = Path.home()
    home_resolved = home_path.resolve()
    home_roots = [home_raw, home_path, home_resolved]
    home_is_system_dir = any(home_resolved == sb for sb in system_bases)

    sensitive_home_bases: list[Path] = []
    for rel in SENSITIVE_HOME_REL_DIRS:
        sensitive_home_bases.append(home_raw / rel)
        sensitive_home_bases.append(home_path / rel)
        sensitive_home_bases.append(home_resolved / rel)
        candidate_res = (home_resolved / rel).resolve()
        sensitive_home_bases.append(candidate_res)

    if _is_relative_to_any(lexical, sensitive_home_bases) or _is_relative_to_any(resolved, sensitive_home_bases):
        raise StudioHTTPError(
            HTTPStatus.FORBIDDEN,
            f"Access denied: {raw_path!r} is within a protected system or credential directory.",
            code="FORBIDDEN_PATH",
        )

    lexical_in_sys = _is_relative_to_any(lexical, system_bases) and (
        home_is_system_dir or not _is_relative_to_any(lexical, home_roots)
    )
    resolved_in_sys = _is_relative_to_any(resolved, system_bases) and (
        home_is_system_dir or not _is_relative_to_any(resolved, [home_resolved])
    )
    if lexical_in_sys or resolved_in_sys:
        raise StudioHTTPError(
            HTTPStatus.FORBIDDEN,
            f"Access denied: {raw_path!r} is within a protected system or credential directory.",
            code="FORBIDDEN_PATH",
        )

    tmp_raw = Path("/tmp")
    tmp_resolved = tmp_raw.resolve()
    allowed_roots = [home_raw, home_path, home_resolved, tmp_raw, tmp_resolved]
    if not (_is_relative_to_any(resolved, allowed_roots) and _is_relative_to_any(lexical, allowed_roots)):
        raise StudioHTTPError(
            HTTPStatus.FORBIDDEN,
            "Workspace path must reside under $HOME or /tmp.",
            code="FORBIDDEN_PATH",
        )

    if not resolved.exists():
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            f"Workspace directory does not exist: {raw_path!r}",
            code="WORKSPACE_NOT_FOUND",
        )
    if not resolved.is_dir():
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            f"Workspace path is not a directory: {raw_path!r}",
            code="WORKSPACE_NOT_FOUND",
            hint="Provide the path to a project folder (not an individual file).",
        )

    return resolved


def validate_safe_identifier(raw_id: str, label: str = "identifier") -> str:
    """Reject traversal sequences, slashes, or invalid identifier characters."""
    if not isinstance(raw_id, str):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            f"Invalid {label}.",
            code="INVALID_PARAMETER",
        )
    decoded = urllib.parse.unquote(raw_id)
    if (
        not decoded
        or "\x00" in decoded
        or "/" in decoded
        or "\\" in decoded
        or ".." in decoded
        or decoded.startswith(".")
    ):
        raise StudioHTTPError(
            HTTPStatus.FORBIDDEN,
            f"Invalid or unsafe {label}: {raw_id!r}",
            code="FORBIDDEN_PATH",
            hint=f"Use a plain {label} containing only letters, digits, underscores, dots, or hyphens.",
        )
    if not _SAFE_NAME_RE.match(decoded):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            f"Malformed {label}: {raw_id!r}",
            code="INVALID_PARAMETER",
            hint=f"Use a {label} matching [A-Za-z0-9_.-] (1-128 chars).",
        )
    return decoded


def resolve_safe_child(
    base_dir: Path,
    rel_path: str,
    must_exist: bool = False,
    *,
    not_found_code: str = "NOT_FOUND",
    not_found_hint: str | None = None,
) -> Path:
    """Resolve a relative path inside ``base_dir`` and enforce ``is_relative_to``."""
    if not isinstance(rel_path, str) or "\x00" in rel_path:
        raise StudioHTTPError(HTTPStatus.FORBIDDEN, "Invalid asset path.", code="FORBIDDEN_PATH")
    decoded = urllib.parse.unquote(rel_path).lstrip("/")
    if not decoded or "\\" in decoded:
        raise StudioHTTPError(HTTPStatus.FORBIDDEN, "Invalid asset path.", code="FORBIDDEN_PATH")
    parts = decoded.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise StudioHTTPError(HTTPStatus.FORBIDDEN, "Path traversal is forbidden.", code="FORBIDDEN_PATH")

    base_resolved = base_dir.resolve()
    target = (base_resolved / decoded).resolve()
    if not target.is_relative_to(base_resolved) or target == base_resolved:
        raise StudioHTTPError(HTTPStatus.FORBIDDEN, "Path escapes allowed directory.", code="FORBIDDEN_PATH")
    if must_exist and not target.is_file():
        raise StudioHTTPError(
            HTTPStatus.NOT_FOUND,
            f"Not found: {decoded}",
            code=not_found_code,
            hint=not_found_hint,
        )
    return target


def sanitize_filename(raw_name: str | None, default: str = "resume.pdf") -> str:
    """Return a clean basename with control characters stripped."""
    if not raw_name:
        return default
    name = os.path.basename(urllib.parse.unquote(raw_name)).strip()
    name = re.sub(r"[\x00-\x1f\x7f/\\]+", "_", name)
    if not name or name in (".", ".."):
        return default
    return name[:160]


def _extract_disposition_filename(header_text: str) -> str | None:
    """Extract filename from Content-Disposition supporting RFC 5987, quoted, and unquoted forms."""
    ext_match = re.search(
        r"""(?:^|[;\s])filename\*\s*=\s*"?(?P<val>[^;\r\n"]+)"?""",
        header_text,
        flags=re.IGNORECASE,
    )
    if ext_match is not None:
        raw_ext = ext_match.group("val").strip()
        parts = raw_ext.split("'", 2)
        if len(parts) == 3:
            charset, _lang, encoded_name = parts
            encoding = charset.strip() or "utf-8"
            try:
                decoded = urllib.parse.unquote(encoded_name, encoding=encoding, errors="replace")
            except LookupError:
                decoded = urllib.parse.unquote(encoded_name, encoding="utf-8", errors="replace")
            return sanitize_filename(decoded, default="resume.pdf")
        return sanitize_filename(raw_ext, default="resume.pdf")

    quoted_match = re.search(
        r'(?:^|[;\s])filename\s*=\s*"([^"]*)"',
        header_text,
        flags=re.IGNORECASE,
    )
    if quoted_match is not None:
        return sanitize_filename(quoted_match.group(1), default="resume.pdf")

    unquoted_match = re.search(
        r'(?:^|[;\s])filename\s*=\s*([^;\s"\r\n]+)',
        header_text,
        flags=re.IGNORECASE,
    )
    if unquoted_match is not None:
        return sanitize_filename(unquoted_match.group(1), default="resume.pdf")

    return None


def parse_multipart_upload(content_type: str, body: bytes) -> tuple[str, bytes]:
    """Parse a ``multipart/form-data`` payload purely in-memory without ``cgi``."""
    match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, flags=re.IGNORECASE)
    if not match:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "Missing multipart boundary.",
            code="INVALID_MULTIPART",
        )
    boundary_str = match.group(1) or match.group(2)
    delimiter = b"--" + boundary_str.encode("latin-1", errors="ignore")

    chunks = body.split(delimiter)
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        elif chunk.startswith(b"\n"):
            chunk = chunk[1:]

        sep = b"\r\n\r\n"
        sep_len = 4
        idx = chunk.find(sep)
        if idx == -1:
            sep = b"\n\n"
            sep_len = 2
            idx = chunk.find(sep)
        if idx == -1:
            continue

        header_bytes = chunk[:idx]
        part_data = chunk[idx + sep_len :]
        if part_data.endswith(b"\r\n"):
            part_data = part_data[:-2]
        elif part_data.endswith(b"\n"):
            part_data = part_data[:-1]

        header_text = header_bytes.decode("utf-8", errors="replace")
        filename = _extract_disposition_filename(header_text)
        if filename is not None:
            return filename, part_data

    raise StudioHTTPError(
        HTTPStatus.BAD_REQUEST,
        "No file part found in multipart upload.",
        code="INVALID_MULTIPART",
    )


def _redact_secrets(obj: Any) -> Any:
    """Recursively strip secret fields and sanitize non-finite floats for strict JSON."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in _SECRET_KEYS:
                continue
            cleaned[k] = _redact_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_redact_secrets(item) for item in obj]
    if isinstance(obj, tuple):
        return [_redact_secrets(item) for item in obj]
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    return obj


def _normalize_ratio(raw_ratio: Any) -> tuple[int, int, int]:
    """Normalize a 3-element ratio sequence, string, or mapping to integers summing to 100."""
    seq: list[Any] | None = None
    if isinstance(raw_ratio, (list, tuple)) and len(raw_ratio) == 3:
        seq = list(raw_ratio)
    elif isinstance(raw_ratio, str):
        parts = [p.strip() for p in re.split(r"[:/,;\s]+", raw_ratio.strip()) if p.strip()]
        if len(parts) == 3:
            seq = parts
    elif isinstance(raw_ratio, dict):
        keys_a = ("aesthetic_leisure", "aesthetic_leisure_target_pct")
        keys_b = ("cognitive_curiosity", "cognitive_curiosity_target_pct")
        keys_c = ("domain_priming", "domain_priming_target_pct")
        va = next((raw_ratio[k] for k in keys_a if k in raw_ratio), None)
        vb = next((raw_ratio[k] for k in keys_b if k in raw_ratio), None)
        vc = next((raw_ratio[k] for k in keys_c if k in raw_ratio), None)
        if va is not None and vb is not None and vc is not None:
            seq = [va, vb, vc]

    if seq is None:
        return (40, 35, 25)
    vals: list[float] = []
    for x in seq:
        if isinstance(x, bool):
            return (40, 35, 25)
        try:
            fx = float(x)
        except (TypeError, ValueError):
            return (40, 35, 25)
        if not math.isfinite(fx):
            return (40, 35, 25)
        vals.append(max(0.0, fx))
    total = sum(vals)
    if total <= 0:
        return (40, 35, 25)
    a = round(vals[0] * 100.0 / total)
    b = round(vals[1] * 100.0 / total)
    c = 100 - a - b
    if c < 0:
        b = max(0, b + c)
        c = 100 - a - b
    return (int(a), int(b), int(c))


def _validate_cdp_port(raw_port: Any, default: int = DEFAULT_CDP_PORT) -> int:
    """Validate an optional CDP port number in the non-privileged user range."""
    if raw_port is None or raw_port == "":
        return int(default)
    if isinstance(raw_port, bool):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "CDP port must be an integer between 1024 and 65535.",
            code="INVALID_CDP_PORT",
        )
    if isinstance(raw_port, float) and (not math.isfinite(raw_port) or not raw_port.is_integer()):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "CDP port must be an integer between 1024 and 65535.",
            code="INVALID_CDP_PORT",
        )
    try:
        port_val = int(raw_port)
    except (TypeError, ValueError) as exc:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "CDP port must be an integer between 1024 and 65535.",
            code="INVALID_CDP_PORT",
        ) from exc
    if not (1024 <= port_val <= 65535):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "CDP port must be between 1024 and 65535.",
            code="INVALID_CDP_PORT",
        )
    return port_val


def _parse_tier1_count(raw_val: Any, default: int = 18) -> int:
    """Validate optional tier1_count parameter (clamped to 3..30)."""
    if raw_val is None or raw_val == "":
        return int(default)
    if isinstance(raw_val, bool):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "tier1_count must be an integer between 3 and 30.",
            code="INVALID_PARAMETER",
            hint="Set tier1_count to a whole number between 3 and 30 (default: 18).",
        )
    if isinstance(raw_val, float) and (not math.isfinite(raw_val) or not raw_val.is_integer()):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "tier1_count must be an integer between 3 and 30.",
            code="INVALID_PARAMETER",
            hint="Set tier1_count to a whole number between 3 and 30 (default: 18).",
        )
    try:
        parsed = int(raw_val)
    except (TypeError, ValueError) as exc:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "tier1_count must be an integer between 3 and 30.",
            code="INVALID_PARAMETER",
            hint="Set tier1_count to a whole number between 3 and 30 (default: 18).",
        ) from exc
    return max(3, min(30, parsed))


def _parse_keep_list(raw_keep: Any) -> list[str]:
    """Normalize an optional keep allowlist from a list or comma-separated string."""
    if raw_keep is None:
        return []
    if isinstance(raw_keep, str):
        items = [part.strip() for part in raw_keep.split(",") if part.strip()]
    elif isinstance(raw_keep, list):
        items = []
        for entry in raw_keep:
            if not isinstance(entry, str):
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    "Every item in 'keep' must be a subreddit name string.",
                    code="INVALID_PARAMETER",
                    hint="Provide 'keep' as an array of subreddit names (e.g. [\"unixporn\", \"Fedora\"]).",
                )
            if entry.strip():
                items.append(entry.strip())
    else:
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "'keep' must be a list of subreddit names or a comma-separated string.",
            code="INVALID_PARAMETER",
            hint="Provide 'keep' as an array of subreddit names (e.g. [\"unixporn\", \"Fedora\"]).",
        )
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in items:
        sub = _strip_r_prefix(raw)
        if sub and sub.lower() not in seen:
            seen.add(sub.lower())
            cleaned.append(sub)
    return cleaned


def _is_reddit_url(url: str) -> bool:
    """Strictly verify a browser tab URL belongs to reddit.com."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname == "reddit.com" or hostname.endswith(".reddit.com")


def _is_loopback_ws_url(url: str) -> bool:
    """Strictly verify a CDP WebSocket URL points to a loopback address."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "ws":
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _extract_manifest(payload: dict[str, Any]) -> dict[str, Any]:
    if "manifest" in payload:
        candidate = payload.get("manifest")
        if isinstance(candidate, dict):
            return candidate
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "Field 'manifest' must be a JSON object.",
            code="INVALID_MANIFEST",
            hint=_MANIFEST_SCHEMA_HINT,
        )
    if any(
        k in payload
        for k in ("anchor_subreddits", "domain_priming_subreddits", "tier1_systems_subreddits", "custom_feeds")
    ):
        return payload
    raise StudioHTTPError(
        HTTPStatus.BAD_REQUEST,
        "Request must include a valid 'manifest' object.",
        code="INVALID_MANIFEST",
        hint=_MANIFEST_SCHEMA_HINT,
    )


def _validate_manifest_structure(manifest: dict[str, Any]) -> None:
    """Validate structural types on a user-supplied manifest before normalization."""
    if not isinstance(manifest, dict):
        raise StudioHTTPError(
            HTTPStatus.BAD_REQUEST,
            "Manifest must be a JSON object.",
            code="INVALID_MANIFEST",
            hint=_MANIFEST_SCHEMA_HINT,
        )

    for list_key in (
        "anchor_subreddits",
        "domain_priming_subreddits",
        "tier1_systems_subreddits",
        "custom_feeds",
    ):
        if list_key in manifest and manifest[list_key] is not None and not isinstance(manifest[list_key], list):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Manifest field '{list_key}' must be a JSON array.",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            )

    ratio = manifest.get("golden_ratio_distribution")
    if ratio is not None:
        if not isinstance(ratio, dict):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Manifest field 'golden_ratio_distribution' must be a JSON object.",
                code="INVALID_MANIFEST",
                hint="Use numeric percentages for aesthetic_leisure_target_pct, cognitive_curiosity_target_pct, and domain_priming_target_pct.",
            )
        for rk in (
            "aesthetic_leisure_target_pct",
            "cognitive_curiosity_target_pct",
            "domain_priming_target_pct",
        ):
            if rk in ratio and ratio[rk] is not None:
                val = ratio[rk]
                if isinstance(val, bool):
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        f"Manifest field 'golden_ratio_distribution.{rk}' must be a number.",
                        code="INVALID_MANIFEST",
                    )
                try:
                    fval = float(val)
                except (TypeError, ValueError) as exc:
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        f"Manifest field 'golden_ratio_distribution.{rk}' must be a number.",
                        code="INVALID_MANIFEST",
                    ) from exc
                if not math.isfinite(fval) or fval < 0:
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        f"Manifest field 'golden_ratio_distribution.{rk}' must be a non-negative finite number.",
                        code="INVALID_MANIFEST",
                    )


def _is_dir_writable(path: Path) -> bool:
    """Return True if ``path`` is an existing writable directory."""
    if not path.is_dir():
        return False
    if not os.access(path, os.W_OK | os.X_OK):
        return False
    try:
        st_vfs = os.statvfs(path)
        if st_vfs.f_flag & getattr(os, "ST_RDONLY", 1):
            return False
    except OSError:
        return False
    return True


def _resolve_default_snapshots_dir(project_root: Path) -> Path:
    """Resolve default snapshots directory, falling back to ~/.config when read-only."""
    default_dir = (project_root / ".curator_snapshots").resolve()
    if default_dir.exists():
        if _is_dir_writable(default_dir):
            return default_dir
    else:
        probe = default_dir.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if _is_dir_writable(probe):
            return default_dir
    return (Path.home() / ".config" / "reddit-curator" / "snapshots").resolve()


def _resolve_default_cache_dir(project_root: Path) -> Path:
    """Resolve writable cache directory for GitHub ETag caching."""
    default_dir = (project_root / ".curator_cache").resolve()
    if default_dir.exists():
        if _is_dir_writable(default_dir):
            return default_dir
    else:
        probe = default_dir.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if _is_dir_writable(probe):
            return default_dir
    return (Path.home() / ".config" / "reddit-curator" / "cache").resolve()


def _strip_r_prefix(raw: Any) -> str:
    """Strip leading ``r/`` or ``/r/`` and whitespace from a subreddit name."""
    text = str(raw or "").strip()
    if not text:
        return ""
    return re.sub(r"^/?r/", "", text, flags=re.IGNORECASE).strip("/ ")


def _clean_manifest_sub_list(raw_entries: Any) -> list[Any]:
    if not isinstance(raw_entries, list):
        return []
    cleaned: list[Any] = []
    for item in raw_entries:
        if isinstance(item, str):
            name = _strip_r_prefix(item)
            if name:
                cleaned.append(name)
        elif isinstance(item, dict):
            name = _strip_r_prefix(item.get("name"))
            if name:
                copy_item = dict(item)
                copy_item["name"] = name
                cleaned.append(copy_item)
    return cleaned


def _strip_r_prefixes_in_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow-copied manifest with ``r/`` and ``/r/`` prefixes stripped."""
    cleaned = dict(manifest)
    for key in ("anchor_subreddits", "domain_priming_subreddits", "tier1_systems_subreddits"):
        if key in manifest:
            cleaned[key] = _clean_manifest_sub_list(manifest.get(key))

    raw_feeds = manifest.get("custom_feeds")
    if isinstance(raw_feeds, list):
        cleaned_feeds: list[dict[str, Any]] = []
        for feed in raw_feeds:
            if not isinstance(feed, dict):
                continue
            feed_copy = dict(feed)
            raw_subs = feed.get("subreddits")
            if isinstance(raw_subs, list):
                cleaned_subs: list[Any] = []
                for sub in raw_subs:
                    if isinstance(sub, dict):
                        sname = _strip_r_prefix(sub.get("name"))
                        if sname:
                            sub_copy = dict(sub)
                            sub_copy["name"] = sname
                            cleaned_subs.append(sub_copy)
                    else:
                        sname = _strip_r_prefix(sub)
                        if sname:
                            cleaned_subs.append(sname)
                feed_copy["subreddits"] = cleaned_subs
            cleaned_feeds.append(feed_copy)
        cleaned["custom_feeds"] = cleaned_feeds

    return cleaned


def _collect_sync_failures(
    subs_result: dict[str, Any] | None,
    feeds_result: dict[str, Any] | None,
    following_result: dict[str, Any] | None,
) -> tuple[bool, list[str]]:
    """Inspect sync sub-results and produce ``(has_failures, warnings)``."""
    warnings: list[str] = []

    failed_subs = (subs_result or {}).get("failed") or []
    if isinstance(failed_subs, list) and failed_subs:
        names: list[str] = []
        for item in failed_subs:
            if isinstance(item, dict):
                names.append(str(item.get("name") or item.get("subreddit") or "unknown"))
            else:
                names.append(str(item))
        preview = ", ".join(names[:10])
        suffix = f" (+{len(names) - 10} more)" if len(names) > 10 else ""
        warnings.append(f"Failed to sync {len(names)} subscription(s): {preview}{suffix}.")

    if isinstance(feeds_result, dict):
        for feed_name, feed_info in feeds_result.items():
            if isinstance(feed_info, dict) and feed_info.get("status") == "failed":
                err = feed_info.get("error") or (
                    f"HTTP {feed_info['http_code']}" if feed_info.get("http_code") else "request failed"
                )
                warnings.append(f"Custom feed '{feed_name}' failed: {err}")

    if isinstance(following_result, dict) and following_result.get("success") is False:
        msg = following_result.get("message") or "Could not activate Following feed."
        warnings.append(f"Following feed activation failed: {msg}")

    return bool(warnings), warnings


_URLLIB3_NOISE_RE = re.compile(
    r"(?:HTTPConnectionPool|HTTPSConnectionPool|NewConnectionError|Max retries exceeded|"
    r"Failed to establish a new connection|<urllib3\.|\[Errno \d+\])",
    flags=re.IGNORECASE,
)


def _humanize_network_text(raw: str, *, fallback: str, cdp_port: int | None = None) -> str:
    """Replace raw urllib3/socket pool noise with a clean, user-friendly explanation."""
    text = _sanitize_error_message(raw, fallback)
    if not _URLLIB3_NOISE_RE.search(text):
        return text

    port_match = re.search(r"port=(\d+)", text)
    port_num = port_match.group(1) if port_match else (str(cdp_port) if cdp_port else None)
    lower = text.lower()
    if "127.0.0.1" in lower or "localhost" in lower or "::1" in lower or "cdp" in lower:
        port_part = f" on port {port_num}" if port_num else ""
        if "timed out" in lower or "timeout" in lower:
            return f"Timed out connecting to browser remote debugging port{port_part}."
        return f"Browser remote debugging port{port_part} is not reachable (connection refused)."
    if "timed out" in lower or "timeout" in lower:
        return "Network request timed out while contacting remote service."
    if "name or service not known" in lower or "nodename nor servname" in lower or "getaddrinfo" in lower:
        return "Could not resolve remote host (offline or DNS unavailable)."
    return fallback


def _sanitize_error_message(raw: str, fallback: str) -> str:
    """Normalize an exception message without ever leaking raw multi-line tracebacks."""
    text = (raw or "").strip()
    if not text:
        return fallback
    if "Traceback (most recent call last):" in text:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        text = lines[-1] if lines else fallback
    text = re.sub(r"\s+", " ", text).strip()
    return text or fallback


def _with_browser_guidance(base_msg: str) -> str:
    guidance = (
        "Launch a Chromium/Chrome/Brave browser with remote debugging enabled "
        "and ensure you are logged into https://www.reddit.com."
    )
    lower = base_msg.lower()
    if "logged into" not in lower and "launch" not in lower:
        return f"{base_msg} {guidance}"
    return base_msg


def _map_exception_to_envelope(exc: Exception) -> tuple[int, dict[str, Any]]:
    """Map backend/runtime exceptions to deterministic HTTP status + structured error envelope."""
    if isinstance(exc, StudioHTTPError):
        return int(exc.status), exc.to_payload()

    cdp_error_cls: type[BaseException] | None = None
    try:
        from rcurator.cdp_client import CDPError as _CDPError

        cdp_error_cls = _CDPError
    except ImportError:
        pass

    if cdp_error_cls is not None and isinstance(exc, cdp_error_cls):
        base_msg = _humanize_network_text(str(exc), fallback="Browser CDP connection unavailable.")
        cdp_hint = getattr(exc, "hint", None) or _BROWSER_RECOVERY_HINT
        return int(HTTPStatus.SERVICE_UNAVAILABLE), build_error_payload(
            HTTPStatus.SERVICE_UNAVAILABLE,
            _with_browser_guidance(base_msg),
            code="CDP_UNAVAILABLE",
            hint=str(cdp_hint),
        )

    reddit_api_error_cls: type[BaseException] | None = None
    try:
        from rcurator.reddit_api import RedditAPIError as _RedditAPIError

        reddit_api_error_cls = _RedditAPIError
    except ImportError:
        pass

    if reddit_api_error_cls is not None and isinstance(exc, reddit_api_error_cls):
        raw_status = getattr(exc, "status_code", None)
        if raw_status == 429:
            http_status = int(HTTPStatus.TOO_MANY_REQUESTS)
            default_code = "REDDIT_RATE_LIMITED"
        elif raw_status == 504:
            http_status = int(HTTPStatus.GATEWAY_TIMEOUT)
            default_code = "TIMEOUT"
        else:
            http_status = int(HTTPStatus.SERVICE_UNAVAILABLE)
            default_code = "REDDIT_API_ERROR"
        err_code = str(getattr(exc, "code", None) or default_code).upper()
        err_hint = getattr(exc, "hint", None) or _BROWSER_RECOVERY_HINT
        clean_msg = _humanize_network_text(str(exc), fallback="Reddit API request failed.")
        return http_status, build_error_payload(
            http_status,
            clean_msg,
            code=err_code,
            hint=str(err_hint),
        )

    req_timeout_cls: type[BaseException] | None = None
    req_conn_cls: type[BaseException] | None = None
    req_base_cls: type[BaseException] | None = None
    try:
        import requests

        req_timeout_cls = requests.exceptions.Timeout
        req_conn_cls = requests.exceptions.ConnectionError
        req_base_cls = requests.exceptions.RequestException
    except ImportError:
        pass

    if isinstance(exc, TimeoutError) or (req_timeout_cls is not None and isinstance(exc, req_timeout_cls)):
        clean = _humanize_network_text(str(exc), fallback="Operation timed out.")
        return int(HTTPStatus.GATEWAY_TIMEOUT), build_error_payload(
            HTTPStatus.GATEWAY_TIMEOUT,
            clean,
            code="TIMEOUT",
        )

    if isinstance(exc, ConnectionError) or (req_conn_cls is not None and isinstance(exc, req_conn_cls)):
        base_msg = _humanize_network_text(
            str(exc), fallback="Could not connect to browser CDP or Reddit service."
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), build_error_payload(
            HTTPStatus.SERVICE_UNAVAILABLE,
            _with_browser_guidance(base_msg),
            code="CDP_UNAVAILABLE",
            hint=_BROWSER_RECOVERY_HINT,
        )

    if req_base_cls is not None and isinstance(exc, req_base_cls):
        base_msg = _humanize_network_text(
            str(exc), fallback="Network request to browser CDP or Reddit failed."
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), build_error_payload(
            HTTPStatus.SERVICE_UNAVAILABLE,
            _with_browser_guidance(base_msg),
            code="NETWORK_UNAVAILABLE",
            hint=_BROWSER_RECOVERY_HINT,
        )

    if isinstance(exc, FileNotFoundError):
        return int(HTTPStatus.NOT_FOUND), build_error_payload(
            HTTPStatus.NOT_FOUND,
            _sanitize_error_message(str(exc), "Requested resource not found."),
            code="NOT_FOUND",
        )

    if isinstance(exc, PermissionError):
        return int(HTTPStatus.FORBIDDEN), build_error_payload(
            HTTPStatus.FORBIDDEN,
            _sanitize_error_message(str(exc), "Permission denied while accessing local resource."),
            code="FORBIDDEN_PATH",
        )

    if isinstance(exc, json.JSONDecodeError):
        return int(HTTPStatus.BAD_REQUEST), build_error_payload(
            HTTPStatus.BAD_REQUEST,
            _sanitize_error_message(str(exc), "Malformed JSON data."),
            code="INVALID_JSON",
        )

    if isinstance(exc, ValueError):
        return int(HTTPStatus.BAD_REQUEST), build_error_payload(
            HTTPStatus.BAD_REQUEST,
            _sanitize_error_message(str(exc), "Invalid request parameter."),
            code="INVALID_PARAMETER",
        )

    if isinstance(exc, RuntimeError):
        clean = _humanize_network_text(str(exc), fallback="Service temporarily unavailable.")
        return int(HTTPStatus.SERVICE_UNAVAILABLE), build_error_payload(
            HTTPStatus.SERVICE_UNAVAILABLE,
            clean,
            code="SERVICE_UNAVAILABLE",
        )

    return int(HTTPStatus.INTERNAL_SERVER_ERROR), build_error_payload(
        HTTPStatus.INTERNAL_SERVER_ERROR,
        f"Internal server error ({type(exc).__name__}).",
        code="INTERNAL_ERROR",
    )


def _map_exception_to_http(exc: Exception) -> tuple[int, str]:
    """Map backend/runtime exceptions to deterministic ``(status, message)`` without tracebacks."""
    status, payload = _map_exception_to_envelope(exc)
    return status, str(payload["error"])


class DefaultStudioBackend:
    """Default backend reading local presets/ontology and lazily importing rcurator modules."""

    def __init__(
        self,
        project_root: Path | None = None,
        ontology_path: Path | None = None,
        presets_dir: Path | None = None,
        snapshots_dir: Path | None = None,
        cdp_port: int = DEFAULT_CDP_PORT,
        philosophy_path: Path | None = None,
        custom_presets_dir: Path | None = None,
    ) -> None:
        self.project_root = (project_root or Path(__file__).resolve().parents[2]).resolve()
        self.ontology_path = (ontology_path or (self.project_root / "curator_data" / "subreddit_ontology.json")).resolve()
        self.presets_dir = (presets_dir or (self.project_root / "presets")).resolve()
        if custom_presets_dir is not None:
            self.custom_presets_dir = Path(custom_presets_dir).resolve()
        else:
            self.custom_presets_dir = (self.project_root / "custom_presets").resolve()
        if snapshots_dir is not None:
            self.snapshots_dir = Path(snapshots_dir).resolve()
        else:
            self.snapshots_dir = _resolve_default_snapshots_dir(self.project_root)
        self.philosophy_path = (philosophy_path or (self.project_root / "curator_data" / "philosophy.json")).resolve()
        self.cdp_port = int(cdp_port)
        self._ontology_cache: dict[str, Any] | None = None
        self._cache_lock = threading.RLock()
        self._mutation_lock = threading.Lock()
        self._preset_save_lock = threading.Lock()

    def _load_ontology_raw(self) -> dict[str, Any]:
        with self._cache_lock:
            if self._ontology_cache is not None:
                return self._ontology_cache
            if not self.ontology_path.is_file():
                return {"subreddits": {}, "domains": []}
            try:
                with self.ontology_path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                return {"subreddits": {}, "domains": []}
            if not isinstance(data, dict):
                return {"subreddits": {}, "domains": []}
            self._ontology_cache = data
            return data

    def _load_ontology_repo(self) -> Any:
        try:
            from rcurator.engine.ontology import OntologyRepository
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Curation ontology module unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc
        try:
            return OntologyRepository.load(self.ontology_path)
        except (FileNotFoundError, OSError, json.JSONDecodeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Could not load subreddit ontology: {_sanitize_error_message(str(exc), 'ontology file invalid')}",
                code="ONTOLOGY_UNAVAILABLE",
            ) from exc

    def _probe_cdp_passive(self, target_port: int) -> tuple[bool, bool, str | None]:
        """Passively probe CDP /json/list and existing Reddit tabs without mutating browser state."""
        cdp_connected = False
        authenticated = False
        username: str | None = None

        targets: list[dict[str, Any]] = []
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{target_port}/json/list")
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if isinstance(parsed, list):
                        cdp_connected = True
                        targets = [t for t in parsed if isinstance(t, dict)]
        except Exception as exc:
            if hasattr(exc, "close"):
                try:
                    exc.close()
                except Exception:
                    pass
            return False, False, None

        reddit_ws_url: str | None = None
        for tab in targets:
            if tab.get("type") == "page" and _is_reddit_url(str(tab.get("url") or "")):
                ws_url = tab.get("webSocketDebuggerUrl")
                if isinstance(ws_url, str) and _is_loopback_ws_url(ws_url):
                    reddit_ws_url = ws_url
                    break

        if not reddit_ws_url:
            return cdp_connected, False, None

        candidate_tokens: list[str] = []
        try:
            from rcurator.cdp_client import CDPClient

            async def _read_tokens() -> list[str]:
                tokens: list[str] = []
                async with CDPClient(reddit_ws_url) as client:
                    res = await client.send(
                        "Runtime.evaluate",
                        {
                            "expression": "(() => { try { return localStorage.getItem('chat:access-token'); } catch (e) { return null; } })()",
                            "returnByValue": True,
                        },
                        timeout=1.5,
                    )
                    raw_val = ((res.get("result") or {}).get("value")) if isinstance(res, dict) else None
                    if isinstance(raw_val, str) and raw_val:
                        try:
                            tok_obj = json.loads(raw_val)
                            if isinstance(tok_obj, dict) and tok_obj.get("token"):
                                ls_tok = str(tok_obj["token"]).strip()
                                if ls_tok:
                                    tokens.append(ls_tok)
                        except json.JSONDecodeError:
                            pass
                    try:
                        cookies_res = await client.send(
                            "Network.getCookies",
                            {"urls": ["https://www.reddit.com", "https://oauth.reddit.com"]},
                            timeout=1.5,
                        )
                    except Exception:
                        cookies_res = {}
                    for cookie in (cookies_res.get("cookies") or []):
                        if not isinstance(cookie, dict):
                            continue
                        if cookie.get("name") == "token_v2" and cookie.get("value"):
                            domain = str(cookie.get("domain") or "").strip().lower().lstrip(".")
                            if domain and domain != "reddit.com" and not domain.endswith(".reddit.com"):
                                continue
                            cookie_tok = str(cookie["value"]).strip()
                            if cookie_tok and cookie_tok not in tokens:
                                tokens.append(cookie_tok)
                    return tokens

            candidate_tokens = asyncio.run(asyncio.wait_for(_read_tokens(), timeout=2.0))
        except Exception:
            candidate_tokens = []

        for token in candidate_tokens:
            try:
                me_req = urllib.request.Request(
                    "https://oauth.reddit.com/api/v1/me?raw_json=1",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "User-Agent": "reddit-curator/2.0 (local studio passive probe)",
                    },
                )
                with urllib.request.urlopen(me_req, timeout=2.0) as me_resp:
                    if me_resp.status == 200:
                        me_data = json.loads(me_resp.read().decode("utf-8", errors="replace"))
                        if isinstance(me_data, dict) and me_data.get("name"):
                            authenticated = True
                            username = str(me_data["name"])
                            break
            except Exception as exc:
                if hasattr(exc, "close"):
                    try:
                        exc.close()
                    except Exception:
                        pass
                authenticated = False
                username = None

        return cdp_connected, authenticated, username

    def _count_presets_by_source(self) -> tuple[int, int]:
        builtin_stems = (
            {p.stem for p in self.presets_dir.glob("*.json") if p.is_file()}
            if self.presets_dir.is_dir()
            else set()
        )
        custom_stems = (
            {p.stem for p in self.custom_presets_dir.glob("*.json") if p.is_file() and p.stem not in builtin_stems}
            if self.custom_presets_dir.is_dir()
            else set()
        )
        return len(builtin_stems), len(custom_stems)

    def get_status(self, cdp_port: int | None = None) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        ontology = self._load_ontology_raw()
        subs = ontology.get("subreddits", {})
        ontology_count = len(subs) if isinstance(subs, (dict, list)) else 0
        presets_count, custom_presets_count = self._count_presets_by_source()

        browsers: list[dict[str, Any]] = []
        try:
            from rcurator.browser import BrowserLauncher

            browsers = BrowserLauncher.detect_browsers()
        except Exception:
            browsers = []

        cdp_connected, authenticated, username = self._probe_cdp_passive(target_port)
        if cdp_connected and authenticated and username:
            mode = "connected"
            status_hint = f"Connected to browser CDP on port {target_port} as u/{username}."
        elif cdp_connected:
            mode = "cdp_unauthenticated"
            status_hint = (
                f"Browser CDP is reachable on port {target_port}, but no signed-in Reddit tab was detected. "
                "Open https://www.reddit.com in that browser window and sign in."
            )
        else:
            mode = "offline"
            status_hint = (
                f"Browser CDP is offline on port {target_port}. You can browse presets, auto-curate, mix, "
                "audit manifests, and run offline dry-runs, or click 'Open Reddit Browser' for live sync."
            )

        return {
            "ok": True,
            "version": "2.0.0",
            "mode": mode,
            "status_hint": status_hint,
            "cdp_port": target_port,
            "cdp_connected": cdp_connected,
            "authenticated": authenticated,
            "username": username,
            "ontology_subreddit_count": ontology_count,
            "presets_count": presets_count,
            "custom_presets_count": custom_presets_count,
            "total_presets_count": presets_count + custom_presets_count,
            "browsers": browsers,
        }

    def get_doctor(self, cdp_port: int | None = None) -> dict[str, Any]:
        """Run read-only environment and connectivity diagnostics for Web Studio."""
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        checks: list[dict[str, str]] = []

        # 1. Python runtime
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        py_ok = sys.version_info >= (3, 10)
        checks.append(
            {
                "id": "python",
                "label": "Python Runtime",
                "status": "ok" if py_ok else "error",
                "detail": f"Python {py_ver}",
                "hint": "" if py_ok else "Upgrade to Python 3.10 or newer.",
            }
        )

        # 2. Core Python dependencies
        missing_deps = [mod for mod in ("requests", "websockets") if importlib.util.find_spec(mod) is None]
        checks.append(
            {
                "id": "dependencies",
                "label": "Runtime Dependencies",
                "status": "ok" if not missing_deps else "error",
                "detail": (
                    "requests, websockets installed"
                    if not missing_deps
                    else f"Missing: {', '.join(missing_deps)}"
                ),
                "hint": (
                    ""
                    if not missing_deps
                    else f"Install missing packages: pip install {' '.join(missing_deps)}"
                ),
            }
        )

        # 3. Subreddit ontology health
        ontology_ok = False
        ontology_detail = f"Missing or unreadable: {self.ontology_path.name}"
        if self.ontology_path.is_file():
            try:
                raw_ont = json.loads(self.ontology_path.read_text(encoding="utf-8"))
                subs = raw_ont.get("subreddits") if isinstance(raw_ont, dict) else None
                ont_count = len(subs) if isinstance(subs, (dict, list)) else 0
                if ont_count > 0:
                    ontology_ok = True
                    ontology_detail = f"{ont_count} subreddits loaded from {self.ontology_path.name}"
                else:
                    ontology_detail = f"{self.ontology_path.name} contains 0 subreddits"
            except (OSError, json.JSONDecodeError) as exc:
                ontology_detail = f"Invalid ontology JSON: {_sanitize_error_message(str(exc), 'parse error')}"
        checks.append(
            {
                "id": "ontology",
                "label": "Subreddit Ontology",
                "status": "ok" if ontology_ok else "error",
                "detail": ontology_detail,
                "hint": "" if ontology_ok else "Verify curator_data/subreddit_ontology.json exists and is valid JSON.",
            }
        )

        # 4. Built-in & Custom Presets
        builtin_count, custom_count = self._count_presets_by_source()
        presets_ok = builtin_count > 0
        checks.append(
            {
                "id": "presets",
                "label": "Curated Presets",
                "status": "ok" if presets_ok else "warn",
                "detail": f"{builtin_count} built-in, {custom_count} custom",
                "hint": "" if presets_ok else "Verify the presets/ directory contains valid JSON manifests.",
            }
        )

        # 5. Detected Chromium/Chrome/Brave Browsers
        browsers: list[dict[str, Any]] = []
        try:
            from rcurator.browser import BrowserLauncher

            browsers = BrowserLauncher.detect_browsers()
        except Exception:
            browsers = []
        if browsers:
            names = ", ".join(str(b.get("name") or b.get("browser_id") or "") for b in browsers[:3])
            suffix = f" (+{len(browsers) - 3} more)" if len(browsers) > 3 else ""
            checks.append(
                {
                    "id": "browsers",
                    "label": "Supported Browsers",
                    "status": "ok",
                    "detail": f"{len(browsers)} detected: {names}{suffix}",
                    "hint": "",
                }
            )
        else:
            checks.append(
                {
                    "id": "browsers",
                    "label": "Supported Browsers",
                    "status": "warn",
                    "detail": "No Chromium, Chrome, or Brave browser detected",
                    "hint": "Install Chromium, Google Chrome, or Brave (RPM or Flatpak) for live Reddit sync.",
                }
            )

        # 6 & 7. Passive CDP reachability + Reddit authentication
        cdp_connected, authenticated, username = self._probe_cdp_passive(target_port)
        checks.append(
            {
                "id": "cdp",
                "label": f"Browser Debug Port ({target_port})",
                "status": "ok" if cdp_connected else "warn",
                "detail": f"CDP reachable on 127.0.0.1:{target_port}" if cdp_connected else f"No browser listening on port {target_port}",
                "hint": "" if cdp_connected else "Click 'Launch Browser' (or run with --remote-debugging-port) to enable live sync.",
            }
        )
        checks.append(
            {
                "id": "reddit_auth",
                "label": "Reddit Session",
                "status": "ok" if (authenticated and username) else "warn",
                "detail": (
                    f"Signed in as u/{username}"
                    if (authenticated and username)
                    else ("Browser open, but not signed in to reddit.com" if cdp_connected else "Offline (requires open CDP browser)")
                ),
                "hint": (
                    ""
                    if (authenticated and username)
                    else "Sign in to https://www.reddit.com inside the debug browser window, then re-run diagnostics."
                ),
            }
        )

        # 8. PDF Resume Extractors
        has_pypdf = importlib.util.find_spec("pypdf") is not None
        has_pdftotext = shutil.which("pdftotext") is not None
        pdf_tools = [name for name, avail in (("pypdf", has_pypdf), ("pdftotext", has_pdftotext)) if avail]
        pdf_tools.append("pure-python")
        checks.append(
            {
                "id": "pdf_extractors",
                "label": "Resume PDF Extractors",
                "status": "ok" if (has_pypdf or has_pdftotext) else "warn",
                "detail": f"Available: {', '.join(pdf_tools)}",
                "hint": (
                    ""
                    if (has_pypdf or has_pdftotext)
                    else "Install pypdf (pip install pypdf) or poppler-utils (pdftotext) for richer PDF resume extraction."
                ),
            }
        )

        # 9. Snapshots directory writability
        snap_writable = False
        if self.snapshots_dir.exists():
            snap_writable = _is_dir_writable(self.snapshots_dir)
        else:
            probe = self.snapshots_dir.parent
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            snap_writable = _is_dir_writable(probe)
        checks.append(
            {
                "id": "snapshots_dir",
                "label": "Snapshots Directory",
                "status": "ok" if snap_writable else "warn",
                "detail": f"{self.snapshots_dir} ({'writable' if snap_writable else 'read-only'})",
                "hint": (
                    ""
                    if snap_writable
                    else "Ensure the snapshots directory (or ~/.config/reddit-curator/snapshots) is writable for pre-sync backups."
                ),
            }
        )

        core_ids = {"python", "dependencies", "ontology"}
        core_ok = all(c["status"] != "error" for c in checks if c["id"] in core_ids)
        live_sync_ready = core_ok and cdp_connected and bool(authenticated and username)
        if not core_ok:
            overall_status = "error"
        elif live_sync_ready:
            overall_status = "ready"
        else:
            overall_status = "offline_ready"

        hints: list[str] = []
        for chk in checks:
            if chk["status"] != "ok" and chk["hint"] and chk["hint"] not in hints:
                hints.append(chk["hint"])

        return {
            "ok": True,
            "status": overall_status,
            "core_ok": core_ok,
            "live_sync_ready": live_sync_ready,
            "cdp_port": target_port,
            "checks": checks,
            "hints": hints,
        }

    def get_about(self) -> dict[str, Any]:
        """Return project philosophy, verified statistics, and peer-reviewed bibliography."""
        ontology = self._load_ontology_raw()
        subs = ontology.get("subreddits", {})
        ontology_count = len(subs) if isinstance(subs, (dict, list)) else 0
        presets_count = len(list(self.presets_dir.glob("*.json"))) if self.presets_dir.is_dir() else 0

        fallback_data: dict[str, Any] = {
            "version": "2.0.0",
            "title": "Reverse Passive Marketing & Controlled Engagement",
            "motto": (
                "You do not need to quit the scroll to reclaim your mind — "
                "flip passive ambient marketing into deliberate cognitive priming."
            ),
            "original_spark": {
                "heading": "The Spark: BTL Conditioning in Reverse",
                "summary": (
                    "Ambient feed repetition shapes mental availability without explicit persuasion. "
                    "reddit-curator inverts that loop into a transparent 40/35/25 user-controlled diet."
                ),
            },
            "core_inversion": {
                "heading": "Core Thesis: Reverse Passive Marketing",
                "summary": "Balance Aesthetic Leisure (40%), Cognitive Curiosity (35%), and Domain Priming (25%).",
                "mechanisms": [],
            },
            "harm_reduction_thesis": {
                "heading": "Controlled Engagement Over Prohibition",
                "summary": "Structured feed architecture avoids psychological reactance and ironic rebound.",
                "why_bans_backfire": [],
                "controls": [],
            },
            "global_statistics": [],
            "pillars": [],
            "themes": [{"id": "all", "label": "All Sources"}],
            "references": [],
        }

        data: dict[str, Any] = {}
        if self.philosophy_path.is_file():
            try:
                with self.philosophy_path.open("r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = dict(loaded)
            except (OSError, json.JSONDecodeError):
                data = {}

        for key, default_val in fallback_data.items():
            if key not in data or data[key] is None:
                data[key] = default_val

        data["ontology_subreddit_count"] = ontology_count
        data["presets_count"] = presets_count
        return data

    def _scan_presets_dir(
        self,
        directory: Path,
        source_label: str,
        seen_ids: set[str],
    ) -> list[dict[str, Any]]:
        if not directory.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for path in sorted(directory.glob("*.json")):
            if not path.is_file() or path.stem in seen_ids:
                continue
            try:
                with path.open("r", encoding="utf-8") as fh:
                    data = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict):
                continue
            seen_ids.add(path.stem)
            raw_anchors = data.get("anchor_subreddits")
            raw_priming = data.get("domain_priming_subreddits")
            raw_feeds = data.get("custom_feeds")
            anchors = raw_anchors if isinstance(raw_anchors, list) else []
            priming = raw_priming if isinstance(raw_priming, list) else []
            feeds = raw_feeds if isinstance(raw_feeds, list) else []
            preview: list[str] = []
            for entry in anchors[:3] + priming[:4]:
                if isinstance(entry, dict) and entry.get("name"):
                    preview.append(str(entry["name"]))
                elif isinstance(entry, str) and entry.strip():
                    preview.append(_strip_r_prefix(entry))
            ratio_dist = data.get("golden_ratio_distribution")
            items.append(
                {
                    "id": path.stem,
                    "name": str(data.get("name") or path.stem),
                    "description": str(data.get("description") or ""),
                    "source": source_label,
                    "anchor_count": len(anchors),
                    "domain_priming_count": len(priming),
                    "custom_feeds_count": len(feeds),
                    "golden_ratio_distribution": ratio_dist if isinstance(ratio_dist, dict) else {},
                    "preview_subreddits": preview,
                }
            )
        return items

    def list_presets(self, source: str = "all") -> list[dict[str, Any]]:
        source_norm = str(source or "all").strip().lower()
        if source_norm not in ("all", "builtin", "custom"):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid preset source filter: {source!r}. Expected 'all', 'builtin', or 'custom'.",
                code="INVALID_PARAMETER",
                hint="Use ?source=all, ?source=builtin, or ?source=custom.",
            )
        seen_ids: set[str] = set()
        builtin_items = self._scan_presets_dir(self.presets_dir, "builtin", seen_ids)
        if source_norm == "builtin":
            return builtin_items
        custom_items = self._scan_presets_dir(self.custom_presets_dir, "custom", seen_ids)
        if source_norm == "custom":
            return custom_items
        return builtin_items + custom_items

    def get_preset(self, name: str) -> dict[str, Any]:
        safe_name = validate_safe_identifier(name, label="preset name")
        if safe_name.endswith(".json"):
            safe_name = safe_name[:-5]
        source_label = "builtin"
        target = resolve_safe_child(self.presets_dir, f"{safe_name}.json", must_exist=False)
        if not target.is_file():
            custom_target = resolve_safe_child(self.custom_presets_dir, f"{safe_name}.json", must_exist=False)
            if custom_target.is_file():
                target = custom_target
                source_label = "custom"
            else:
                raise StudioHTTPError(
                    HTTPStatus.NOT_FOUND,
                    f"Preset not found: {safe_name}",
                    code="PRESET_NOT_FOUND",
                    hint="Fetch GET /api/presets to view available built-in and custom preset IDs.",
                )
        try:
            with target.open("r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            raise StudioHTTPError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f"Preset {safe_name!r} could not be parsed as valid JSON.",
                code="CORRUPT_PRESET",
            ) from exc
        if not isinstance(data, dict):
            raise StudioHTTPError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f"Preset {safe_name!r} must be a JSON object.",
                code="CORRUPT_PRESET",
            )
        data.setdefault("preset_id", safe_name)
        data["source"] = source_label
        return data

    def save_custom_preset(
        self,
        key: str,
        manifest: dict[str, Any],
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Validate and atomically persist a custom preset manifest under ``custom_presets/``."""
        if not isinstance(key, str):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Preset key must be a lowercase slug string.",
                code="INVALID_PRESET_KEY",
            )
        clean_key = key.strip()
        if not _CUSTOM_PRESET_KEY_RE.fullmatch(clean_key) or clean_key in _RESERVED_PRESET_KEYS:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid custom preset key {key!r}: must match ^[a-z0-9][a-z0-9_-]{{1,48}}$ and not be reserved.",
                code="INVALID_PRESET_KEY",
            )

        _validate_manifest_structure(manifest)
        has_entries = any(
            isinstance(manifest.get(k), list) and len(manifest.get(k) or []) > 0
            for k in (
                "anchor_subreddits",
                "domain_priming_subreddits",
                "tier1_systems_subreddits",
                "custom_feeds",
            )
        )
        if not has_entries:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Manifest JSON must contain at least one subreddit or custom feed entry.",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            )

        normalized = self._normalize_manifest_payload(manifest)
        has_valid_entries = bool(
            (normalized.get("anchor_subreddits") or [])
            or (normalized.get("domain_priming_subreddits") or [])
            or any(
                isinstance(f, dict) and bool(f.get("subreddits"))
                for f in (normalized.get("custom_feeds") or [])
            )
        )
        if not has_valid_entries:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Manifest JSON contained no valid subreddit names after normalization.",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            )

        to_store = dict(normalized)
        to_store.pop("source", None)
        if not str(to_store.get("name") or "").strip():
            to_store["name"] = clean_key.replace("_", " ").replace("-", " ").title()

        serialized = json.dumps(_redact_secrets(to_store), indent=2, ensure_ascii=False, allow_nan=False) + "\n"

        with self._preset_save_lock:
            builtin_path = resolve_safe_child(self.presets_dir, f"{clean_key}.json", must_exist=False)
            if builtin_path.exists():
                raise StudioHTTPError(
                    HTTPStatus.CONFLICT,
                    f"Cannot overwrite built-in preset {clean_key!r}.",
                    code="BUILTIN_PRESET_IMMUTABLE",
                )

            target_path = resolve_safe_child(self.custom_presets_dir, f"{clean_key}.json", must_exist=False)
            existed = target_path.exists()
            if existed and not overwrite:
                raise StudioHTTPError(
                    HTTPStatus.CONFLICT,
                    f"Custom preset {clean_key!r} already exists.",
                    code="PRESET_EXISTS",
                )

            try:
                self.custom_presets_dir.mkdir(parents=True, exist_ok=True)
                tmp_path = target_path.with_name(
                    f".{clean_key}.json.tmp.{os.getpid()}.{threading.get_ident()}"
                )
                try:
                    with tmp_path.open("w", encoding="utf-8") as fh:
                        fh.write(serialized)
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_path, target_path)
                except Exception:
                    if tmp_path.exists():
                        tmp_path.unlink(missing_ok=True)
                    raise
            except OSError as exc:
                raise StudioHTTPError(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    f"Could not save custom preset {clean_key!r}: {_sanitize_error_message(str(exc), 'disk error')}",
                    code="SERVICE_UNAVAILABLE",
                    hint="Verify the custom_presets/ directory is writable and has available disk space.",
                ) from exc

        returned_manifest = dict(to_store)
        returned_manifest["preset_id"] = clean_key
        returned_manifest["source"] = "custom"
        return {
            "ok": True,
            "key": clean_key,
            "source": "custom",
            "overwritten": existed,
            "path": f"custom_presets/{clean_key}.json",
            "manifest": returned_manifest,
        }

    def rebalance_manifest(
        self,
        manifest: dict[str, Any],
        target_ratio: Any = None,
        max_swaps: int = 4,
    ) -> dict[str, Any]:
        """Deterministically rebalance a manifest using ``rcurator.analytics.rebalance_manifest``."""
        _validate_manifest_structure(manifest)
        if isinstance(max_swaps, bool) or (
            isinstance(max_swaps, float) and (not math.isfinite(max_swaps) or not max_swaps.is_integer())
        ):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "max_swaps must be an integer between 0 and 20.",
                code="INVALID_PARAMETER",
                hint="Pass max_swaps as an integer between 0 and 20 (default: 4).",
            )
        try:
            swaps_val = int(max_swaps)
        except (TypeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "max_swaps must be an integer between 0 and 20.",
                code="INVALID_PARAMETER",
                hint="Pass max_swaps as an integer between 0 and 20 (default: 4).",
            ) from exc
        if not (0 <= swaps_val <= 20):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "max_swaps must be between 0 and 20.",
                code="INVALID_PARAMETER",
                hint="Pass max_swaps as an integer between 0 and 20 (default: 4).",
            )

        resolved_ratio: tuple[int, int, int] | None = None
        if target_ratio is not None:
            if isinstance(target_ratio, bool):
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    "target_ratio must be a 3-element numeric list or 'A:C:D' string.",
                    code="INVALID_PARAMETER",
                )
            resolved_ratio = _normalize_ratio(target_ratio)

        try:
            from rcurator.analytics import rebalance_manifest as _rebalance_manifest
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Auto-rebalance engine unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        ontology = self._load_ontology_repo()
        cleaned = _strip_r_prefixes_in_manifest(manifest)
        try:
            res = _rebalance_manifest(
                cleaned,
                ontology_records=ontology,
                target_ratio=resolved_ratio,
                max_swaps=swaps_val,
            )
        except ValueError as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Could not rebalance manifest: {_sanitize_error_message(str(exc), 'invalid manifest or parameters')}",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            ) from exc

        return {
            "ok": True,
            "manifest": res["manifest"],
            "before": res["before"],
            "after": res["after"],
            "changes": list(res.get("changes") or []),
            "improved": bool(res.get("improved", False)),
            "score_delta": float(res.get("score_delta", 0.0)),
            "drift_delta": float(res.get("drift_delta", 0.0)),
            "warnings": list(res.get("warnings") or []),
        }

    def parse_resume_bytes(self, data: bytes, filename: str = "resume.pdf") -> dict[str, Any]:
        try:
            from rcurator.sources.resume import ResumeParser
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Resume parser module unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        parser = ResumeParser()
        try:
            evidences = parser.parse_bytes(data, filename=filename)
        except ValueError as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                code="RESUME_PARSE_ERROR",
            ) from exc
        except Exception as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Failed to parse resume: {_sanitize_error_message(str(exc), 'unsupported or corrupted file')}",
                code="RESUME_PARSE_ERROR",
            ) from exc

        serialized = [
            ev.to_dict() if hasattr(ev, "to_dict") else dict(ev) for ev in evidences
        ]
        term_totals: dict[str, float] = {}
        for item in serialized:
            term = str(item.get("term", ""))
            try:
                weight = float(item.get("weight", 0.0) or 0.0)
            except (TypeError, ValueError):
                weight = 0.0
            if not math.isfinite(weight):
                weight = 0.0
            if term:
                term_totals[term] = term_totals.get(term, 0.0) + weight
        top_terms = [
            {"term": k, "weight": round(v, 4)}
            for k, v in sorted(term_totals.items(), key=lambda kv: (-kv[1], kv[0]))[:25]
        ]
        raw_warnings = getattr(parser, "last_warnings", None)
        parse_warnings = (
            [str(w).strip() for w in raw_warnings if str(w).strip()]
            if isinstance(raw_warnings, list)
            else []
        )
        return {
            "filename": filename,
            "size_bytes": len(data),
            "evidences_count": len(serialized),
            "evidences": serialized,
            "top_terms": top_terms,
            "warnings": parse_warnings,
        }

    def generate(self, payload: dict[str, Any]) -> dict[str, Any]:
        try:
            from rcurator.engine.pipeline import AutoPresetGenerator
            from rcurator.nlp.tokenizer import TechnicalTokenizer
            from rcurator.sources.types import SignalEvidence
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Curation engine or NLP modules unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        for str_field in ("workspace_path", "github_username", "github_token", "query", "name"):
            raw_val = payload.get(str_field)
            if raw_val is not None and not isinstance(raw_val, str):
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    f"Field '{str_field}' must be a string.",
                    code="INVALID_PARAMETER",
                )

        raw_resume_items = payload.get("resume_evidences")
        if raw_resume_items is not None and not isinstance(raw_resume_items, list):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Field 'resume_evidences' must be a JSON array.",
                code="INVALID_PARAMETER",
            )

        evidences: list[Any] = []
        sources_used: list[str] = []
        warnings: list[str] = []

        workspace_raw = str(payload.get("workspace_path") or "").strip()
        github_user = str(payload.get("github_username") or "").strip()
        resume_items = raw_resume_items or []
        query_text = str(payload.get("query") or "").strip()
        has_other_sources_besides_github = bool(workspace_raw or resume_items or query_text)

        if workspace_raw:
            validated_ws = validate_workspace_path(workspace_raw)
            from rcurator.sources.workspace import WorkspaceScanner

            ws_scanner = WorkspaceScanner()
            try:
                ws_evidences = ws_scanner.scan(validated_ws)
            except PermissionError as exc:
                raise StudioHTTPError(
                    HTTPStatus.FORBIDDEN,
                    f"Cannot read workspace directory {workspace_raw!r}: permission denied.",
                    code="FORBIDDEN_PATH",
                ) from exc
            except OSError as exc:
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    f"Failed to scan workspace {workspace_raw!r}: {_sanitize_error_message(str(exc), 'I/O error')}",
                    code="WORKSPACE_NOT_FOUND",
                ) from exc
            evidences.extend(ws_evidences)
            sources_used.append("workspace")
            ws_warnings = getattr(ws_scanner, "last_warnings", None)
            if isinstance(ws_warnings, list):
                for item in ws_warnings:
                    msg = str(item).strip()
                    if msg and msg not in warnings:
                        warnings.append(msg)

        if github_user:
            from rcurator.sources.github import GitHubMiner

            gh_token = str(payload.get("github_token") or "").strip() or None
            gh_cache_dir = _resolve_default_cache_dir(self.project_root)
            gh_miner = GitHubMiner(token=gh_token, cache_dir=gh_cache_dir)
            try:
                gh_evidences = gh_miner.mine(github_user)
            except ValueError as exc:
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    str(exc),
                    code="INVALID_PARAMETER",
                    hint="Use a valid GitHub username (alphanumeric and hyphens, max 39 characters).",
                ) from exc
            except RuntimeError as exc:
                clean_gh_msg = _humanize_network_text(
                    str(exc), fallback=f"GitHub mining failed for '{github_user}'."
                )
                lower_gh = clean_gh_msg.lower()
                is_rate_limit = "rate limit" in lower_gh or "429" in lower_gh or "403" in lower_gh
                is_not_found = "404" in lower_gh or "not found" in lower_gh
                if has_other_sources_besides_github:
                    if is_rate_limit:
                        warnings.append(
                            f"GitHub API rate limit reached for '{github_user}'; generated using remaining sources. "
                            "Tip: add an optional GitHub token to raise the limit to 5,000 req/hr."
                        )
                    elif is_not_found:
                        warnings.append(
                            f"GitHub user '{github_user}' was not found (404); generated using remaining sources."
                        )
                    else:
                        warnings.append(
                            f"GitHub mining skipped ({clean_gh_msg}); generated using remaining sources."
                        )
                else:
                    if is_rate_limit:
                        raise StudioHTTPError(
                            HTTPStatus.TOO_MANY_REQUESTS,
                            f"GitHub API rate limit reached while mining '{github_user}'.",
                            code="GITHUB_RATE_LIMITED",
                        ) from exc
                    if is_not_found:
                        raise StudioHTTPError(
                            HTTPStatus.NOT_FOUND,
                            f"GitHub user '{github_user}' was not found.",
                            code="GITHUB_USER_NOT_FOUND",
                        ) from exc
                    raise StudioHTTPError(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        clean_gh_msg,
                        code="GITHUB_UNAVAILABLE",
                    ) from exc
            else:
                evidences.extend(gh_evidences)
                sources_used.append("github")
                miner_warnings = getattr(gh_miner, "last_warnings", None)
                if isinstance(miner_warnings, list):
                    for item in miner_warnings:
                        msg = _humanize_network_text(str(item), fallback=str(item)).strip()
                        if msg and msg not in warnings:
                            warnings.append(msg)
                if not gh_evidences and not warnings:
                    warnings.append(
                        f"GitHub mining for '{github_user}' yielded 0 signals "
                        "(account may not exist, have no public repositories, or hit API rate limits)."
                    )

        if resume_items:
            added_resume = 0
            for item in resume_items:
                if isinstance(item, dict) and item.get("term"):
                    raw_weight = item.get("weight", 1.0)
                    if isinstance(raw_weight, bool):
                        weight_val = 1.0
                    else:
                        try:
                            weight_val = float(raw_weight)
                        except (TypeError, ValueError):
                            weight_val = 1.0
                        if not math.isfinite(weight_val) or weight_val <= 0:
                            weight_val = 1.0
                    evidences.append(
                        SignalEvidence(
                            term=str(item["term"]),
                            raw_term=str(item.get("raw_term", item["term"])),
                            weight=weight_val,
                            source_type="resume",
                            source_detail=str(item.get("source_detail", "uploaded_resume")),
                            signal_kind=str(item.get("signal_kind", "keyword")),
                        )
                    )
                    added_resume += 1
            if added_resume > 0:
                sources_used.append("resume")

        ontology = self._load_ontology_repo()
        if query_text:
            known_phrases = getattr(ontology, "known_phrases", ()) or ()
            if not known_phrases:
                try:
                    from rcurator.nlp.tokenizer import load_ontology_phrases

                    known_phrases = load_ontology_phrases(self.ontology_path)
                except Exception:
                    known_phrases = ()
            tokenizer = TechnicalTokenizer(known_phrases=known_phrases)
            for tok, w in tokenizer.tokenize(query_text):
                evidences.append(
                    SignalEvidence(
                        term=tok,
                        raw_term=tok,
                        weight=float(w) * 2.2,
                        source_type="query",
                        source_detail="studio_query",
                        signal_kind="keyword",
                    )
                )
            sources_used.append("query")

        target_cdp_port = _validate_cdp_port(payload.get("cdp_port"), self.cdp_port)
        online_candidates: list[dict[str, Any]] | None = None
        if payload.get("discover_online") and query_text:
            try:
                from rcurator.cdp_client import acquire_reddit_session
                from rcurator.reddit_api import RedditAPIClient

                session = acquire_reddit_session(target_cdp_port)
                if session is not None:
                    api = RedditAPIClient(session.access_token, session.username)
                    online_candidates = api.search_subreddits(query_text, limit=15)
            except Exception:
                online_candidates = None
                warnings.append(
                    "Online Reddit subreddit discovery was skipped because browser CDP is offline; "
                    "generated using the local offline ontology."
                )

        target_ratio = _normalize_ratio(payload.get("target_ratio"))
        tier1_count = _parse_tier1_count(payload.get("tier1_count"), default=18)
        name = str(payload.get("name") or "Auto-Generated Curation").strip() or "Auto-Generated Curation"

        manifest = AutoPresetGenerator(ontology).generate(
            evidences,
            name=name,
            target_ratio=target_ratio,
            tier1_count=tier1_count,
            online_candidates=online_candidates,
        )
        return {
            "manifest": manifest,
            "evidences_count": len(evidences),
            "sources_used": sources_used,
            "warnings": warnings,
        }

    def mix_presets(
        self,
        weights: dict[str, float],
        target_ratio: tuple[int, int, int] = (40, 35, 25),
        tier1_count: int = 18,
    ) -> dict[str, Any]:
        resolved_tier1 = _parse_tier1_count(tier1_count, default=18)

        validated_weights: dict[str, float] = {}
        for preset_name, raw_w in weights.items():
            safe_name = validate_safe_identifier(preset_name, label="preset name")
            if safe_name.endswith(".json"):
                safe_name = safe_name[:-5]
            resolve_safe_child(
                self.presets_dir,
                f"{safe_name}.json",
                must_exist=True,
                not_found_code="PRESET_NOT_FOUND",
                not_found_hint="Fetch GET /api/presets to see valid preset IDs for mixing.",
            )
            if isinstance(raw_w, bool):
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    f"Invalid weight for {safe_name!r}: must be a non-negative number.",
                    code="INVALID_PARAMETER",
                )
            try:
                w = float(raw_w)
            except (TypeError, ValueError) as exc:
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    f"Invalid weight for {safe_name!r}.",
                    code="INVALID_PARAMETER",
                ) from exc
            if not math.isfinite(w) or w < 0:
                raise StudioHTTPError(
                    HTTPStatus.BAD_REQUEST,
                    f"Weight for {safe_name!r} must be a finite non-negative number.",
                    code="INVALID_PARAMETER",
                )
            if w > 0:
                validated_weights[safe_name] = w

        if not validated_weights:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "At least one preset with positive weight is required.",
                code="INVALID_PARAMETER",
                hint="Assign a weight > 0 to at least one built-in preset before blending.",
            )

        try:
            from rcurator.mixer import PresetMixer
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Preset mixer unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        ontology = self._load_ontology_repo()
        mixer = PresetMixer(ontology, self.presets_dir)
        mix_params = inspect.signature(mixer.mix).parameters
        supports_tier1 = "tier1_count" in mix_params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in mix_params.values()
        )
        try:
            if supports_tier1:
                manifest = mixer.mix(
                    validated_weights,
                    target_ratio=_normalize_ratio(target_ratio),
                    tier1_count=resolved_tier1,
                )
            else:
                manifest = mixer.mix(
                    validated_weights,
                    target_ratio=_normalize_ratio(target_ratio),
                )
        except json.JSONDecodeError as exc:
            raise StudioHTTPError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f"One of the selected presets contains invalid JSON: {exc}",
                code="CORRUPT_PRESET",
            ) from exc
        return {"manifest": manifest}

    def audit_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        _validate_manifest_structure(manifest)
        try:
            from rcurator.analytics import FeedHealthAuditor
            from rcurator.engine.ontology import normalize_manifest
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Analytics engine unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        ontology = self._load_ontology_repo()
        try:
            normalized = normalize_manifest(_strip_r_prefixes_in_manifest(manifest), ontology=ontology)
            return FeedHealthAuditor(ontology).audit_manifest(normalized)
        except (TypeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Could not audit manifest: {_sanitize_error_message(str(exc), 'invalid manifest fields')}",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            ) from exc

    def import_manifest(
        self,
        manifest: dict[str, Any],
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Validate, normalize, and audit a user-supplied custom JSON manifest."""
        _validate_manifest_structure(manifest)

        has_entries = any(
            isinstance(manifest.get(k), list) and len(manifest.get(k) or []) > 0
            for k in (
                "anchor_subreddits",
                "domain_priming_subreddits",
                "tier1_systems_subreddits",
                "custom_feeds",
            )
        )
        if not has_entries:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Manifest JSON must contain at least one subreddit or custom feed entry.",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            )

        try:
            from rcurator.analytics import FeedHealthAuditor
            from rcurator.engine.ontology import normalize_manifest
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Curation engine unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        ontology = self._load_ontology_repo()
        try:
            cleaned = _strip_r_prefixes_in_manifest(manifest)
            normalized = normalize_manifest(cleaned, ontology=ontology)
        except (TypeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid manifest schema: {_sanitize_error_message(str(exc), 'unparseable manifest fields')}",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            ) from exc

        has_valid_entries = bool(
            (normalized.get("anchor_subreddits") or [])
            or (normalized.get("domain_priming_subreddits") or [])
            or any(
                isinstance(f, dict) and bool(f.get("subreddits"))
                for f in (normalized.get("custom_feeds") or [])
            )
        )
        if not has_valid_entries:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Manifest JSON contained no valid subreddit names after normalization.",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            )

        audit = FeedHealthAuditor(ontology).audit_manifest(normalized)
        safe_name = sanitize_filename(filename, default="custom_manifest.json")
        return {
            "filename": safe_name,
            "manifest": normalized,
            "audit": audit,
        }

    def audit_live(
        self,
        target_ratio: tuple[int, int, int] = (40, 35, 25),
        cdp_port: int | None = None,
    ) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        try:
            from rcurator.analytics import FeedHealthAuditor
            from rcurator.cdp_client import acquire_reddit_session
            from rcurator.reddit_api import RedditAPIClient
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Live audit dependencies unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        session = acquire_reddit_session(target_port)
        api = RedditAPIClient(session.access_token, session.username)
        live_subs = api.fetch_all_subscriptions()
        sub_names = [entry.get("name", key) for key, entry in live_subs.items()]
        ontology = self._load_ontology_repo()
        return FeedHealthAuditor(ontology).audit_live(sub_names, target_ratio=_normalize_ratio(target_ratio))

    def _normalize_manifest_payload(self, manifest: dict[str, Any]) -> dict[str, Any]:
        _validate_manifest_structure(manifest)
        cleaned = _strip_r_prefixes_in_manifest(manifest)
        try:
            from rcurator.engine.ontology import OntologyRepository, normalize_manifest
        except ImportError:
            return cleaned
        ontology = None
        if self.ontology_path.is_file():
            try:
                ontology = OntologyRepository.load(self.ontology_path)
            except (OSError, json.JSONDecodeError, ValueError):
                ontology = None
        try:
            return normalize_manifest(cleaned, ontology=ontology)
        except (TypeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid manifest payload: {_sanitize_error_message(str(exc), 'malformed manifest')}",
                code="INVALID_MANIFEST",
                hint=_MANIFEST_SCHEMA_HINT,
            ) from exc

    def _extract_desired_subreddits(self, normalized_manifest: dict[str, Any]) -> list[str]:
        desired: list[str] = []
        seen: set[str] = set()
        priming = (
            normalized_manifest.get("domain_priming_subreddits")
            or normalized_manifest.get("tier1_systems_subreddits")
            or []
        )
        for entry in list(normalized_manifest.get("anchor_subreddits") or []) + list(priming):
            name = entry.get("name") if isinstance(entry, dict) else str(entry)
            clean_name = _strip_r_prefix(name)
            if clean_name and clean_name.lower() not in seen:
                seen.add(clean_name.lower())
                desired.append(clean_name)
        return desired

    def compute_diff(
        self,
        manifest: dict[str, Any],
        prune: bool = False,
        keep: list[str] | None = None,
        cdp_port: int | None = None,
        offline_fallback: bool = False,
    ) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        normalized_manifest = self._normalize_manifest_payload(manifest)
        try:
            from rcurator.cdp_client import acquire_reddit_session
            from rcurator.reddit_api import RedditAPIClient
            from rcurator.state import SnapshotManager
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Runtime sync dependencies unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        try:
            session = acquire_reddit_session(target_port)
        except Exception as exc:
            if not offline_fallback:
                raise
            desired = self._extract_desired_subreddits(normalized_manifest)
            feeds_preview: dict[str, dict[str, Any]] = {}
            for feed in list(normalized_manifest.get("custom_feeds") or []):
                if not isinstance(feed, dict):
                    continue
                fname = str(feed.get("feed_name") or "focus_domain").strip() or "focus_domain"
                subs = [_strip_r_prefix(s) for s in (feed.get("subreddits") or []) if _strip_r_prefix(s)]
                feeds_preview[fname] = {
                    "action": "create",
                    "added_subreddits": subs,
                    "removed_subreddits": [],
                    "final_subreddits": subs,
                }
            reason = _humanize_network_text(
                str(exc),
                fallback=f"Browser CDP is offline on port {target_port}.",
                cdp_port=target_port,
            )
            return {
                "mode": "offline_preview",
                "cdp_reachable": False,
                "reason": reason,
                "warnings": [
                    f"Showing offline diff preview against an empty baseline ({reason}). "
                    "Connect your Reddit browser for an exact live account diff."
                ],
                "to_subscribe": desired,
                "already_subscribed": [],
                "to_unsubscribe": [],
                "unmanaged_kept": [],
                "custom_feeds": feeds_preview,
                "has_changes": bool(desired or feeds_preview),
            }

        api = RedditAPIClient(session.access_token, session.username)
        live_subs = api.fetch_all_subscriptions()
        live_feeds = api.fetch_custom_feeds()
        sub_names = [entry.get("name", key) for key, entry in live_subs.items()]
        diff = SnapshotManager(self.snapshots_dir).compute_diff(
            normalized_manifest,
            live_subs=sub_names,
            live_feeds=live_feeds,
            prune=bool(prune),
            keep=set(keep or []),
        )
        if isinstance(diff, dict):
            diff.setdefault("mode", "live_diff")
            diff.setdefault("cdp_reachable", True)
        return diff

    def sync_manifest(
        self,
        manifest: dict[str, Any],
        dry_run: bool = True,
        prune: bool = False,
        keep: list[str] | None = None,
        cdp_port: int | None = None,
    ) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        normalized_manifest = self._normalize_manifest_payload(manifest)
        desired = self._extract_desired_subreddits(normalized_manifest)

        try:
            from rcurator.cdp_client import acquire_reddit_session, activate_following_feed
            from rcurator.reddit_api import RedditAPIClient, _partition_feed_subreddits
            from rcurator.state import SnapshotManager
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Runtime sync dependencies unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        if not dry_run:
            if not self._mutation_lock.acquire(blocking=False):
                raise StudioHTTPError(
                    HTTPStatus.CONFLICT,
                    "Another live sync or rollback operation is already in progress.",
                    code="OPERATION_IN_PROGRESS",
                )

        try:
            try:
                session = acquire_reddit_session(target_port)
            except Exception as exc:
                if not dry_run:
                    raise
                analytics: dict[str, Any] | None = None
                try:
                    analytics = self.audit_manifest(normalized_manifest)
                except Exception:
                    analytics = None
                custom_feeds_preview: dict[str, dict[str, Any]] = {}
                for feed in list(normalized_manifest.get("custom_feeds") or []):
                    if not isinstance(feed, dict):
                        continue
                    raw_name = str(feed.get("feed_name") or "focus_domain").strip() or "focus_domain"
                    display_name = str(feed.get("display_name") or raw_name)
                    subs = [_strip_r_prefix(s) for s in (feed.get("subreddits") or []) if _strip_r_prefix(s)]
                    try:
                        partitions = _partition_feed_subreddits(raw_name, display_name, subs)
                    except Exception:
                        partitions = [(raw_name, display_name, subs)]
                    for chunk_name, chunk_display, chunk_subs in partitions:
                        custom_feeds_preview[chunk_name] = {
                            "status": "dry_run",
                            "display_name": chunk_display,
                            "http_code": None,
                            "endpoint": f"/api/multi/user/offline/m/{chunk_name}",
                            "path": f"/user/offline/m/{chunk_name}",
                            "subreddits": chunk_subs,
                            "error": None,
                        }
                clean_reason = _humanize_network_text(
                    str(exc),
                    fallback=f"Browser CDP is offline on port {target_port}.",
                    cdp_port=target_port,
                )
                return {
                    "dry_run": True,
                    "mode": "offline_dry_run",
                    "cdp_reachable": False,
                    "reason": clean_reason,
                    "username": None,
                    "snapshot_id": None,
                    "subscriptions": {
                        "dry_run": True,
                        "already_subscribed": [],
                        "subscribed": desired,
                        "unsubscribed": [],
                        "kept_unmanaged": [],
                        "failed": [],
                    },
                    "custom_feeds": custom_feeds_preview,
                    "following_feed": None,
                    "analytics": analytics,
                    "has_failures": False,
                    "warnings": [],
                }

            api = RedditAPIClient(session.access_token, session.username)
            snapshot_id: str | None = None
            if not dry_run:
                live_subs = api.fetch_all_subscriptions()
                live_feeds = api.fetch_custom_feeds()
                try:
                    snap = SnapshotManager(self.snapshots_dir).create_snapshot(
                        session.username,
                        live_subs,
                        live_feeds,
                        normalized_manifest,
                    )
                except OSError as exc:
                    raise StudioHTTPError(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        f"Could not save pre-sync snapshot before mutating Reddit: {_sanitize_error_message(str(exc), 'disk error')}",
                        code="SERVICE_UNAVAILABLE",
                        hint="Check write permissions and available disk space for your snapshots directory.",
                    ) from exc
                snapshot_id = snap.get("snapshot_id")

            subs_result = api.sync_subscriptions(
                desired,
                dry_run=bool(dry_run),
                prune=bool(prune),
                keep=set(keep or []),
            )
            feeds_result = api.sync_custom_feeds(
                list(normalized_manifest.get("custom_feeds") or []),
                dry_run=bool(dry_run),
            )
            following_result: dict[str, Any] | None = None
            if not dry_run and normalized_manifest.get("feed_mode", "following") == "following":
                try:
                    following_result = activate_following_feed(session.ws_url)
                except Exception as exc:
                    following_result = {
                        "success": False,
                        "method_used": "error",
                        "message": _humanize_network_text(
                            str(exc), fallback="Could not activate Following feed."
                        ),
                    }

            has_failures, warnings = _collect_sync_failures(subs_result, feeds_result, following_result)

            result: dict[str, Any] = {
                "dry_run": bool(dry_run),
                "cdp_reachable": True,
                "username": session.username,
                "snapshot_id": snapshot_id,
                "subscriptions": subs_result,
                "custom_feeds": feeds_result,
                "following_feed": following_result,
                "has_failures": has_failures,
                "warnings": warnings,
            }
            if dry_run:
                result["mode"] = "live_dry_run"
                try:
                    result["analytics"] = self.audit_manifest(normalized_manifest)
                except Exception:
                    result["analytics"] = None
            return result
        finally:
            if not dry_run:
                self._mutation_lock.release()

    def _scan_snapshots_resilient(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Safely scan snapshots directory, skipping corrupted or unreadable JSON files."""
        warnings: list[str] = []
        if not self.snapshots_dir.exists():
            return [], warnings
        if not self.snapshots_dir.is_dir():
            return [], [f"Snapshots path is not a directory: {self.snapshots_dir}"]

        summaries: list[dict[str, Any]] = []
        try:
            entries = list(self.snapshots_dir.iterdir())
        except OSError as exc:
            return [], [f"Could not read snapshots directory: {_sanitize_error_message(str(exc), 'permission denied')}"]

        for entry in entries:
            if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
                continue
            try:
                resolved = entry.resolve()
                if not resolved.is_relative_to(self.snapshots_dir):
                    continue
                data = json.loads(resolved.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                warnings.append(f"Skipped unreadable or corrupted snapshot file: {entry.name}")
                continue
            if not isinstance(data, dict) or not data.get("snapshot_id"):
                warnings.append(f"Skipped malformed snapshot file (missing snapshot_id): {entry.name}")
                continue
            subs = data.get("subscriptions") if isinstance(data.get("subscriptions"), list) else []
            feeds = data.get("custom_feeds") if isinstance(data.get("custom_feeds"), list) else []
            try:
                subs_count = int(data.get("subscriptions_count", len(subs)))
            except (TypeError, ValueError):
                subs_count = len(subs)
            try:
                feeds_count = int(data.get("custom_feeds_count", len(feeds)))
            except (TypeError, ValueError):
                feeds_count = len(feeds)
            summaries.append(
                {
                    "snapshot_id": str(data["snapshot_id"]),
                    "created_at": str(data.get("created_at") or ""),
                    "username": str(data.get("username") or ""),
                    "subscriptions_count": max(0, subs_count),
                    "custom_feeds_count": max(0, feeds_count),
                    "manifest_name": data.get("manifest_name"),
                    "path": str(resolved),
                }
            )
        summaries.sort(key=lambda item: (item["created_at"], item["snapshot_id"]), reverse=True)
        return summaries, warnings

    def list_snapshots_detailed(self) -> tuple[list[dict[str, Any]], list[str]]:
        try:
            from rcurator.state import SnapshotManager
        except ImportError:
            return [], ["Snapshot manager module unavailable."]

        try:
            snaps = SnapshotManager(self.snapshots_dir).list_snapshots()
        except (OSError, ValueError, TypeError):
            return self._scan_snapshots_resilient()

        # Check if any *.json files were skipped due to corruption so callers get a clear warning
        warnings: list[str] = []
        if self.snapshots_dir.is_dir():
            try:
                json_files = [
                    e for e in self.snapshots_dir.iterdir() if not e.is_symlink() and e.is_file() and e.suffix == ".json"
                ]
                corrupt_count = max(0, len(json_files) - len(snaps))
                if corrupt_count > 0:
                    warnings.append(
                        f"Skipped {corrupt_count} corrupted or malformed snapshot file(s) in {self.snapshots_dir.name}."
                    )
            except OSError:
                pass
        return snaps, warnings

    def list_snapshots(self) -> list[dict[str, Any]]:
        snaps, _ = self.list_snapshots_detailed()
        return snaps

    def rollback(
        self,
        snapshot_id: str,
        dry_run: bool = False,
        cdp_port: int | None = None,
    ) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        if snapshot_id != "latest":
            validate_safe_identifier(snapshot_id, label="snapshot_id")
            if self.snapshots_dir.exists():
                resolve_safe_child(self.snapshots_dir, snapshot_id, must_exist=False)
        try:
            from rcurator.cdp_client import acquire_reddit_session
            from rcurator.reddit_api import RedditAPIClient
            from rcurator.state import SnapshotManager
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Rollback dependencies unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        manager = SnapshotManager(self.snapshots_dir)
        # Validate snapshot existence & JSON integrity BEFORE touching browser CDP
        try:
            loaded_snapshot = manager.load_snapshot(snapshot_id)
        except FileNotFoundError as exc:
            raise StudioHTTPError(
                HTTPStatus.NOT_FOUND,
                str(exc),
                code="SNAPSHOT_NOT_FOUND",
            ) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                f"Snapshot {snapshot_id!r} is corrupted or invalid: {_sanitize_error_message(str(exc), 'invalid snapshot JSON')}",
                code="CORRUPT_SNAPSHOT",
            ) from exc
        except OSError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Could not read snapshot {snapshot_id!r}: {_sanitize_error_message(str(exc), 'I/O error')}",
                code="SERVICE_UNAVAILABLE",
            ) from exc

        if not dry_run:
            if not self._mutation_lock.acquire(blocking=False):
                raise StudioHTTPError(
                    HTTPStatus.CONFLICT,
                    "Another live sync or rollback operation is already in progress.",
                    code="OPERATION_IN_PROGRESS",
                )

        try:
            try:
                session = acquire_reddit_session(target_port)
            except Exception as exc:
                if not dry_run:
                    raise
                snap_subs = loaded_snapshot.get("subscriptions")
                restored_subs = [str(s) for s in snap_subs if str(s).strip()] if isinstance(snap_subs, list) else []
                snap_feeds = loaded_snapshot.get("custom_feeds")
                restored_feeds: dict[str, Any] = {}
                if isinstance(snap_feeds, list):
                    for feed in snap_feeds:
                        if not isinstance(feed, dict):
                            continue
                        fname = str(feed.get("feed_name") or feed.get("name") or "").strip()
                        if not fname:
                            continue
                        fsubs = feed.get("subreddits") if isinstance(feed.get("subreddits"), list) else []
                        restored_feeds[fname] = {
                            "status": "dry_run",
                            "subreddits": [str(s) for s in fsubs if str(s).strip()],
                            "error": None,
                        }
                clean_reason = _humanize_network_text(
                    str(exc),
                    fallback=f"Browser CDP is offline on port {target_port}.",
                    cdp_port=target_port,
                )
                return {
                    "snapshot_id": str(loaded_snapshot.get("snapshot_id") or snapshot_id),
                    "username": loaded_snapshot.get("username"),
                    "dry_run": True,
                    "mode": "offline_dry_run",
                    "cdp_reachable": False,
                    "reason": clean_reason,
                    "warnings": [
                        f"Previewing snapshot contents offline ({clean_reason}). "
                        "Connect your Reddit browser to compute exact live removals or execute rollback."
                    ],
                    "restored_subscriptions": restored_subs,
                    "removed_subscriptions": [],
                    "restored_custom_feeds": restored_feeds,
                    "deleted_custom_feeds": [],
                    "success": True,
                }

            api = RedditAPIClient(session.access_token, session.username)
            rb_result = manager.rollback(snapshot_id, api, dry_run=bool(dry_run))
            if isinstance(rb_result, dict):
                rb_result.setdefault("cdp_reachable", True)
                if dry_run:
                    rb_result.setdefault("mode", "live_dry_run")
            return rb_result
        finally:
            if not dry_run:
                self._mutation_lock.release()

    def launch_browser(self, port: int | None = None, preferred: str | None = None) -> dict[str, Any]:
        target_port = _validate_cdp_port(port, self.cdp_port)
        if preferred is not None and not isinstance(preferred, str):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Field 'browser' must be a string browser ID.",
                code="INVALID_PARAMETER",
            )
        try:
            from rcurator.browser import BrowserLauncher
        except ImportError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"Browser launcher unavailable: {exc}",
                code="DEPENDENCY_UNAVAILABLE",
            ) from exc

        try:
            return BrowserLauncher().launch(port=target_port, preferred=preferred)
        except FileNotFoundError as exc:
            raise StudioHTTPError(
                HTTPStatus.NOT_FOUND,
                str(exc),
                code="BROWSER_NOT_FOUND",
            ) from exc
        except ValueError as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                str(exc),
                code="INVALID_PARAMETER",
            ) from exc
        except TimeoutError as exc:
            raise StudioHTTPError(
                HTTPStatus.GATEWAY_TIMEOUT,
                str(exc),
                code="TIMEOUT",
            ) from exc
        except RuntimeError as exc:
            raise StudioHTTPError(
                HTTPStatus.SERVICE_UNAVAILABLE,
                str(exc),
                code="BROWSER_LAUNCH_FAILED",
            ) from exc


_GET_ONLY_API_ROUTES = frozenset({"/api/status", "/api/doctor", "/api/presets", "/api/snapshots", "/api/about"})
_POST_ONLY_API_ROUTES = frozenset(
    {
        "/api/upload-resume",
        "/api/generate",
        "/api/mix",
        "/api/import-manifest",
        "/api/audit",
        "/api/rebalance",
        "/api/presets/save",
        "/api/diff",
        "/api/sync",
        "/api/rollback",
        "/api/launch-browser",
    }
)


def _normalize_api_path(path: str) -> str:
    """Normalize trailing slashes on API routes while keeping static paths strict."""
    if path.startswith("/api/") and len(path) > 5 and path.endswith("/"):
        return path.rstrip("/")
    return path


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed.")


def _supports_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kwarg_name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


class StudioHTTPServer(ThreadingHTTPServer):
    """Loopback-only ThreadingHTTPServer holding CSRF state and studio backend."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        backend: Any,
        static_dir: Path,
        csrf_token: str,
        cdp_port: int = DEFAULT_CDP_PORT,
    ) -> None:
        if server_address[0] == "::1":
            self.address_family = socket.AF_INET6
        super().__init__(server_address, RequestHandlerClass)
        self.backend = backend
        self.static_dir = static_dir.resolve()
        self.csrf_token = csrf_token
        self.cdp_port = int(cdp_port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Suppress noisy tracebacks on routine client disconnects / broken pipes."""
        import sys

        exc_type, _, _ = sys.exc_info()
        if exc_type is not None and issubclass(
            exc_type, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)
        ):
            return
        super().handle_error(request, client_address)


class StudioRequestHandler(BaseHTTPRequestHandler):
    """HTTP request handler implementing all 14 Studio REST and static routes."""

    protocol_version = "HTTP/1.1"
    timeout = 30.0

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    @property
    def studio_server(self) -> StudioHTTPServer:
        return self.server  # type: ignore[return-value]

    def _safe_write(self, data: bytes) -> None:
        if not data:
            return
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_security_headers(self, *, is_static: bool = False) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if is_static:
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'",
            )

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
        send_body: bool = True,
    ) -> None:
        safe_payload = _redact_secrets(payload)
        try:
            body = json.dumps(safe_payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            fallback = build_error_payload(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "Failed to serialize response payload.",
                code="INTERNAL_ERROR",
            )
            status = int(HTTPStatus.INTERNAL_SERVER_ERROR)
            body = json.dumps(fallback, ensure_ascii=False).encode("utf-8")

        if int(status) >= 400:
            self.close_connection = True
        try:
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if int(status) >= 400:
                self.send_header("Connection", "close")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self._send_security_headers(is_static=False)
            self.end_headers()
            if send_body:
                self._safe_write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_error_envelope(
        self,
        status: int,
        message: str,
        *,
        code: str | None = None,
        hint: str | None = None,
        extra_headers: dict[str, str] | None = None,
        send_body: bool = True,
    ) -> None:
        payload = build_error_payload(int(status), message, code=code, hint=hint)
        self._send_json(int(status), payload, extra_headers=extra_headers, send_body=send_body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Override default HTML error responses so every error is a structured JSON envelope."""
        status_int = int(code)
        err_code = "METHOD_NOT_ALLOWED" if status_int == 501 else None
        if status_int == 501:
            status_int = int(HTTPStatus.METHOD_NOT_ALLOWED)
        msg = message or explain or f"HTTP {status_int} error."
        extra = {"Allow": "GET, POST, HEAD, OPTIONS"} if status_int == int(HTTPStatus.METHOD_NOT_ALLOWED) else None
        self._send_error_envelope(
            status_int,
            msg,
            code=err_code,
            extra_headers=extra,
            send_body=(getattr(self, "command", "") != "HEAD"),
        )

    def _send_no_content(self, *, extra_headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self._send_security_headers(is_static=False)
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_file(self, path: Path, *, send_body: bool = True) -> None:
        try:
            data = path.read_bytes()
        except FileNotFoundError as exc:
            raise StudioHTTPError(HTTPStatus.NOT_FOUND, f"Static asset not found: {path.name}", code="NOT_FOUND") from exc
        except OSError as exc:
            raise StudioHTTPError(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                f"Could not read static asset: {path.name}",
                code="INTERNAL_ERROR",
            ) from exc
        mime = MIME_TYPES.get(path.suffix.lower(), "application/octet-stream")
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self._send_security_headers(is_static=True)
            self.end_headers()
            if send_body:
                self._safe_write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _enforce_security(self, *, require_csrf: bool, send_body: bool = True) -> bool:
        if not validate_host_header(self.headers.get("Host")):
            self._send_error_envelope(
                HTTPStatus.FORBIDDEN,
                "Forbidden: invalid Host header.",
                code="INVALID_HOST",
                send_body=send_body,
            )
            return False

        origin = self.headers.get("Origin")
        if origin is not None and not validate_origin_header(origin):
            self._send_error_envelope(
                HTTPStatus.FORBIDDEN,
                "Forbidden: invalid Origin header.",
                code="INVALID_ORIGIN",
                send_body=send_body,
            )
            return False

        if require_csrf:
            token = self.headers.get("X-Curator-Token") or ""
            if not token or not secrets.compare_digest(token, self.studio_server.csrf_token):
                self._send_error_envelope(
                    HTTPStatus.FORBIDDEN,
                    "Forbidden: missing or invalid X-Curator-Token.",
                    code="INVALID_CSRF",
                    send_body=send_body,
                )
                return False

        return True

    def _read_raw_body(self, max_bytes: int) -> bytes:
        transfer_enc = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in transfer_enc:
            raise StudioHTTPError(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required.",
                code="LENGTH_REQUIRED",
            )

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise StudioHTTPError(
                HTTPStatus.LENGTH_REQUIRED,
                "Content-Length header is required.",
                code="LENGTH_REQUIRED",
            )

        try:
            content_length = int(raw_len)
        except ValueError as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Invalid Content-Length header.",
                code="BAD_REQUEST",
            ) from exc
        if content_length < 0:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Negative Content-Length.",
                code="BAD_REQUEST",
            )
        if content_length > max_bytes:
            raise StudioHTTPError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Payload exceeds maximum limit of {max_bytes} bytes.",
                code="PAYLOAD_TOO_LARGE",
            )
        try:
            data = self.rfile.read(content_length)
        except TimeoutError as exc:
            raise StudioHTTPError(
                HTTPStatus.REQUEST_TIMEOUT,
                "Timed out while reading request body.",
                code="TIMEOUT",
            ) from exc
        except OSError as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Connection closed while reading request body.",
                code="INCOMPLETE_BODY",
            ) from exc
        if len(data) < content_length:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "Incomplete request body: fewer bytes received than Content-Length.",
                code="INCOMPLETE_BODY",
            )
        if len(data) > max_bytes:
            raise StudioHTTPError(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"Payload exceeds maximum limit of {max_bytes} bytes.",
                code="PAYLOAD_TOO_LARGE",
            )
        return data

    def _read_json_body(self) -> dict[str, Any]:
        raw = self._read_raw_body(MAX_JSON_BODY_BYTES)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                f"Invalid JSON body: {exc}",
                code="INVALID_JSON",
            ) from exc
        if not isinstance(parsed, dict):
            raise StudioHTTPError(
                HTTPStatus.BAD_REQUEST,
                "JSON request body must be an object.",
                code="INVALID_JSON",
            )
        return parsed

    def _handle_get_or_head(self, *, send_body: bool) -> None:
        if not self._enforce_security(require_csrf=False, send_body=send_body):
            return

        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        path = _normalize_api_path(raw_path)

        try:
            if path == "/":
                index_file = resolve_safe_child(self.studio_server.static_dir, "index.html", must_exist=True)
                self._send_file(index_file, send_body=send_body)
                return

            if path == "/favicon.ico":
                fav = (self.studio_server.static_dir / "favicon.ico").resolve()
                if fav.is_file() and fav.is_relative_to(self.studio_server.static_dir):
                    self._send_file(fav, send_body=send_body)
                else:
                    self._send_no_content()
                return

            if path.startswith("/static/"):
                rel_asset = path[len("/static/") :]
                asset_file = resolve_safe_child(self.studio_server.static_dir, rel_asset, must_exist=True)
                self._send_file(asset_file, send_body=send_body)
                return

            if path == "/api/status":
                query_params = urllib.parse.parse_qs(parsed.query)
                raw_cdp_port = query_params.get("cdp_port", [None])[0]
                if raw_cdp_port is not None:
                    req_cdp_port = _validate_cdp_port(raw_cdp_port, self.studio_server.cdp_port)
                    status_data = dict(self.studio_server.backend.get_status(cdp_port=req_cdp_port))
                else:
                    status_data = dict(self.studio_server.backend.get_status())
                status_data["csrf_token"] = self.studio_server.csrf_token
                status_data["host"] = self.studio_server.server_address[0]
                status_data["port"] = self.studio_server.server_port
                status_data.setdefault("cdp_port", self.studio_server.cdp_port)
                self._send_json(HTTPStatus.OK, status_data, send_body=send_body)
                return

            if path == "/api/doctor":
                query_params = urllib.parse.parse_qs(parsed.query)
                raw_cdp_port = query_params.get("cdp_port", [None])[0]
                backend_doctor = self.studio_server.backend.get_doctor
                if raw_cdp_port is not None:
                    req_cdp_port = _validate_cdp_port(raw_cdp_port, self.studio_server.cdp_port)
                    if _supports_kwarg(backend_doctor, "cdp_port"):
                        doctor_data = dict(backend_doctor(cdp_port=req_cdp_port))
                    else:
                        doctor_data = dict(backend_doctor())
                else:
                    doctor_data = dict(backend_doctor())
                doctor_data.setdefault("ok", True)
                doctor_data.setdefault("cdp_port", self.studio_server.cdp_port)
                self._send_json(HTTPStatus.OK, doctor_data, send_body=send_body)
                return

            if path == "/api/presets":
                query_params = urllib.parse.parse_qs(parsed.query)
                raw_source = query_params.get("source", ["all"])[0]
                backend_list = self.studio_server.backend.list_presets
                if _supports_kwarg(backend_list, "source"):
                    presets = backend_list(source=raw_source)
                else:
                    presets = backend_list()
                builtin_count = sum(1 for item in presets if item.get("source", "builtin") != "custom")
                custom_count = sum(1 for item in presets if item.get("source") == "custom")
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "presets": presets,
                        "builtin_count": builtin_count,
                        "custom_count": custom_count,
                    },
                    send_body=send_body,
                )
                return

            if path in _POST_ONLY_API_ROUTES:
                self._send_error_envelope(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    f"Method {self.command} is not allowed for {path}; use POST.",
                    code="METHOD_NOT_ALLOWED",
                    extra_headers={"Allow": "POST, OPTIONS"},
                    send_body=send_body,
                )
                return

            if path.startswith("/api/presets/"):
                raw_name = path[len("/api/presets/") :]
                try:
                    preset = self.studio_server.backend.get_preset(raw_name)
                except FileNotFoundError as exc:
                    raise StudioHTTPError(
                        HTTPStatus.NOT_FOUND,
                        f"Preset not found: {raw_name}",
                        code="PRESET_NOT_FOUND",
                    ) from exc
                self._send_json(HTTPStatus.OK, preset, send_body=send_body)
                return

            if path == "/api/snapshots":
                backend = self.studio_server.backend
                if (
                    isinstance(backend, DefaultStudioBackend)
                    and type(backend).list_snapshots is DefaultStudioBackend.list_snapshots
                ):
                    snapshots, warnings = backend.list_snapshots_detailed()
                else:
                    snapshots = backend.list_snapshots()
                    warnings = []
                self._send_json(
                    HTTPStatus.OK,
                    {"snapshots": snapshots, "warnings": warnings},
                    send_body=send_body,
                )
                return

            if path == "/api/about":
                about_data = self.studio_server.backend.get_about()
                self._send_json(HTTPStatus.OK, about_data, send_body=send_body)
                return

            self._send_error_envelope(
                HTTPStatus.NOT_FOUND,
                f"Unknown endpoint: {path}",
                code="NOT_FOUND",
                send_body=send_body,
            )
        except StudioHTTPError as exc:
            self._send_json(exc.status, exc.to_payload(), send_body=send_body)
        except Exception as exc:
            status, payload = _map_exception_to_envelope(exc)
            self._send_json(status, payload, send_body=send_body)

    def do_GET(self) -> None:
        self._handle_get_or_head(send_body=True)

    def do_HEAD(self) -> None:
        self._handle_get_or_head(send_body=False)

    def do_OPTIONS(self) -> None:
        if not self._enforce_security(require_csrf=False, send_body=False):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = _normalize_api_path(parsed.path)
        if path in _POST_ONLY_API_ROUTES:
            allow = "POST, OPTIONS"
        elif path in _GET_ONLY_API_ROUTES or path == "/" or path.startswith("/api/presets/") or path.startswith("/static/"):
            allow = "GET, HEAD, OPTIONS"
        else:
            allow = "GET, POST, HEAD, OPTIONS"
        self._send_no_content(extra_headers={"Allow": allow})

    def _reject_unsupported_method(self) -> None:
        if not self._enforce_security(require_csrf=False):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = _normalize_api_path(parsed.path)
        if path in _POST_ONLY_API_ROUTES:
            allow = "POST, OPTIONS"
        elif path in _GET_ONLY_API_ROUTES or path == "/" or path.startswith("/api/presets/") or path.startswith("/static/"):
            allow = "GET, HEAD, OPTIONS"
        else:
            allow = "GET, POST, HEAD, OPTIONS"
        self._send_error_envelope(
            HTTPStatus.METHOD_NOT_ALLOWED,
            f"Method {self.command} is not supported by Web Studio.",
            code="METHOD_NOT_ALLOWED",
            extra_headers={"Allow": allow},
        )

    def do_PUT(self) -> None:
        self._reject_unsupported_method()

    def do_DELETE(self) -> None:
        self._reject_unsupported_method()

    def do_PATCH(self) -> None:
        self._reject_unsupported_method()

    def do_POST(self) -> None:
        if not self._enforce_security(require_csrf=True):
            return

        parsed = urllib.parse.urlsplit(self.path)
        path = _normalize_api_path(parsed.path)

        try:
            if (
                path not in _POST_ONLY_API_ROUTES
                and (
                    path in _GET_ONLY_API_ROUTES
                    or path.startswith("/api/presets/")
                    or path == "/"
                    or path.startswith("/static/")
                )
            ):
                self._send_error_envelope(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    f"Method POST is not allowed for {path}; use GET.",
                    code="METHOD_NOT_ALLOWED",
                    extra_headers={"Allow": "GET, HEAD, OPTIONS"},
                )
                return

            if path == "/api/upload-resume":
                raw_body = self._read_raw_body(MAX_UPLOAD_BYTES)
                if not raw_body:
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Uploaded resume payload is empty.",
                        code="EMPTY_UPLOAD",
                    )
                content_type = self.headers.get("Content-Type") or "application/octet-stream"
                if "multipart/form-data" in content_type.lower():
                    filename, file_bytes = parse_multipart_upload(content_type, raw_body)
                else:
                    default_name = "resume.txt" if "text/" in content_type.lower() else "resume.pdf"
                    filename = sanitize_filename(self.headers.get("X-Filename"), default=default_name)
                    file_bytes = raw_body
                if not file_bytes:
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Uploaded file is empty.",
                        code="EMPTY_UPLOAD",
                    )
                result = self.studio_server.backend.parse_resume_bytes(file_bytes, filename=filename)
                self._send_json(HTTPStatus.OK, result)
                return

            if path not in _POST_ONLY_API_ROUTES:
                self._send_error_envelope(
                    HTTPStatus.NOT_FOUND,
                    f"Unknown endpoint: {path}",
                    code="NOT_FOUND",
                )
                return

            payload = self._read_json_body()

            if path == "/api/generate":
                raw_ws = payload.get("workspace_path")
                if raw_ws is not None and not isinstance(raw_ws, str):
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Field 'workspace_path' must be a string.",
                        code="INVALID_PARAMETER",
                    )
                workspace_raw = str(raw_ws or "").strip()
                if workspace_raw:
                    validate_workspace_path(workspace_raw)
                if "cdp_port" in payload and payload.get("cdp_port") is not None:
                    payload = dict(payload)
                    payload["cdp_port"] = _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                result = self.studio_server.backend.generate(payload)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/mix":
                weights = payload.get("weights")
                if not isinstance(weights, dict) or not weights:
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "'weights' must be a non-empty object.",
                        code="INVALID_PARAMETER",
                        hint="Pass 'weights' as an object mapping preset IDs to positive numbers.",
                    )
                for preset_key in weights:
                    validate_safe_identifier(str(preset_key), label="preset name")
                target_ratio = _normalize_ratio(payload.get("target_ratio"))
                raw_tier1 = payload.get("tier1_count")
                backend_mix = self.studio_server.backend.mix_presets
                supports_tier1 = _supports_kwarg(backend_mix, "tier1_count")
                if raw_tier1 is not None and raw_tier1 != "" and supports_tier1:
                    tier1_val = _parse_tier1_count(raw_tier1, default=18)
                    result = backend_mix(weights, target_ratio=target_ratio, tier1_count=tier1_val)
                else:
                    result = backend_mix(weights, target_ratio=target_ratio)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/import-manifest":
                manifest = _extract_manifest(payload)
                raw_filename = payload.get("filename")
                if raw_filename is not None and not isinstance(raw_filename, str):
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Field 'filename' must be a string.",
                        code="INVALID_PARAMETER",
                    )
                filename = str(raw_filename) if isinstance(raw_filename, str) else None
                result = self.studio_server.backend.import_manifest(manifest, filename=filename)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/audit":
                if payload.get("live"):
                    target_ratio = _normalize_ratio(payload.get("target_ratio"))
                    backend_audit_live = self.studio_server.backend.audit_live
                    if (
                        "cdp_port" in payload
                        and payload.get("cdp_port") is not None
                        and _supports_kwarg(backend_audit_live, "cdp_port")
                    ):
                        req_port = _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                        audit_res = backend_audit_live(target_ratio=target_ratio, cdp_port=req_port)
                    else:
                        if "cdp_port" in payload and payload.get("cdp_port") is not None:
                            _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                        audit_res = backend_audit_live(target_ratio=target_ratio)
                else:
                    manifest = _extract_manifest(payload)
                    audit_res = self.studio_server.backend.audit_manifest(manifest)
                self._send_json(HTTPStatus.OK, {"audit": audit_res})
                return

            if path == "/api/rebalance":
                manifest = _extract_manifest(payload)
                raw_ratio = payload.get("target_ratio")
                raw_swaps = payload.get("max_swaps", 4)
                if raw_swaps is None or raw_swaps == "":
                    raw_swaps = 4
                rb_res = self.studio_server.backend.rebalance_manifest(
                    manifest,
                    target_ratio=raw_ratio,
                    max_swaps=raw_swaps,
                )
                self._send_json(HTTPStatus.OK, rb_res)
                return

            if path == "/api/presets/save":
                raw_key = payload.get("key")
                manifest = _extract_manifest(payload)
                overwrite = bool(payload.get("overwrite", False))
                save_res = self.studio_server.backend.save_custom_preset(
                    raw_key,
                    manifest,
                    overwrite=overwrite,
                )
                self._send_json(HTTPStatus.OK, save_res)
                return

            if path == "/api/diff":
                manifest = _extract_manifest(payload)
                prune = bool(payload.get("prune", False))
                keep = _parse_keep_list(payload.get("keep"))
                offline_fallback = bool(payload.get("offline_fallback", False))
                backend_diff = self.studio_server.backend.compute_diff
                diff_kwargs: dict[str, Any] = {"prune": prune, "keep": keep}
                if "cdp_port" in payload and payload.get("cdp_port") is not None:
                    req_port = _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                    if _supports_kwarg(backend_diff, "cdp_port"):
                        diff_kwargs["cdp_port"] = req_port
                if offline_fallback and _supports_kwarg(backend_diff, "offline_fallback"):
                    diff_kwargs["offline_fallback"] = True
                diff_res = backend_diff(manifest, **diff_kwargs)
                self._send_json(HTTPStatus.OK, {"diff": diff_res})
                return

            if path == "/api/sync":
                manifest = _extract_manifest(payload)
                dry_run = bool(payload.get("dry_run", True))
                prune = bool(payload.get("prune", False))
                keep = _parse_keep_list(payload.get("keep"))
                backend_sync = self.studio_server.backend.sync_manifest
                sync_kwargs: dict[str, Any] = {"dry_run": dry_run, "prune": prune, "keep": keep}
                if "cdp_port" in payload and payload.get("cdp_port") is not None:
                    req_port = _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                    if _supports_kwarg(backend_sync, "cdp_port"):
                        sync_kwargs["cdp_port"] = req_port
                sync_res = backend_sync(manifest, **sync_kwargs)
                self._send_json(HTTPStatus.OK, {"sync": sync_res})
                return

            if path == "/api/rollback":
                raw_snap = payload.get("snapshot_id")
                if raw_snap is not None and not isinstance(raw_snap, str):
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Field 'snapshot_id' must be a string.",
                        code="INVALID_PARAMETER",
                    )
                raw_id = str(raw_snap or "latest").strip() or "latest"
                if raw_id != "latest":
                    validate_safe_identifier(raw_id, label="snapshot_id")
                dry_run = bool(payload.get("dry_run", False))
                backend_rb = self.studio_server.backend.rollback
                rb_kwargs: dict[str, Any] = {"dry_run": dry_run}
                if "cdp_port" in payload and payload.get("cdp_port") is not None:
                    req_port = _validate_cdp_port(payload.get("cdp_port"), self.studio_server.cdp_port)
                    if _supports_kwarg(backend_rb, "cdp_port"):
                        rb_kwargs["cdp_port"] = req_port
                rb_res = backend_rb(raw_id, **rb_kwargs)
                self._send_json(HTTPStatus.OK, {"rollback": rb_res})
                return

            if path == "/api/launch-browser":
                port_raw = payload.get("port")
                port_val = (
                    _validate_cdp_port(port_raw, self.studio_server.cdp_port)
                    if port_raw is not None and port_raw != ""
                    else None
                )
                raw_browser = payload.get("browser")
                if raw_browser is not None and not isinstance(raw_browser, str):
                    raise StudioHTTPError(
                        HTTPStatus.BAD_REQUEST,
                        "Field 'browser' must be a string browser ID.",
                        code="INVALID_PARAMETER",
                    )
                preferred = raw_browser.strip() or None if isinstance(raw_browser, str) else None
                launch_res = self.studio_server.backend.launch_browser(port=port_val, preferred=preferred)
                self._send_json(HTTPStatus.OK, {"launch": launch_res})
                return

            self._send_error_envelope(
                HTTPStatus.NOT_FOUND,
                f"Unknown endpoint: {path}",
                code="NOT_FOUND",
            )
        except StudioHTTPError as exc:
            self._send_json(exc.status, exc.to_payload())
        except Exception as exc:
            status, err_payload = _map_exception_to_envelope(exc)
            self._send_json(status, err_payload)


def create_studio_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    backend: Any = None,
    cdp_port: int = DEFAULT_CDP_PORT,
) -> StudioHTTPServer:
    """Create and bind a hardened loopback-only StudioHTTPServer."""
    bind_host = validate_loopback_bind_host(host)
    static_dir = Path(__file__).resolve().parent / "static"
    studio_backend = backend if backend is not None else DefaultStudioBackend(cdp_port=cdp_port)
    csrf_token = secrets.token_urlsafe(24)
    return StudioHTTPServer(
        (bind_host, int(port)),
        StudioRequestHandler,
        backend=studio_backend,
        static_dir=static_dir,
        csrf_token=csrf_token,
        cdp_port=cdp_port,
    )


def run_studio(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    cdp_port: int = DEFAULT_CDP_PORT,
    open_browser: bool = True,
) -> None:
    """Start the local Web Studio server and optionally open it in a browser."""
    server = create_studio_server(host=host, port=port, cdp_port=cdp_port)
    bound_host, bound_port = server.server_address[:2]
    url_host = f"[{bound_host}]" if ":" in bound_host else bound_host
    url = f"http://{url_host}:{bound_port}/"
    print(f"reddit-curator Web Studio listening at {url} (Ctrl+C to stop)")

    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
