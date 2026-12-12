"""Multi-browser CDP launcher for Fedora/Linux (native RPM binaries and Flatpaks)."""

from __future__ import annotations

import math
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Any

import requests

_NATIVE_BROWSERS: tuple[tuple[str, str], ...] = (
    ("google-chrome", "Google Chrome"),
    ("google-chrome-stable", "Google Chrome Stable"),
    ("chromium", "Chromium"),
    ("chromium-browser", "Chromium Browser"),
    ("brave-browser", "Brave Browser"),
    ("ungoogled-chromium", "Ungoogled Chromium"),
    ("microsoft-edge", "Microsoft Edge"),
    ("microsoft-edge-stable", "Microsoft Edge Stable"),
    ("vivaldi", "Vivaldi"),
    ("vivaldi-stable", "Vivaldi Stable"),
)

_FLATPAK_BROWSERS: tuple[tuple[str, str], ...] = (
    ("com.google.Chrome", "Google Chrome (Flatpak)"),
    ("com.brave.Browser", "Brave Browser (Flatpak)"),
    ("org.chromium.Chromium", "Chromium (Flatpak)"),
    ("io.github.ungoogled_software.ungoogled_chromium", "Ungoogled Chromium (Flatpak)"),
    ("com.microsoft.Edge", "Microsoft Edge (Flatpak)"),
    ("com.vivaldi.Vivaldi", "Vivaldi (Flatpak)"),
)


def _ensure_private_dir(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved.exists() and not resolved.is_dir():
        raise ValueError(
            f"Browser profile path is not a directory: {resolved}. "
            "Specify a writable directory for the isolated CDP profile."
        )
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        os.chmod(resolved, 0o700)
        if resolved.parent.name == "reddit-curator":
            os.chmod(resolved.parent, 0o700)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot create or secure browser profile directory {resolved}: {exc}. "
            "Check directory permissions or specify an alternate user_data_dir."
        ) from exc
    return resolved


def _probe_cdp_ready(cdp_http_url: str, timeout: float = 1.0) -> bool:
    try:
        resp = requests.get(f"{cdp_http_url}/json/version", timeout=timeout)
        if resp.status_code == 200:
            data = resp.json()
            return isinstance(data, dict) and (
                "webSocketDebuggerUrl" in data or "Browser" in data
            )
    except (requests.RequestException, ValueError):
        return False
    return False


def _is_loopback_port_listening(port: int) -> bool:
    """Return True if a TCP listener is already bound on 127.0.0.1:<port>."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True
    except OSError:
        return False


def _diagnose_launch_failure(browser_id: str, port: int, stderr_snippet: str) -> str:
    """Build an actionable recovery hint based on port state and browser stderr."""
    hints: list[str] = []
    lower = stderr_snippet.lower()
    if _is_loopback_port_listening(port):
        alt_port = port + 1 if port < 65535 else 9223
        hints.append(
            f"Port 127.0.0.1:{port} appears to be in use by another non-CDP process; "
            f"retry with --port {alt_port}."
        )
    if "singletonlock" in lower or "existing browser session" in lower or "opening in existing" in lower:
        hints.append(
            "Another browser instance is already using the isolated profile directory; "
            "close it or choose a different --port."
        )
    if "missing x server" in lower or "no display" in lower or "ozone" in lower or "wayland" in lower:
        hints.append(
            "No graphical display server was reachable; run inside a desktop session or use --dry-run offline."
        )
    if "sandbox" in lower or "zygote" in lower:
        hints.append(
            "Browser sandbox initialization failed; verify kernel user namespaces or try a Flatpak browser."
        )
    if not hints:
        hints.append(
            f"Verify '{browser_id}' launches normally and try again, or use --dry-run for offline preview."
        )
    return " ".join(hints)


def _read_bounded_stderr(stderr_file: Any, max_bytes: int = 2048) -> str:
    """Read up to max_bytes of startup stderr from a temporary file safely."""
    try:
        stderr_file.seek(0)
        raw = stderr_file.read(max_bytes)
        if isinstance(raw, bytes):
            return raw.decode("utf-8", errors="replace").strip()
        if isinstance(raw, str):
            return raw.strip()
    except OSError:
        return ""
    return ""


def _terminate_proc(proc: Any) -> None:
    """Terminate a spawned browser process cleanly after startup timeout."""
    try:
        proc.terminate()
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.SubprocessError):
            pass
    except (OSError, subprocess.SubprocessError):
        pass


class BrowserLauncher:
    """Detect and launch Chromium-based browsers with isolated loopback CDP."""

    @classmethod
    def detect_browsers(cls) -> list[dict[str, str]]:
        """Return installed native RPM and Flatpak Chromium-based browsers (deduplicated)."""
        detected: list[dict[str, str]] = []
        seen_real_exes: set[str] = set()

        for binary, label in _NATIVE_BROWSERS:
            exe_path = shutil.which(binary)
            if exe_path:
                dedup_key = os.path.realpath(exe_path) if os.path.exists(exe_path) else exe_path
                if dedup_key in seen_real_exes:
                    continue
                seen_real_exes.add(dedup_key)
                detected.append(
                    {
                        "browser_id": binary,
                        "kind": "native",
                        "executable": exe_path,
                        "name": label,
                    }
                )

        flatpak_bin = shutil.which("flatpak")
        if flatpak_bin:
            for app_id, label in _FLATPAK_BROWSERS:
                try:
                    proc = subprocess.run(
                        [flatpak_bin, "info", app_id],
                        capture_output=True,
                        text=True,
                        timeout=5.0,
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    continue
                if proc.returncode == 0:
                    detected.append(
                        {
                            "browser_id": app_id,
                            "kind": "flatpak",
                            "executable": flatpak_bin,
                            "name": label,
                        }
                    )

        return detected

    @classmethod
    def _select_browser(
        cls,
        browsers: list[dict[str, str]],
        preferred: str | None,
    ) -> dict[str, str]:
        if not browsers:
            raise FileNotFoundError(
                "No supported Chromium/Chrome/Brave browser found (checked native RPM binaries and Flatpak). "
                "Install one on Fedora with 'sudo dnf install chromium' or "
                "'flatpak install flathub com.google.Chrome', or use --dry-run for offline mode."
            )
        if not preferred:
            return browsers[0]

        target = preferred.strip().lower()
        if not target:
            return browsers[0]

        for entry in browsers:
            if entry["browser_id"].lower() == target or entry["name"].lower() == target:
                return entry

        # Support symlink aliases (e.g. requesting google-chrome-stable when google-chrome points to same binary).
        pref_exe = shutil.which(preferred.strip())
        if pref_exe and os.path.exists(pref_exe):
            pref_real = os.path.realpath(pref_exe)
            for entry in browsers:
                if entry.get("kind") == "native":
                    entry_exe = entry.get("executable", "")
                    if entry_exe and os.path.exists(entry_exe) and os.path.realpath(entry_exe) == pref_real:
                        return entry

        available = ", ".join(b["browser_id"] for b in browsers)
        raise FileNotFoundError(
            f"Preferred browser {preferred!r} is not installed. "
            f"Available browsers: {available}. Omit --browser to auto-select."
        )

    @classmethod
    def build_launch_command(
        cls,
        browser: dict[str, str],
        port: int,
        user_data_dir: Path,
        *,
        headless: bool = False,
        start_url: str = "https://www.reddit.com/",
    ) -> list[str]:
        """Construct the argv list for launching either a native binary or Flatpak browser."""
        flags: list[str] = [
            f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-allow-origins=*",
            f"--user-data-dir={user_data_dir}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        if os.environ.get("WAYLAND_DISPLAY"):
            flags.append("--ozone-platform-hint=auto")
        if headless:
            flags.append("--headless=new")
        if start_url:
            flags.append(start_url)

        if browser["kind"] == "flatpak":
            return [
                browser["executable"],
                "run",
                f"--filesystem={user_data_dir}:create",
                browser["browser_id"],
                *flags,
            ]
        return [browser["executable"], *flags]

    @classmethod
    def launch(
        cls,
        port: int = 9222,
        preferred: str | None = None,
        *,
        user_data_dir: Path | None = None,
        headless: bool = False,
        wait_timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Launch or reuse a CDP-enabled browser bound strictly to 127.0.0.1."""
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError(f"Invalid CDP port: {port!r}. Expected an integer between 1 and 65535.")
        if (
            isinstance(wait_timeout, bool)
            or not isinstance(wait_timeout, (int, float))
            or not math.isfinite(wait_timeout)
            or wait_timeout <= 0
        ):
            raise ValueError(f"Invalid wait_timeout: {wait_timeout!r}. Expected a positive number of seconds.")

        raw_profile_dir = (
            Path(user_data_dir)
            if user_data_dir is not None
            else Path.home() / ".config" / "reddit-curator" / "chrome-profile"
        )
        resolved_dir = _ensure_private_dir(raw_profile_dir)
        cdp_http_url = f"http://127.0.0.1:{port}"

        if _probe_cdp_ready(cdp_http_url, timeout=1.0):
            return {
                "launched": False,
                "reused_existing": True,
                "browser_id": "existing",
                "command": [],
                "pid": None,
                "port": port,
                "cdp_http_url": cdp_http_url,
                "user_data_dir": str(resolved_dir),
            }

        browsers = cls.detect_browsers()
        selected = cls._select_browser(browsers, preferred)
        command = cls.build_launch_command(selected, port, resolved_dir, headless=headless)

        with tempfile.TemporaryFile(mode="w+b") as stderr_file:
            try:
                proc = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                raise RuntimeError(
                    f"Failed to start browser {selected['browser_id']} ({selected['executable']}): {exc}. "
                    "Verify the browser installation and execute permissions."
                ) from exc

            deadline = time.monotonic() + max(0.5, float(wait_timeout))
            while time.monotonic() < deadline:
                if _probe_cdp_ready(cdp_http_url, timeout=0.5):
                    return {
                        "launched": True,
                        "reused_existing": False,
                        "browser_id": selected["browser_id"],
                        "command": command,
                        "pid": proc.pid,
                        "port": port,
                        "cdp_http_url": cdp_http_url,
                        "user_data_dir": str(resolved_dir),
                    }
                exit_code = proc.poll()
                if exit_code is not None:
                    stderr_snippet = _read_bounded_stderr(stderr_file)
                    detail = f": {stderr_snippet}" if stderr_snippet else "."
                    hint = _diagnose_launch_failure(selected["browser_id"], port, stderr_snippet)
                    raise RuntimeError(
                        f"Browser {selected['browser_id']} exited with code {exit_code} "
                        f"before CDP became ready{detail} {hint}"
                    )
                time.sleep(0.25)

            _terminate_proc(proc)
            stderr_snippet = _read_bounded_stderr(stderr_file)
            detail = f" (stderr: {stderr_snippet})" if stderr_snippet else ""
            hint = _diagnose_launch_failure(selected["browser_id"], port, stderr_snippet)
            raise TimeoutError(
                f"Browser {selected['browser_id']} did not expose CDP on {cdp_http_url} "
                f"within {wait_timeout}s{detail}. {hint}"
            )
