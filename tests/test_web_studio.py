"""Comprehensive standalone test suite for Slice 4 Local Web Studio."""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from rcurator.studio.server import (
    MAX_UPLOAD_BYTES,
    DefaultStudioBackend,
    StudioHTTPError,
    _validate_cdp_port,
    create_studio_server,
    parse_multipart_upload,
    validate_host_header,
    validate_origin_header,
    validate_workspace_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = REPO_ROOT / "rcurator" / "studio" / "static"


class MockStudioBackend(DefaultStudioBackend):
    """Test backend using real ontology/presets on disk and deterministic stubs for Slices 1-3."""

    def __init__(self) -> None:
        super().__init__(project_root=REPO_ROOT)
        self.uploaded_payloads: list[tuple[str, bytes]] = []
        self.snapshots: list[dict[str, Any]] = [
            {
                "snapshot_id": "snapshot_20261113T120000000000Z_tester",
                "created_at": "2026-11-13T12:00:00Z",
                "username": "tester",
                "subscriptions_count": 14,
                "custom_feeds_count": 1,
                "manifest_name": "Systems Engineering & Infrastructure",
                "path": ".curator_snapshots/snapshot_20261113T120000000000Z_tester.json",
            }
        ]

    def get_status(self, cdp_port: int | None = None) -> dict[str, Any]:
        target_port = _validate_cdp_port(cdp_port, self.cdp_port)
        ontology = self._load_ontology_raw()
        subs = ontology.get("subreddits", {})
        return {
            "ok": True,
            "version": "2.0.0",
            "cdp_port": target_port,
            "cdp_connected": True,
            "authenticated": True,
            "username": "tester",
            "access_token": "MUST_BE_REDACTED",
            "cookies": {"token_v2": "MUST_BE_REDACTED"},
            "ontology_subreddit_count": len(subs),
            "presets_count": len(list(self.presets_dir.glob("*.json"))),
            "browsers": [
                {
                    "browser_id": "com.brave.Browser",
                    "kind": "flatpak",
                    "executable": "/usr/bin/flatpak",
                    "name": "Brave Browser (Flatpak)",
                }
            ],
        }

    def parse_resume_bytes(self, data: bytes, filename: str = "resume.pdf") -> dict[str, Any]:
        self.uploaded_payloads.append((filename, data))
        return {
            "filename": filename,
            "size_bytes": len(data),
            "evidences_count": 2,
            "evidences": [
                {
                    "term": "rust",
                    "raw_term": "Rust",
                    "weight": 3.5,
                    "source_type": "resume",
                    "source_detail": "skills",
                    "signal_kind": "language",
                },
                {
                    "term": "linux",
                    "raw_term": "Linux",
                    "weight": 2.8,
                    "source_type": "resume",
                    "source_detail": "experience",
                    "signal_kind": "ecosystem",
                },
            ],
            "top_terms": [{"term": "rust", "weight": 3.5}, {"term": "linux", "weight": 2.8}],
        }

    def generate(self, payload: dict[str, Any]) -> dict[str, Any]:
        preset = self.get_preset("systems_engineering")
        preset["name"] = payload.get("name") or "Auto-Generated Curation"
        preset["curation_provenance"] = {
            "algorithm": "bm25f_tfidf_bipartite_ppr_velocity_gr_v2",
            "sources_used": ["query"],
            "top_extracted_terms": [{"term": "rust", "weight": 2.2, "sources": ["query"]}],
            "achieved_velocity_distribution_pct": {
                "aesthetic_leisure": 40.0,
                "cognitive_curiosity": 35.0,
                "domain_priming": 25.0,
            },
            "diet_health": self.audit_manifest(preset),
            "explanations": {
                "rust": {
                    "name": "rust",
                    "category": "domain_priming",
                    "tier": "tier1_following",
                    "final_relevance": 0.91,
                    "lexical_score": 0.88,
                    "pagerank_score": 0.82,
                    "signal_density": 0.89,
                    "estimated_daily_posts": 24.0,
                    "impression_share_pct": 6.2,
                    "matched_terms": [{"term": "rust", "contribution": 0.72}],
                    "source_breakdown": {"query": 1.0},
                    "source_artifacts": ["studio_query"],
                    "graph_bridges": ["systems", "compilers"],
                    "routing_reason": "Selected for Tier-1 domain priming.",
                }
            },
        }
        return {"manifest": preset, "evidences_count": 3, "sources_used": ["query"]}

    def mix_presets(
        self,
        weights: dict[str, float],
        target_ratio: tuple[int, int, int] = (40, 35, 25),
        tier1_count: int = 18,
    ) -> dict[str, Any]:
        first = next(iter(weights.keys()))
        manifest = self.get_preset(first)
        manifest["name"] = f"Mixed: {' + '.join(weights.keys())}"
        manifest["tier1_count_echo"] = tier1_count
        return {"manifest": manifest}

    def import_manifest(
        self,
        manifest: dict[str, Any],
        filename: str | None = None,
    ) -> dict[str, Any]:
        return {
            "filename": filename or "custom_manifest.json",
            "manifest": manifest,
            "audit": self.audit_manifest(manifest),
        }

    def audit_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        return {
            "subreddit_count": 18,
            "total_daily_velocity": 320.0,
            "target_distribution_pct": {
                "aesthetic_leisure": 40.0,
                "cognitive_curiosity": 35.0,
                "domain_priming": 25.0,
            },
            "actual_velocity_distribution_pct": {
                "aesthetic_leisure": 40.5,
                "cognitive_curiosity": 34.5,
                "domain_priming": 25.0,
            },
            "pillar_counts": {"aesthetic_leisure": 4, "cognitive_curiosity": 4, "domain_priming": 10},
            "golden_ratio_tvd_drift": 0.005,
            "golden_ratio_fidelity_score": 99.5,
            "shannon_domain_entropy_norm": 0.91,
            "gini_velocity_concentration": 0.28,
            "max_subreddit_dominance_pct": 14.2,
            "dominant_subreddit": "unixporn",
            "mean_signal_density": 0.86,
            "composite_health_score": 94.0,
            "unrecognized_subreddits": [],
            "recommendations": [],
            "per_subreddit_shares": [
                {
                    "name": "unixporn",
                    "category": "aesthetic_leisure",
                    "estimated_daily_posts": 95.0,
                    "impression_share_pct": 14.2,
                    "signal_density": 0.86,
                }
            ],
        }

    def audit_live(self, target_ratio: tuple[int, int, int] = (40, 35, 25)) -> dict[str, Any]:
        return self.audit_manifest({})

    def compute_diff(
        self,
        manifest: dict[str, Any],
        prune: bool = False,
        keep: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "to_subscribe": ["ebpf", "kernel"],
            "already_subscribed": ["unixporn", "Fedora"],
            "to_unsubscribe": ["funny"] if prune and "funny" not in (keep or []) else [],
            "unmanaged_kept": ["funny"] if not prune else [],
            "custom_feeds": {
                "systems_core": {
                    "action": "create",
                    "added_subreddits": ["ebpf", "kernel"],
                    "removed_subreddits": [],
                    "final_subreddits": ["ebpf", "kernel"],
                }
            },
            "has_changes": True,
        }

    def sync_manifest(
        self,
        manifest: dict[str, Any],
        dry_run: bool = True,
        prune: bool = False,
        keep: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "dry_run": dry_run,
            "username": "tester",
            "snapshot_id": None if dry_run else self.snapshots[0]["snapshot_id"],
            "subscriptions": {
                "dry_run": dry_run,
                "already_subscribed": ["unixporn"],
                "subscribed": ["ebpf"],
                "unsubscribed": [],
                "kept_unmanaged": [],
                "failed": [],
            },
            "custom_feeds": {
                "systems_core": {
                    "status": "dry_run" if dry_run else "success",
                    "http_code": 200,
                    "endpoint": "/api/multi/user/tester/m/systems_core",
                    "path": "/user/tester/m/systems_core",
                    "subreddits": ["ebpf"],
                    "error": None,
                }
            },
            "following_feed": None if dry_run else {"success": True, "method_used": "url_and_shadow_dom"},
        }

    def list_snapshots(self) -> list[dict[str, Any]]:
        return list(self.snapshots)

    def rollback(self, snapshot_id: str, dry_run: bool = False) -> dict[str, Any]:
        return {
            "snapshot_id": snapshot_id,
            "username": "tester",
            "dry_run": dry_run,
            "restored_subscriptions": ["unixporn"],
            "removed_subscriptions": [],
            "restored_custom_feeds": {},
            "deleted_custom_feeds": [],
            "success": True,
        }

    def launch_browser(self, port: int | None = None, preferred: str | None = None) -> dict[str, Any]:
        target_port = _validate_cdp_port(port, self.cdp_port)
        if preferred == "missing-browser":
            raise StudioHTTPError(404, "Browser not found: missing-browser")
        return {
            "launched": True,
            "reused_existing": False,
            "browser_id": preferred or "com.brave.Browser",
            "command": ["flatpak", "run", "com.brave.Browser", f"--remote-debugging-port={target_port}"],
            "pid": 4242,
            "port": target_port,
            "cdp_http_url": f"http://127.0.0.1:{target_port}",
            "user_data_dir": "/home/tester/.config/reddit-curator/chrome-profile",
        }


class TestWebStudioServer(unittest.TestCase):
    """Tests for all 14 REST routes, security hardening, and frontend XSS safety."""

    server: Any
    thread: threading.Thread
    backend: MockStudioBackend
    port: int
    csrf_token: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.backend = MockStudioBackend()
        cls.server = create_studio_server(host="127.0.0.1", port=0, backend=cls.backend)
        cls.port = cls.server.server_port
        cls.csrf_token = cls.server.csrf_token
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        req_headers = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, data

    def _post_json(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        csrf: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        headers = {
            "Content-Type": "application/json",
            "X-Curator-Token": self.csrf_token if csrf is None else csrf,
        }
        if extra_headers:
            headers.update(extra_headers)
        raw = json.dumps(payload).encode("utf-8")
        status, _, data = self._request("POST", path, body=raw, headers=headers)
        return status, json.loads(data.decode("utf-8"))

    # --- Bind & Security Hardening Tests ---

    def test_refuses_non_loopback_bind(self) -> None:
        for bad_host in ("0.0.0.0", "192.168.1.10", "example.com"):
            with self.assertRaises(ValueError):
                create_studio_server(host=bad_host, port=0, backend=self.backend)

    def test_forged_host_header_rejected(self) -> None:
        for bad_host in ("evil.com", "evil.com:8420", "127.0.0.1.evil.com", "192.168.1.2:8420"):
            status, _, _ = self._request("GET", "/api/status", headers={"Host": bad_host})
            self.assertEqual(status, 403, f"Expected 403 for Host={bad_host!r}")

    def test_forged_origin_header_rejected_on_post(self) -> None:
        for bad_origin in ("http://evil.com", "https://attacker.local:8420", "null"):
            status, body = self._post_json(
                "/api/audit",
                {"live": True},
                extra_headers={"Origin": bad_origin},
            )
            self.assertEqual(status, 403, f"Expected 403 for Origin={bad_origin!r}")
            self.assertIn("error", body)

    def test_csrf_missing_or_invalid_rejected(self) -> None:
        raw = json.dumps({"live": True}).encode("utf-8")
        status_missing, _, _ = self._request(
            "POST",
            "/api/audit",
            body=raw,
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(status_missing, 403)

        status_bad, _ = self._post_json("/api/audit", {"live": True}, csrf="wrong-token")
        self.assertEqual(status_bad, 403)

    def test_static_and_preset_path_traversal_blocked(self) -> None:
        # Use raw socket so client does not collapse '..' before sending
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            req = (
                f"GET /static/../server.py HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)
            resp_raw = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertTrue(resp_raw.startswith("HTTP/1.1 403"), resp_raw.splitlines()[0])

        status_enc, _, _ = self._request("GET", "/static/%2e%2e/server.py")
        self.assertEqual(status_enc, 403)

        status_preset, _, _ = self._request("GET", "/api/presets/..%2f..%2fREADME")
        self.assertIn(status_preset, (400, 403))

        status_rb, _ = self._post_json("/api/rollback", {"snapshot_id": "../secret"})
        self.assertIn(status_rb, (400, 403))

    def test_oversized_resume_upload_returns_413(self) -> None:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            req = (
                f"POST /api/upload-resume HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-Curator-Token: {self.csrf_token}\r\n"
                f"Content-Type: application/pdf\r\n"
                f"X-Filename: huge.pdf\r\n"
                f"Content-Length: {MAX_UPLOAD_BYTES + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)
            resp_raw = sock.recv(4096).decode("utf-8", errors="replace")
        self.assertTrue(resp_raw.startswith("HTTP/1.1 413"), resp_raw.splitlines()[0])

    def test_sensitive_workspace_paths_blocked_and_tmp_allowed(self) -> None:
        home = Path.home()
        blocked_paths = [
            "/etc",
            "/proc",
            "/root",
            "/var",
            "/usr",
            str(home / ".ssh"),
            str(home / ".gnupg"),
            str(home / ".config" / "google-chrome"),
            str(home / ".config" / "reddit-curator"),
        ]
        for p in blocked_paths:
            status, body = self._post_json("/api/generate", {"workspace_path": p, "query": "rust"})
            self.assertEqual(status, 403, f"Expected 403 for workspace_path={p!r}, got {status}: {body}")

        with tempfile.TemporaryDirectory(dir="/tmp") as tmpdir:
            status_ok, body_ok = self._post_json(
                "/api/generate",
                {"workspace_path": tmpdir, "query": "rust"},
            )
            self.assertEqual(status_ok, 200, body_ok)
            self.assertIn("manifest", body_ok)

    # --- All 14 REST & Static Routes ---

    def test_static_root_and_assets(self) -> None:
        status, headers, data = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        html = data.decode("utf-8")
        self.assertIn("/static/styles.css", html)
        self.assertIn("/static/app.js", html)

        status_css, headers_css, _ = self._request("GET", "/static/styles.css")
        self.assertEqual(status_css, 200)
        self.assertIn("text/css", headers_css.get("content-type", ""))

        status_js, headers_js, _ = self._request("GET", "/static/app.js")
        self.assertEqual(status_js, 200)
        self.assertIn("javascript", headers_js.get("content-type", ""))

    def test_status_redacts_secrets_and_reports_real_counts(self) -> None:
        status, _, raw = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["csrf_token"], self.csrf_token)
        self.assertEqual(data["ontology_subreddit_count"], 292)
        self.assertEqual(data["presets_count"], 17)
        self.assertNotIn("access_token", data)
        self.assertNotIn("cookies", data)

    def test_presets_list_and_detail(self) -> None:
        status, _, raw = self._request("GET", "/api/presets")
        self.assertEqual(status, 200)
        parsed = json.loads(raw.decode("utf-8"))
        presets = parsed["presets"]
        builtin = [p for p in presets if p.get("source") == "builtin"]
        custom = [p for p in presets if p.get("source") == "custom"]
        self.assertEqual(len(builtin), 17)
        self.assertEqual(len(custom), 7)
        self.assertEqual(parsed["builtin_count"], 17)
        self.assertEqual(parsed["custom_count"], 7)

        status_one, _, raw_one = self._request("GET", "/api/presets/systems_engineering")
        self.assertEqual(status_one, 200)
        detail = json.loads(raw_one.decode("utf-8"))
        self.assertEqual(detail["name"], "Systems Engineering & Infrastructure")
        self.assertEqual(detail["source"], "builtin")
        self.assertGreaterEqual(len(detail["domain_priming_subreddits"]), 10)

        status_missing, _, _ = self._request("GET", "/api/presets/nonexistent_preset_xyz")
        self.assertEqual(status_missing, 404)

    def test_upload_resume_raw_and_multipart_in_memory(self) -> None:
        sample_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n"
        status_raw, _, data_raw = self._request(
            "POST",
            "/api/upload-resume",
            body=sample_pdf,
            headers={
                "Content-Type": "application/pdf",
                "X-Filename": "my_cv.pdf",
                "X-Curator-Token": self.csrf_token,
            },
        )
        self.assertEqual(status_raw, 200)
        parsed_raw = json.loads(data_raw.decode("utf-8"))
        self.assertEqual(parsed_raw["filename"], "my_cv.pdf")
        self.assertEqual(parsed_raw["size_bytes"], len(sample_pdf))

        boundary = "----StudioTestBoundary123"
        mp_body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="resume.txt"\r\n'
            f"Content-Type: text/plain\r\n\r\n"
            f"Skills: Rust, Linux, eBPF, PostgreSQL\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        status_mp, _, data_mp = self._request(
            "POST",
            "/api/upload-resume",
            body=mp_body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "X-Curator-Token": self.csrf_token,
            },
        )
        self.assertEqual(status_mp, 200)
        parsed_mp = json.loads(data_mp.decode("utf-8"))
        self.assertEqual(parsed_mp["filename"], "resume.txt")
        self.assertEqual(parsed_mp["evidences_count"], 2)

    def test_generate_mix_audit_diff_sync_snapshots_rollback_launch(self) -> None:
        st_gen, gen_res = self._post_json(
            "/api/generate",
            {"query": "rust linux ebpf", "target_ratio": [40, 35, 25], "tier1_count": 18},
        )
        self.assertEqual(st_gen, 200)
        manifest = gen_res["manifest"]

        st_mix, mix_res = self._post_json(
            "/api/mix",
            {"weights": {"systems_engineering": 0.6, "rust_and_compilers": 0.4}},
        )
        self.assertEqual(st_mix, 200)
        self.assertIn("manifest", mix_res)

        st_imp, imp_res = self._post_json(
            "/api/import-manifest",
            {"manifest": manifest, "filename": "my_custom.json"},
        )
        self.assertEqual(st_imp, 200)
        self.assertEqual(imp_res["filename"], "my_custom.json")
        self.assertEqual(imp_res["manifest"]["name"], manifest["name"])
        self.assertGreater(imp_res["audit"]["composite_health_score"], 0)

        st_imp_bad, _ = self._post_json("/api/import-manifest", {"foo": "bar"})
        self.assertEqual(st_imp_bad, 400)

        st_audit, audit_res = self._post_json("/api/audit", {"manifest": manifest})
        self.assertEqual(st_audit, 200)
        self.assertGreater(audit_res["audit"]["composite_health_score"], 0)

        st_diff, diff_res = self._post_json("/api/diff", {"manifest": manifest, "prune": False})
        self.assertEqual(st_diff, 200)
        self.assertTrue(diff_res["diff"]["has_changes"])

        st_sync, sync_res = self._post_json("/api/sync", {"manifest": manifest, "dry_run": True})
        self.assertEqual(st_sync, 200)
        self.assertTrue(sync_res["sync"]["dry_run"])

        st_snaps, _, raw_snaps = self._request("GET", "/api/snapshots")
        self.assertEqual(st_snaps, 200)
        snaps = json.loads(raw_snaps.decode("utf-8"))["snapshots"]
        self.assertEqual(len(snaps), 1)

        st_rb, rb_res = self._post_json("/api/rollback", {"snapshot_id": "latest", "dry_run": True})
        self.assertEqual(st_rb, 200)
        self.assertTrue(rb_res["rollback"]["success"])

        st_launch, launch_res = self._post_json("/api/launch-browser", {"port": 9222, "browser": "com.brave.Browser"})
        self.assertEqual(st_launch, 200)
        self.assertTrue(launch_res["launch"]["launched"])
        self.assertEqual(launch_res["launch"]["browser_id"], "com.brave.Browser")

    def test_cdp_port_validation_and_browser_errors(self) -> None:
        st_ok, _, raw_ok = self._request("GET", "/api/status?cdp_port=9333")
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(raw_ok.decode("utf-8"))["cdp_port"], 9333)

        for bad_q in ("80", "70000", "abc"):
            st_bad, _, _ = self._request("GET", f"/api/status?cdp_port={bad_q}")
            self.assertEqual(st_bad, 400, f"Expected 400 for cdp_port={bad_q!r}")

        for bad_port in (80, 70000, "not-a-port", True):
            st_lbad, _ = self._post_json("/api/launch-browser", {"port": bad_port})
            self.assertEqual(st_lbad, 400, f"Expected 400 for launch port={bad_port!r}")

        st_missing, _ = self._post_json("/api/launch-browser", {"port": 9222, "browser": "missing-browser"})
        self.assertEqual(st_missing, 404)

    # --- Frontend XSS & Offline Safety Tests ---

    def test_frontend_zero_xss_and_zero_external_cdns(self) -> None:
        app_js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
        index_html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        styles_css = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")

        for unsafe_sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function("):
            self.assertNotIn(unsafe_sink, app_js, f"Unsafe DOM sink {unsafe_sink!r} found in app.js")

        self.assertIsNone(re.search(r"\bstyle\s*:", app_js), "Inline style object key found in app.js; violates style-src 'self'")
        self.assertNotIn('setAttribute("style"', app_js)
        self.assertNotIn("setAttribute('style'", app_js)
        self.assertIn("b.browser_id", app_js)
        self.assertIn("btn-import-manifest", index_html)
        self.assertIn("import-manifest-input", index_html)
        self.assertIn("/api/import-manifest", app_js)
        self.assertIn('class="mode-easy"', index_html)
        self.assertIn("btn-mode-easy", index_html)
        self.assertIn("btn-mode-advanced", index_html)
        self.assertIn("view-easy", index_html)
        self.assertIn("easy-btn-launch", index_html)
        self.assertIn("easy-btn-apply", index_html)
        self.assertIn("easy-btn-import-json", index_html)
        self.assertIn("easy-btn-about", index_html)
        self.assertIn("easy-preset-preview", index_html)
        self.assertIn("easy-btn-preview", index_html)
        self.assertIn("btn-about", index_html)
        self.assertIn("view-about", index_html)
        self.assertIn("btn-about-close", index_html)
        self.assertIn('role="tabpanel"', index_html)
        self.assertIn("setUiMode", app_js)
        self.assertIn("openAboutView", app_js)
        self.assertIn("closeAboutView", app_js)
        self.assertIn("isSafeHttpsUrl", app_js)
        self.assertIn("renderEasyPresetPreview", app_js)
        self.assertIn("handleEasyPreview", app_js)
        self.assertIn("/api/about", app_js)
        self.assertIn(":focus-visible", styles_css)
        self.assertIn("body.about-open #view-about", styles_css)

        for asset_name, text in (("index.html", index_html), ("styles.css", styles_css), ("app.js", app_js)):
            scrubbed = text.replace("http://www.w3.org/2000/svg", "")
            self.assertIsNone(
                re.search(r"https?://", scrubbed, flags=re.IGNORECASE),
                f"External URL found in {asset_name}; studio must be 100% offline-capable",
            )

    def test_about_endpoint_and_philosophy_citations(self) -> None:
        st_about, _, raw_about = self._request("GET", "/api/about")
        self.assertEqual(st_about, 200)
        about = json.loads(raw_about.decode("utf-8"))
        self.assertIn("Reverse Passive Marketing", about.get("title", ""))
        self.assertGreaterEqual(len(about.get("global_statistics", [])), 4)
        self.assertEqual(len(about.get("pillars", [])), 3)
        self.assertEqual(about.get("ontology_subreddit_count"), 292)
        self.assertEqual(about.get("presets_count"), 17)

        refs = about.get("references", [])
        self.assertEqual(len(refs), 17)
        themes = {r.get("theme") for r in refs}
        self.assertEqual(
            themes,
            {
                "global_scale",
                "passive_marketing",
                "third_person_effect",
                "priming_availability",
                "controlled_engagement",
                "context_interleaving",
            },
        )
        serialized = json.dumps(about)
        self.assertIn("Tversky, A., & Kahneman, D.", serialized)
        self.assertIn("von Lindern, E.", serialized)
        self.assertIn("Mobile Media & Communication", serialized)
        self.assertIn("Media Psychology", serialized)
        self.assertIn("Journal of Technology in Behavioral Science", serialized)
        self.assertIn("Motivation Science", serialized)
        self.assertNotIn("19h 18m", serialized)
        for expected_doi in (
            "10.1037/h0025848",
            "10.1086/209496",
            "10.1016/0010-0285(73)90033-9",
            "10.1177/20501579211028647",
            "10.1080/15213269.2019.1688171",
            "10.1007/s41347-020-00189-w",
            "10.1111/j.1467-9280.2008.02127.x",
        ):
            self.assertIn(expected_doi, serialized)

        # Ensure philosophy.json uses zero _SECRET_KEYS as dictionary keys
        raw_phil = json.loads((REPO_ROOT / "curator_data" / "philosophy.json").read_text(encoding="utf-8"))
        forbidden_keys = {"access_token", "cookies", "cookie", "token_v2", "oauth_token"}

        def _walk_keys(obj: Any) -> None:
            if isinstance(obj, dict):
                for k, v in obj.items():
                    self.assertNotIn(str(k).lower(), forbidden_keys)
                    _walk_keys(v)
            elif isinstance(obj, list):
                for item in obj:
                    _walk_keys(item)

        _walk_keys(raw_phil)

        # Missing philosophy.json falls back cleanly without crashing
        with tempfile.TemporaryDirectory() as tmpdir:
            fallback_backend = DefaultStudioBackend(
                project_root=REPO_ROOT,
                philosophy_path=Path(tmpdir) / "missing_philosophy.json",
            )
            fallback_about = fallback_backend.get_about()
            self.assertIn("motto", fallback_about)
            self.assertEqual(fallback_about["references"], [])

    def test_default_backend_offline_dry_run_sync_fallback(self) -> None:
        from rcurator.cdp_client import CDPError

        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        manifest = real_backend.get_preset("systems_engineering")
        with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
            dry_res = real_backend.sync_manifest(manifest, dry_run=True, cdp_port=9222)
        self.assertTrue(dry_res["dry_run"])
        self.assertEqual(dry_res["mode"], "offline_dry_run")
        self.assertFalse(dry_res["cdp_reachable"])
        self.assertGreater(len(dry_res["subscriptions"]["subscribed"]), 0)
        self.assertIsInstance(dry_res["custom_feeds"], dict)
        self.assertIsNone(dry_res["following_feed"])
        self.assertGreater(dry_res["analytics"]["composite_health_score"], 0)

        with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
            with self.assertRaises(CDPError):
                real_backend.sync_manifest(manifest, dry_run=False, cdp_port=9222)

    def test_default_studio_backend_reads_real_ontology_and_presets_and_passive_cdp(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)

        class _FakeResp:
            status = 200

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps([{"type": "page", "url": "https://example.com/", "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}]).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=_FakeResp()):
            status = real_backend.get_status(cdp_port=9222)
        self.assertTrue(status["ok"])
        self.assertTrue(status["cdp_connected"])
        self.assertFalse(status["authenticated"])
        self.assertEqual(status["ontology_subreddit_count"], 292)
        self.assertEqual(status["presets_count"], 17)
        self.assertEqual(status["custom_presets_count"], 7)
        self.assertEqual(status["total_presets_count"], 24)
        presets = real_backend.list_presets()
        self.assertEqual(len(presets), 24)
        self.assertEqual(len(real_backend.list_presets(source="builtin")), 17)
        self.assertEqual(len(real_backend.list_presets(source="custom")), 7)
        loaded = real_backend.get_preset("linux_ricing_opensource")
        self.assertEqual(loaded["preset_id"], "linux_ricing_opensource")
        self.assertEqual(loaded["source"], "builtin")
        self.assertIn("anchor_subreddits", loaded)

        example_raw = json.loads((REPO_ROOT / "manifest.example.json").read_text(encoding="utf-8"))
        imported_example = real_backend.import_manifest(example_raw, filename="../manifest.example.json")
        self.assertEqual(imported_example["filename"], "manifest.example.json")
        self.assertIn("domain_priming_subreddits", imported_example["manifest"])
        self.assertGreater(imported_example["audit"]["composite_health_score"], 0)

        legacy_v1_raw = {
            "version": "1.0.0",
            "name": "Legacy v1 Fixture",
            "metadata": {
                "cognitive_distribution": {
                    "aesthetic_leisure_target_pct": 40,
                    "cognitive_curiosity_target_pct": 35,
                    "domain_priming_target_pct": 25,
                }
            },
            "anchor_subreddits": [
                {"name": "unixporn", "category": "aesthetic_leisure"},
                {"name": "askscience", "category": "cognitive_curiosity"},
            ],
            "tier1_systems_subreddits": [
                {"name": "rust", "category": "high_signal_systems_priming"},
            ],
            "custom_feeds": [
                {
                    "feed_name": "systems_focus",
                    "display_name": "Systems Focus",
                    "subreddits": ["rust", "linux"],
                }
            ],
        }
        imported = real_backend.import_manifest(legacy_v1_raw, filename="../legacy_v1.json")
        self.assertEqual(imported["filename"], "legacy_v1.json")
        self.assertIn("domain_priming_subreddits", imported["manifest"])
        self.assertGreater(imported["audit"]["composite_health_score"], 0)
        with self.assertRaises(StudioHTTPError):
            real_backend.import_manifest({"name": "empty"})


class TestWebStudioHardeningAndBackend(unittest.TestCase):
    """Unmocked DefaultStudioBackend and HTTP hardening tests for Slice 3."""

    def _start_server(self, backend: Any, host: str = "127.0.0.1") -> tuple[Any, threading.Thread]:
        server = create_studio_server(host=host, port=0, backend=backend)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def _http_json(
        self,
        port: int,
        method: str,
        path: str,
        csrf: str,
        *,
        raw_body: bytes | None = None,
        headers: dict[str, str] | None = None,
        host: str = "127.0.0.1",
    ) -> tuple[int, dict[str, Any]]:
        conn = http.client.HTTPConnection(host, port, timeout=5)
        req_headers = {
            "Host": f"[{host}]:{port}" if ":" in host else f"{host}:{port}",
            "X-Curator-Token": csrf,
            "Content-Type": "application/json",
        }
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=raw_body, headers=req_headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_http_exception_mapping_no_tracebacks(self) -> None:
        from rcurator.cdp_client import CDPError

        with tempfile.TemporaryDirectory() as tmpdir:
            real_backend = DefaultStudioBackend(project_root=REPO_ROOT, snapshots_dir=Path(tmpdir))
            server, _ = self._start_server(real_backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                # ValueError -> 400 (invalid GitHub username in /api/generate)
                st_val, body_val = self._http_json(
                    port,
                    "POST",
                    "/api/generate",
                    csrf,
                    raw_body=json.dumps({"github_username": "invalid user name!"}).encode("utf-8"),
                )
                self.assertEqual(st_val, 400)
                self.assertIn("Invalid GitHub username", body_val["error"])
                self.assertNotIn("Traceback", body_val["error"])

                # FileNotFoundError -> 404 (missing snapshot in /api/rollback)
                with patch(
                    "rcurator.cdp_client.acquire_reddit_session",
                    return_value=type("Sess", (), {"access_token": "t", "username": "u", "ws_url": "ws://127.0.0.1:9222/1"})(),
                ):
                    st_fnf, body_fnf = self._http_json(
                        port,
                        "POST",
                        "/api/rollback",
                        csrf,
                        raw_body=json.dumps({"snapshot_id": "nonexistent_snap_123"}).encode("utf-8"),
                    )
                self.assertEqual(st_fnf, 404)
                self.assertNotIn("Traceback", body_fnf["error"])

                # CDPError -> 503 with actionable browser/login guidance
                with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP port closed")):
                    st_cdp, body_cdp = self._http_json(
                        port,
                        "POST",
                        "/api/sync",
                        csrf,
                        raw_body=json.dumps(
                            {"manifest": {"anchor_subreddits": ["unixporn"]}, "dry_run": False}
                        ).encode("utf-8"),
                    )
                self.assertEqual(st_cdp, 503)
                self.assertIn("logged into", body_cdp["error"].lower())
                self.assertNotIn("Traceback", body_cdp["error"])

                # ConnectionError -> 503 with actionable guidance
                with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=ConnectionRefusedError("refused")):
                    st_conn, body_conn = self._http_json(
                        port,
                        "POST",
                        "/api/diff",
                        csrf,
                        raw_body=json.dumps({"manifest": {"anchor_subreddits": ["unixporn"]}}).encode("utf-8"),
                    )
                self.assertEqual(st_conn, 503)
                self.assertIn("launch", body_conn["error"].lower())
                self.assertNotIn("Traceback", body_conn["error"])

                # TimeoutError -> 504
                with patch("rcurator.browser.BrowserLauncher.launch", side_effect=TimeoutError("Timed out waiting for CDP")):
                    st_to, body_to = self._http_json(
                        port,
                        "POST",
                        "/api/launch-browser",
                        csrf,
                        raw_body=json.dumps({"port": 9222}).encode("utf-8"),
                    )
                self.assertEqual(st_to, 504)
                self.assertIn("Timed out", body_to["error"])
                self.assertNotIn("Traceback", body_to["error"])

                # RuntimeError -> 503
                with patch("rcurator.browser.BrowserLauncher.launch", side_effect=RuntimeError("Browser crashed")):
                    st_rt, body_rt = self._http_json(
                        port,
                        "POST",
                        "/api/launch-browser",
                        csrf,
                        raw_body=json.dumps({"port": 9222}).encode("utf-8"),
                    )
                self.assertEqual(st_rt, 503)
                self.assertIn("Browser crashed", body_rt["error"])
                self.assertNotIn("Traceback", body_rt["error"])
            finally:
                server.shutdown()
                server.server_close()

    def test_malformed_json_400_and_missing_content_length_411(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            # Malformed JSON -> 400
            st_bad, body_bad = self._http_json(port, "POST", "/api/audit", csrf, raw_body=b"{not-valid-json")
            self.assertEqual(st_bad, 400)
            self.assertIn("Invalid JSON", body_bad["error"])

            # Non-object JSON -> 400
            st_arr, body_arr = self._http_json(port, "POST", "/api/audit", csrf, raw_body=b"[1, 2, 3]")
            self.assertEqual(st_arr, 400)
            self.assertIn("must be an object", body_arr["error"])

            # Chunked POST without Content-Length -> 411
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                req = (
                    f"POST /api/audit HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"X-Curator-Token: {csrf}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Connection: close\r\n\r\n"
                    f"2\r\n{{}}\r\n0\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                resp_chunked = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertTrue(resp_chunked.startswith("HTTP/1.1 411"), resp_chunked.splitlines()[0])

            # POST completely missing Content-Length -> 411
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                req = (
                    f"POST /api/audit HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"X-Curator-Token: {csrf}\r\n"
                    f"Content-Type: application/json\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                resp_missing_len = sock.recv(4096).decode("utf-8", errors="replace")
            self.assertTrue(resp_missing_len.startswith("HTTP/1.1 411"), resp_missing_len.splitlines()[0])
        finally:
            server.shutdown()
            server.server_close()

    def test_ipv6_loopback_host_origin_and_server_bind(self) -> None:
        self.assertTrue(validate_host_header("[::1]"))
        self.assertTrue(validate_host_header("[::1]:8420"))
        self.assertFalse(validate_host_header("[::2]:8420"))
        self.assertFalse(validate_host_header("[::1]:99999"))
        self.assertTrue(validate_origin_header("http://[::1]:8420"))
        self.assertTrue(validate_origin_header("https://[::1]"))
        self.assertFalse(validate_origin_header("http://[::2]:8420"))

        if not socket.has_ipv6:
            return
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        try:
            server, _ = self._start_server(real_backend, host="::1")
        except OSError:
            return
        try:
            port = server.server_port
            csrf = server.csrf_token
            conn = http.client.HTTPConnection("::1", port, timeout=5)
            conn.request("GET", "/api/status", headers={"Host": f"[::1]:{port}"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            status_data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(status_data["host"], "::1")
            conn.close()

            st_post, post_data = self._http_json(
                port,
                "POST",
                "/api/audit",
                csrf,
                raw_body=json.dumps({"manifest": {"anchor_subreddits": ["unixporn"]}}).encode("utf-8"),
                headers={"Origin": f"http://[::1]:{port}"},
                host="::1",
            )
            self.assertEqual(st_post, 200)
            self.assertIn("audit", post_data)
        finally:
            server.shutdown()
            server.server_close()

    def test_var_home_silverblue_workspace_validation(self) -> None:
        fake_home = Path("/var/home/silverblue_user")
        fake_ws = fake_home / "projects" / "app"
        fake_symlink_home_ws = Path("/home/silverblue_user/projects/app")
        fake_evil_link = fake_home / "projects" / "evil_var_log"
        orig_resolve = Path.resolve
        orig_exists = Path.exists
        orig_is_dir = Path.is_dir

        def _patched_resolve(self_path: Path, strict: bool = False) -> Path:
            if self_path in (fake_home, fake_ws, fake_symlink_home_ws):
                return fake_ws if self_path != fake_home else fake_home
            if self_path == fake_evil_link:
                return Path("/var/log")
            return orig_resolve(self_path, strict=strict)

        def _patched_exists(self_path: Path) -> bool:
            if self_path in (fake_home, fake_ws):
                return True
            return orig_exists(self_path)

        def _patched_is_dir(self_path: Path) -> bool:
            if self_path in (fake_home, fake_ws):
                return True
            return orig_is_dir(self_path)

        with (
            patch.dict(os.environ, {"HOME": str(fake_home)}),
            patch.object(Path, "home", return_value=fake_home),
            patch.object(Path, "resolve", _patched_resolve),
            patch.object(Path, "exists", _patched_exists),
            patch.object(Path, "is_dir", _patched_is_dir),
        ):
            resolved = validate_workspace_path(str(fake_ws))
            self.assertEqual(resolved, fake_ws)

            for blocked in (
                "/var/log",
                "/var/lib",
                "/var",
                "/etc",
                str(fake_home / ".ssh"),
                str(fake_home / ".config" / "reddit-curator"),
                str(fake_evil_link),
            ):
                with self.assertRaises(StudioHTTPError, msg=f"Should block {blocked!r}") as ctx:
                    validate_workspace_path(blocked)
                self.assertEqual(ctx.exception.status, 403)

    def test_multipart_rfc5987_and_unquoted_filenames(self) -> None:
        boundary = "----BoundaryRFC5987"
        mp_rfc5987 = (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"file\"; filename=\"fallback.pdf\"; "
            f"filename*=UTF-8''r%C3%A9sum%C3%A9%202026.pdf\r\n"
            f"Content-Type: application/pdf\r\n\r\n"
            f"%PDF-1.4\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        fname_ext, data_ext = parse_multipart_upload(f"multipart/form-data; boundary={boundary}", mp_rfc5987)
        self.assertEqual(fname_ext, "résumé 2026.pdf")
        self.assertEqual(data_ext, b"%PDF-1.4")

        mp_unquoted = (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=file; filename=plain_cv.txt\r\n"
            f"Content-Type: text/plain\r\n\r\n"
            f"Rust Linux eBPF\r\n"
            f"--{boundary}--\r\n"
        ).encode("utf-8")
        fname_unq, data_unq = parse_multipart_upload(f"multipart/form-data; boundary={boundary}", mp_unquoted)
        self.assertEqual(fname_unq, "plain_cv.txt")
        self.assertEqual(data_unq, b"Rust Linux eBPF")

    def test_mix_presets_passes_tier1_count_and_validates(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            st10, res10 = self._http_json(
                port,
                "POST",
                "/api/mix",
                csrf,
                raw_body=json.dumps(
                    {"weights": {"systems_engineering": 0.6, "rust_and_compilers": 0.4}, "tier1_count": 10}
                ).encode("utf-8"),
            )
            self.assertEqual(st10, 200)
            m10 = res10["manifest"]
            t1_10 = len(m10["anchor_subreddits"]) + len(m10["domain_priming_subreddits"])
            self.assertEqual(t1_10, 10)

            st20, res20 = self._http_json(
                port,
                "POST",
                "/api/mix",
                csrf,
                raw_body=json.dumps(
                    {"weights": {"systems_engineering": 0.6, "rust_and_compilers": 0.4}, "tier1_count": 20}
                ).encode("utf-8"),
            )
            self.assertEqual(st20, 200)
            m20 = res20["manifest"]
            t1_20 = len(m20["anchor_subreddits"]) + len(m20["domain_priming_subreddits"])
            self.assertEqual(t1_20, 20)

            st_bad, _ = self._http_json(
                port,
                "POST",
                "/api/mix",
                csrf,
                raw_body=json.dumps({"weights": {"systems_engineering": 1.0}, "tier1_count": True}).encode("utf-8"),
            )
            self.assertEqual(st_bad, 400)
        finally:
            server.shutdown()
            server.server_close()

    def test_generate_surfaces_warning_when_github_yields_zero_signals(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        with patch("rcurator.sources.github.GitHubMiner.mine", return_value=[]):
            res = real_backend.generate({"github_username": "emptyuser", "query": "rust"})
        self.assertIn("warnings", res)
        self.assertGreaterEqual(len(res["warnings"]), 1)
        self.assertIn("emptyuser", res["warnings"][0])

    def test_sync_manifest_normalizes_r_prefixes_and_reports_partial_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            real_backend = DefaultStudioBackend(project_root=REPO_ROOT, snapshots_dir=Path(tmpdir))
            manifest_with_r = {
                "name": "R-Prefixed Test",
                "feed_mode": "following",
                "anchor_subreddits": ["r/unixporn", {"name": "/r/Fedora/"}],
                "tier1_systems_subreddits": [{"name": "r/rust", "category": "high_signal_systems_priming"}],
                "custom_feeds": [{"feed_name": "kernel_focus", "subreddits": ["r/kernel", "/r/ebpf"]}],
            }

            class _FakeAPI:
                def __init__(self, token: str, username: str) -> None:
                    self.desired_seen: list[str] = []
                    self.feeds_seen: list[dict[str, Any]] = []

                def fetch_all_subscriptions(self) -> dict[str, Any]:
                    return {}

                def fetch_custom_feeds(self) -> list[dict[str, Any]]:
                    return []

                def sync_subscriptions(
                    self, desired: list[str], dry_run: bool = False, prune: bool = False, keep: set[str] | None = None
                ) -> dict[str, Any]:
                    self.desired_seen = list(desired)
                    return {
                        "dry_run": dry_run,
                        "already_subscribed": [],
                        "subscribed": ["unixporn"],
                        "unsubscribed": [],
                        "kept_unmanaged": [],
                        "failed": [{"name": "rust", "status_code": 403, "error": "forbidden"}],
                    }

                def sync_custom_feeds(self, feeds: list[dict[str, Any]], dry_run: bool = False) -> dict[str, Any]:
                    self.feeds_seen = list(feeds)
                    return {
                        "kernel_focus": {
                            "status": "failed",
                            "http_code": 500,
                            "error": "multi create failed",
                            "subreddits": feeds[0]["subreddits"] if feeds else [],
                        }
                    }

            captured_api: dict[str, _FakeAPI] = {}

            def _make_api(token: str, username: str) -> _FakeAPI:
                inst = _FakeAPI(token, username)
                captured_api["api"] = inst
                return inst

            fake_session = type(
                "Sess",
                (),
                {"access_token": "tok", "username": "tester", "ws_url": "ws://127.0.0.1:9222/devtools/page/1"},
            )()
            with (
                patch("rcurator.cdp_client.acquire_reddit_session", return_value=fake_session),
                patch("rcurator.reddit_api.RedditAPIClient", side_effect=_make_api),
                patch(
                    "rcurator.cdp_client.activate_following_feed",
                    return_value={"success": False, "method_used": "error", "message": "tab not found"},
                ),
            ):
                sync_res = real_backend.sync_manifest(manifest_with_r, dry_run=False, cdp_port=9222)

            api_used = captured_api["api"]
            self.assertEqual(api_used.desired_seen, ["unixporn", "Fedora", "rust"])
            self.assertEqual(api_used.feeds_seen[0]["subreddits"], ["kernel", "ebpf"])
            self.assertTrue(sync_res["has_failures"])
            self.assertEqual(len(sync_res["warnings"]), 3)
            joined = " | ".join(sync_res["warnings"])
            self.assertIn("rust", joined)
            self.assertIn("kernel_focus", joined)
            self.assertIn("Following feed", joined)

    def test_probe_cdp_passive_falls_back_to_token_v2_cookie(self) -> None:
        import urllib.error

        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)

        class _FakeCDPClient:
            def __init__(self, ws_url: str) -> None:
                self.ws_url = ws_url

            async def __aenter__(self) -> "_FakeCDPClient":
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def send(self, method: str, params: dict[str, Any] | None = None, timeout: float = 1.5) -> dict[str, Any]:
                if method == "Runtime.evaluate":
                    return {"result": {"value": json.dumps({"token": "expired_ls_token"})}}
                if method == "Network.getCookies":
                    return {
                        "cookies": [
                            {"name": "token_v2", "value": "valid_cookie_token", "domain": ".reddit.com"}
                        ]
                    }
                return {}

        class _JsonResp:
            def __init__(self, payload: Any) -> None:
                self.status = 200
                self._payload = payload

            def __enter__(self) -> "_JsonResp":
                return self

            def __exit__(self, *args: Any) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

        def _fake_urlopen(req: Any, timeout: float = 2.0) -> _JsonResp:
            import io

            url = req.full_url if hasattr(req, "full_url") else str(req)
            if url.endswith("/json/list"):
                return _JsonResp(
                    [
                        {
                            "type": "page",
                            "url": "https://www.reddit.com/",
                            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1",
                        }
                    ]
                )
            auth = req.get_header("Authorization") if hasattr(req, "get_header") else ""
            if auth == "Bearer expired_ls_token":
                raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b"unauthorized"))
            if auth == "Bearer valid_cookie_token":
                return _JsonResp({"name": "fallback_redditor"})
            raise AssertionError(f"Unexpected request: {url} {auth}")

        with (
            patch("rcurator.cdp_client.CDPClient", _FakeCDPClient),
            patch("urllib.request.urlopen", side_effect=_fake_urlopen),
        ):
            cdp_ok, auth_ok, uname = real_backend._probe_cdp_passive(9222)

        self.assertTrue(cdp_ok)
        self.assertTrue(auth_ok)
        self.assertEqual(uname, "fallback_redditor")

    def test_readonly_project_root_falls_back_to_config_snapshots_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ro_root = Path(tmpdir) / "ro_pkg"
            ro_root.mkdir()
            ro_root.chmod(0o555)
            try:
                if os.geteuid() == 0:
                    return
                backend = DefaultStudioBackend(project_root=ro_root)
                expected = (Path.home() / ".config" / "reddit-curator" / "snapshots").resolve()
                self.assertEqual(backend.snapshots_dir, expected)
            finally:
                ro_root.chmod(0o755)

    def test_structured_error_envelopes_methods_and_favicon(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            # Forged Host -> 403 INVALID_HOST
            st_host, body_host = self._http_json(
                port, "GET", "/api/status", csrf, headers={"Host": "evil.example:8420"}
            )
            self.assertEqual(st_host, 403)
            self.assertFalse(body_host["ok"])
            self.assertEqual(body_host["code"], "INVALID_HOST")
            self.assertTrue(body_host.get("hint"))

            # Forged Origin on GET -> 403 INVALID_ORIGIN
            st_orig, body_orig = self._http_json(
                port, "GET", "/api/status", csrf, headers={"Origin": "https://evil.example"}
            )
            self.assertEqual(st_orig, 403)
            self.assertEqual(body_orig["code"], "INVALID_ORIGIN")
            self.assertTrue(body_orig.get("hint"))

            # Missing CSRF -> 403 INVALID_CSRF
            st_csrf, body_csrf = self._http_json(
                port, "POST", "/api/audit", "", raw_body=b"{}"
            )
            self.assertEqual(st_csrf, 403)
            self.assertEqual(body_csrf["code"], "INVALID_CSRF")
            self.assertIn("X-Curator-Token", body_csrf["hint"])

            # GET /favicon.ico -> 204 No Content
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/favicon.ico", headers={"Host": f"127.0.0.1:{port}"})
            fav_resp = conn.getresponse()
            fav_resp.read()
            self.assertEqual(fav_resp.status, 204)
            conn.close()

            # HEAD /api/status -> 200 with empty body
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("HEAD", "/api/status", headers={"Host": f"127.0.0.1:{port}"})
            head_resp = conn.getresponse()
            head_body = head_resp.read()
            self.assertEqual(head_resp.status, 200)
            self.assertEqual(head_body, b"")
            conn.close()

            # OPTIONS /api/sync -> 204 with Allow header
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("OPTIONS", "/api/sync", headers={"Host": f"127.0.0.1:{port}"})
            opt_resp = conn.getresponse()
            opt_resp.read()
            self.assertEqual(opt_resp.status, 204)
            self.assertIn("POST", opt_resp.getheader("Allow", ""))
            conn.close()

            # Wrong HTTP method on known routes -> 405 METHOD_NOT_ALLOWED
            st_get_sync, body_get_sync = self._http_json(port, "GET", "/api/sync", csrf)
            self.assertEqual(st_get_sync, 405)
            self.assertEqual(body_get_sync["code"], "METHOD_NOT_ALLOWED")

            st_post_presets, body_post_presets = self._http_json(
                port, "POST", "/api/presets", csrf, raw_body=b"{}"
            )
            self.assertEqual(st_post_presets, 405)
            self.assertEqual(body_post_presets["code"], "METHOD_NOT_ALLOWED")

            for verb in ("PUT", "DELETE", "PATCH"):
                st_v, body_v = self._http_json(port, verb, "/api/status", csrf)
                self.assertEqual(st_v, 405)
                self.assertEqual(body_v["code"], "METHOD_NOT_ALLOWED")
                self.assertTrue(body_v.get("hint"))

            # Unknown HTTP verb over raw socket returns JSON (never HTML)
            with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                raw_req = (
                    f"FOOBAR /api/status HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                sock.sendall(raw_req)
                chunks: list[bytes] = []
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw_resp = b"".join(chunks).decode("utf-8", errors="replace")
            self.assertIn("application/json", raw_resp.lower())
            self.assertIn("METHOD_NOT_ALLOWED", raw_resp)

            # Trailing slash on API routes works seamlessly
            st_slash, body_slash = self._http_json(port, "GET", "/api/presets/", csrf)
            self.assertEqual(st_slash, 200)
            self.assertEqual(body_slash["builtin_count"], 17)
            self.assertEqual(body_slash["custom_count"], 7)

            # NaN in JSON body rejected cleanly -> 400 INVALID_JSON
            st_nan, body_nan = self._http_json(
                port, "POST", "/api/mix", csrf, raw_body=b'{"weights": {"systems_engineering": NaN}}'
            )
            self.assertEqual(st_nan, 400)
            self.assertEqual(body_nan["code"], "INVALID_JSON")
        finally:
            server.shutdown()
            server.server_close()

    def test_urllib3_raw_connection_errors_are_humanized(self) -> None:
        from rcurator.cdp_client import CDPError

        raw_urllib3_msg = (
            "CDP request failed: HTTPConnectionPool(host='127.0.0.1', port=9222): "
            "Max retries exceeded with url: /json/list (Caused by "
            "NewConnectionError('<urllib3.connection.HTTPConnection object at 0x7f>: "
            "Failed to establish a new connection: [Errno 111] Connection refused'))"
        )
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token
            manifest_payload = {"anchor_subreddits": ["unixporn"]}

            with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError(raw_urllib3_msg)):
                for route, req_body in (
                    ("/api/sync", {"manifest": manifest_payload, "dry_run": False}),
                    ("/api/diff", {"manifest": manifest_payload}),
                    ("/api/audit", {"live": True}),
                ):
                    st, body = self._http_json(
                        port, "POST", route, csrf, raw_body=json.dumps(req_body).encode("utf-8")
                    )
                    self.assertEqual(st, 503, f"Expected 503 on {route}: {body}")
                    self.assertFalse(body["ok"])
                    self.assertEqual(body["code"], "CDP_UNAVAILABLE")
                    self.assertTrue(body.get("hint"))
                    for forbidden in ("HTTPConnectionPool", "NewConnectionError", "urllib3", "Errno 111"):
                        self.assertNotIn(forbidden, body["error"])

                # Offline dry-run sync also humanizes its reason field
                st_dry, body_dry = self._http_json(
                    port,
                    "POST",
                    "/api/sync",
                    csrf,
                    raw_body=json.dumps({"manifest": manifest_payload, "dry_run": True}).encode("utf-8"),
                )
                self.assertEqual(st_dry, 200)
                self.assertEqual(body_dry["sync"]["mode"], "offline_dry_run")
                self.assertNotIn("HTTPConnectionPool", body_dry["sync"]["reason"])
        finally:
            server.shutdown()
            server.server_close()

    def test_status_modes_and_corrupt_ontology_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_ont = Path(tmpdir) / "bad_ontology.json"
            bad_ont.write_text("{corrupt-json", encoding="utf-8")
            backend = DefaultStudioBackend(project_root=REPO_ROOT, ontology_path=bad_ont)
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token
                with patch.object(backend, "_probe_cdp_passive", return_value=(False, False, None)):
                    st, body = self._http_json(port, "GET", "/api/status", csrf)
                self.assertEqual(st, 200)
                self.assertEqual(body["mode"], "offline")
                self.assertEqual(body["ontology_subreddit_count"], 0)
                self.assertTrue(body.get("status_hint"))

                with patch.object(backend, "_probe_cdp_passive", return_value=(True, False, None)):
                    st2, body2 = self._http_json(port, "GET", "/api/status", csrf)
                self.assertEqual(st2, 200)
                self.assertEqual(body2["mode"], "cdp_unauthenticated")

                st_ab, body_ab = self._http_json(port, "GET", "/api/about", csrf)
                self.assertEqual(st_ab, 200)
                self.assertEqual(body_ab["ontology_subreddit_count"], 0)

                st_aud, body_aud = self._http_json(
                    port,
                    "POST",
                    "/api/audit",
                    csrf,
                    raw_body=json.dumps({"manifest": {"anchor_subreddits": ["unixporn"]}}).encode("utf-8"),
                )
                self.assertEqual(st_aud, 503)
                self.assertEqual(body_aud["code"], "ONTOLOGY_UNAVAILABLE")
            finally:
                server.shutdown()
                server.server_close()

    def test_corrupt_presets_and_mix_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pdir = Path(tmpdir) / "presets"
            pdir.mkdir()
            valid_preset = json.loads((REPO_ROOT / "presets" / "systems_engineering.json").read_text(encoding="utf-8"))
            (pdir / "systems_engineering.json").write_text(json.dumps(valid_preset), encoding="utf-8")
            (pdir / "corrupt_one.json").write_text("{broken json", encoding="utf-8")
            (pdir / "list_not_dict.json").write_text("[1, 2, 3]", encoding="utf-8")

            backend = DefaultStudioBackend(
                project_root=REPO_ROOT,
                presets_dir=pdir,
                custom_presets_dir=Path(tmpdir) / "empty_custom_presets",
            )
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                # list_presets skips corrupt and non-dict files cleanly
                st_list, body_list = self._http_json(port, "GET", "/api/presets", csrf)
                self.assertEqual(st_list, 200)
                self.assertEqual([p["id"] for p in body_list["presets"]], ["systems_engineering"])

                # Corrupt preset detail -> 422 CORRUPT_PRESET
                st_cor, body_cor = self._http_json(port, "GET", "/api/presets/corrupt_one", csrf)
                self.assertEqual(st_cor, 422)
                self.assertEqual(body_cor["code"], "CORRUPT_PRESET")

                # Non-dict preset detail -> 422 CORRUPT_PRESET
                st_nd, body_nd = self._http_json(port, "GET", "/api/presets/list_not_dict", csrf)
                self.assertEqual(st_nd, 422)
                self.assertEqual(body_nd["code"], "CORRUPT_PRESET")

                # Missing preset -> 404 PRESET_NOT_FOUND with hint
                st_miss, body_miss = self._http_json(port, "GET", "/api/presets/does_not_exist", csrf)
                self.assertEqual(st_miss, 404)
                self.assertEqual(body_miss["code"], "PRESET_NOT_FOUND")
                self.assertIn("/api/presets", body_miss["hint"])

                # Mix validation edge cases
                for bad_weights, expected_status, expected_code in (
                    ({"systems_engineering": -1.0}, 400, "INVALID_PARAMETER"),
                    ({"systems_engineering": True}, 400, "INVALID_PARAMETER"),
                    ({"systems_engineering": 0.0}, 400, "INVALID_PARAMETER"),
                    ({"nonexistent_preset": 1.0}, 404, "PRESET_NOT_FOUND"),
                ):
                    st_m, body_m = self._http_json(
                        port,
                        "POST",
                        "/api/mix",
                        csrf,
                        raw_body=json.dumps({"weights": bad_weights}).encode("utf-8"),
                    )
                    self.assertEqual(st_m, expected_status, body_m)
                    self.assertEqual(body_m["code"], expected_code)
            finally:
                server.shutdown()
                server.server_close()

    def test_malformed_custom_manifest_import_and_schema_hints(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            bad_payloads = [
                {"foo": "bar"},
                {"manifest": "not-an-object"},
                {"manifest": {"name": "Empty"}},
                {"manifest": {"anchor_subreddits": "unixporn"}},
                {"manifest": {"anchor_subreddits": ["", "   ", {"name": ""}]}},
                {"manifest": {"anchor_subreddits": ["unixporn"], "golden_ratio_distribution": {"aesthetic_leisure_target_pct": "bad"}}},
            ]
            for payload in bad_payloads:
                st, body = self._http_json(
                    port, "POST", "/api/import-manifest", csrf, raw_body=json.dumps(payload).encode("utf-8")
                )
                self.assertEqual(st, 400, f"Expected 400 for {payload!r}, got {st}: {body}")
                self.assertEqual(body["code"], "INVALID_MANIFEST")
                self.assertIn("anchor_subreddits", body["hint"])
                self.assertIn("domain_priming_subreddits", body["hint"])
                self.assertIn("custom_feeds", body["hint"])
        finally:
            server.shutdown()
            server.server_close()

    def test_corrupted_snapshots_and_rollback_offline_fallback(self) -> None:
        from rcurator.cdp_client import CDPError

        with tempfile.TemporaryDirectory() as tmpdir:
            sdir = Path(tmpdir)
            good_snap = {
                "snapshot_id": "snapshot_20261212T000000000000Z_tester",
                "created_at": "2026-12-12T00:00:00+00:00",
                "username": "tester",
                "subscriptions_count": 2,
                "custom_feeds_count": 1,
                "subscriptions": ["unixporn", "Fedora"],
                "custom_feeds": [{"feed_name": "systems_core", "subreddits": ["rust", "linux"]}],
                "manifest_name": "Systems",
            }
            (sdir / "snapshot_20261212T000000000000Z_tester.json").write_text(
                json.dumps(good_snap), encoding="utf-8"
            )
            (sdir / "snapshot_corrupt_bad.json").write_text("{not valid json", encoding="utf-8")

            backend = DefaultStudioBackend(project_root=REPO_ROOT, snapshots_dir=sdir)
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                # GET /api/snapshots returns valid snapshot and warning for corrupted file
                st_snaps, body_snaps = self._http_json(port, "GET", "/api/snapshots", csrf)
                self.assertEqual(st_snaps, 200)
                self.assertEqual(len(body_snaps["snapshots"]), 1)
                self.assertEqual(len(body_snaps["warnings"]), 1)

                # Corrupt snapshot rollback -> 422 CORRUPT_SNAPSHOT before touching CDP
                with patch(
                    "rcurator.cdp_client.acquire_reddit_session",
                    side_effect=AssertionError("Should not touch CDP for corrupt snapshot"),
                ):
                    st_cor, body_cor = self._http_json(
                        port,
                        "POST",
                        "/api/rollback",
                        csrf,
                        raw_body=json.dumps({"snapshot_id": "snapshot_corrupt_bad", "dry_run": False}).encode("utf-8"),
                    )
                self.assertEqual(st_cor, 422)
                self.assertEqual(body_cor["code"], "CORRUPT_SNAPSHOT")

                # Missing snapshot rollback -> 404 SNAPSHOT_NOT_FOUND before touching CDP
                with patch(
                    "rcurator.cdp_client.acquire_reddit_session",
                    side_effect=AssertionError("Should not touch CDP for missing snapshot"),
                ):
                    st_miss, body_miss = self._http_json(
                        port,
                        "POST",
                        "/api/rollback",
                        csrf,
                        raw_body=json.dumps({"snapshot_id": "missing_snap_999", "dry_run": True}).encode("utf-8"),
                    )
                self.assertEqual(st_miss, 404)
                self.assertEqual(body_miss["code"], "SNAPSHOT_NOT_FOUND")

                # Valid snapshot dry-run rollback while CDP offline -> 200 offline_dry_run preview
                with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
                    st_dry, body_dry = self._http_json(
                        port,
                        "POST",
                        "/api/rollback",
                        csrf,
                        raw_body=json.dumps({"snapshot_id": "latest", "dry_run": True}).encode("utf-8"),
                    )
                self.assertEqual(st_dry, 200)
                rb = body_dry["rollback"]
                self.assertEqual(rb["mode"], "offline_dry_run")
                self.assertFalse(rb["cdp_reachable"])
                self.assertTrue(rb["success"])
                self.assertEqual(rb["restored_subscriptions"], ["unixporn", "Fedora"])
                self.assertIn("systems_core", rb["restored_custom_feeds"])
                self.assertGreaterEqual(len(rb["warnings"]), 1)

                # Valid snapshot LIVE rollback while CDP offline -> 503 CDP_UNAVAILABLE
                with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
                    st_live, body_live = self._http_json(
                        port,
                        "POST",
                        "/api/rollback",
                        csrf,
                        raw_body=json.dumps({"snapshot_id": "latest", "dry_run": False}).encode("utf-8"),
                    )
                self.assertEqual(st_live, 503)
                self.assertEqual(body_live["code"], "CDP_UNAVAILABLE")
            finally:
                server.shutdown()
                server.server_close()

    def test_diff_offline_fallback_and_keep_string_parsing(self) -> None:
        from rcurator.cdp_client import CDPError

        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token
            manifest = {
                "anchor_subreddits": ["r/unixporn"],
                "domain_priming_subreddits": ["r/rust"],
                "custom_feeds": [{"feed_name": "dev_core", "subreddits": ["r/linux"]}],
            }

            with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
                st_off, body_off = self._http_json(
                    port,
                    "POST",
                    "/api/diff",
                    csrf,
                    raw_body=json.dumps(
                        {"manifest": manifest, "keep": "r/Fedora, unixporn", "offline_fallback": True}
                    ).encode("utf-8"),
                )
            self.assertEqual(st_off, 200)
            diff = body_off["diff"]
            self.assertEqual(diff["mode"], "offline_preview")
            self.assertFalse(diff["cdp_reachable"])
            self.assertEqual(diff["to_subscribe"], ["unixporn", "rust"])
            self.assertIn("dev_core", diff["custom_feeds"])
            self.assertGreaterEqual(len(diff["warnings"]), 1)

            # Invalid keep type -> 400 INVALID_PARAMETER
            st_bad_keep, body_bad_keep = self._http_json(
                port,
                "POST",
                "/api/diff",
                csrf,
                raw_body=json.dumps({"manifest": manifest, "keep": 12345}).encode("utf-8"),
            )
            self.assertEqual(st_bad_keep, 400)
            self.assertEqual(body_bad_keep["code"], "INVALID_PARAMETER")
        finally:
            server.shutdown()
            server.server_close()

    def test_generate_github_rate_limit_workspace_missing_and_online_skip(self) -> None:
        from rcurator.cdp_client import CDPError

        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            # GitHub rate limit as sole source -> 429 GITHUB_RATE_LIMITED with token hint
            with patch(
                "rcurator.sources.github.GitHubMiner.mine",
                side_effect=RuntimeError("GitHub rate limited / forbidden (429) with no cache"),
            ):
                st_rl, body_rl = self._http_json(
                    port,
                    "POST",
                    "/api/generate",
                    csrf,
                    raw_body=json.dumps({"github_username": "torvalds"}).encode("utf-8"),
                )
            self.assertEqual(st_rl, 429)
            self.assertEqual(body_rl["code"], "GITHUB_RATE_LIMITED")
            self.assertIn("token", body_rl["hint"].lower())

            # GitHub rate limit WITH query -> graceful 200 degradation + warning
            with patch(
                "rcurator.sources.github.GitHubMiner.mine",
                side_effect=RuntimeError("GitHub rate limited / forbidden (429) with no cache"),
            ):
                st_deg, body_deg = self._http_json(
                    port,
                    "POST",
                    "/api/generate",
                    csrf,
                    raw_body=json.dumps({"github_username": "torvalds", "query": "rust linux"}).encode("utf-8"),
                )
            self.assertEqual(st_deg, 200)
            self.assertIn("manifest", body_deg)
            self.assertTrue(any("rate limit" in w.lower() for w in body_deg["warnings"]))

            # Missing workspace under /tmp -> 400 WORKSPACE_NOT_FOUND
            st_ws, body_ws = self._http_json(
                port,
                "POST",
                "/api/generate",
                csrf,
                raw_body=json.dumps({"workspace_path": "/tmp/does_not_exist_rcurator_xyz_99999"}).encode("utf-8"),
            )
            self.assertEqual(st_ws, 400)
            self.assertEqual(body_ws["code"], "WORKSPACE_NOT_FOUND")

            # discover_online when CDP offline -> 200 with offline warning
            with patch("rcurator.cdp_client.acquire_reddit_session", side_effect=CDPError("CDP offline")):
                st_onl, body_onl = self._http_json(
                    port,
                    "POST",
                    "/api/generate",
                    csrf,
                    raw_body=json.dumps({"query": "rust ebpf", "discover_online": True}).encode("utf-8"),
                )
            self.assertEqual(st_onl, 200)
            self.assertTrue(any("online" in w.lower() for w in body_onl["warnings"]))

            # tier1_count bool -> 400 INVALID_PARAMETER
            st_bool, body_bool = self._http_json(
                port,
                "POST",
                "/api/generate",
                csrf,
                raw_body=json.dumps({"query": "rust", "tier1_count": True}).encode("utf-8"),
            )
            self.assertEqual(st_bool, 400)
            self.assertEqual(body_bool["code"], "INVALID_PARAMETER")
        finally:
            server.shutdown()
            server.server_close()

    def test_concurrent_requests_and_live_mutation_conflict(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            # Concurrent read/audit requests across 8 threads
            results: list[int] = []
            lock = threading.Lock()

            def _worker(idx: int) -> None:
                if idx % 2 == 0:
                    st, _ = self._http_json(port, "GET", "/api/presets", csrf)
                else:
                    st, _ = self._http_json(
                        port,
                        "POST",
                        "/api/audit",
                        csrf,
                        raw_body=json.dumps({"manifest": {"anchor_subreddits": ["unixporn"]}}).encode("utf-8"),
                    )
                with lock:
                    results.append(st)

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)
            self.assertEqual(results, [200] * 8)

            # Live sync mutation lock returns 409 OPERATION_IN_PROGRESS when another sync holds it
            self.assertTrue(real_backend._mutation_lock.acquire(blocking=False))
            try:
                st_conflict, body_conflict = self._http_json(
                    port,
                    "POST",
                    "/api/sync",
                    csrf,
                    raw_body=json.dumps(
                        {"manifest": {"anchor_subreddits": ["unixporn"]}, "dry_run": False}
                    ).encode("utf-8"),
                )
            finally:
                real_backend._mutation_lock.release()
            self.assertEqual(st_conflict, 409)
            self.assertEqual(body_conflict["code"], "OPERATION_IN_PROGRESS")
        finally:
            server.shutdown()
            server.server_close()

    def test_upload_resume_errors_and_following_exception_partial_failure(self) -> None:
        from rcurator.cdp_client import CDPError

        with tempfile.TemporaryDirectory() as tmpdir:
            real_backend = DefaultStudioBackend(project_root=REPO_ROOT, snapshots_dir=Path(tmpdir))
            server, _ = self._start_server(real_backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                # Empty upload -> 400 EMPTY_UPLOAD
                st_empty, body_empty = self._http_json(
                    port,
                    "POST",
                    "/api/upload-resume",
                    csrf,
                    raw_body=b"",
                    headers={"Content-Type": "application/pdf", "X-Filename": "empty.pdf"},
                )
                self.assertEqual(st_empty, 400)
                self.assertEqual(body_empty["code"], "EMPTY_UPLOAD")

                # Multipart missing boundary -> 400 INVALID_MULTIPART
                st_mp, body_mp = self._http_json(
                    port,
                    "POST",
                    "/api/upload-resume",
                    csrf,
                    raw_body=b"not multipart",
                    headers={"Content-Type": "multipart/form-data"},
                )
                self.assertEqual(st_mp, 400)
                self.assertEqual(body_mp["code"], "INVALID_MULTIPART")

                # Incomplete body / sudden client disconnect does not wedge server
                with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    sock.sendall(
                        (
                            f"POST /api/audit HTTP/1.1\r\n"
                            f"Host: 127.0.0.1:{port}\r\n"
                            f"X-Curator-Token: {csrf}\r\n"
                            f"Content-Type: application/json\r\n"
                            f"Content-Length: 500\r\n"
                            f"Connection: close\r\n\r\n"
                            f"{{\"a\": 1"
                        ).encode("ascii")
                    )
                    sock.shutdown(socket.SHUT_WR)
                    chunks_p: list[bytes] = []
                    while True:
                        chunk_p = sock.recv(4096)
                        if not chunk_p:
                            break
                        chunks_p.append(chunk_p)
                    partial_resp = b"".join(chunks_p).decode("utf-8", errors="replace")
                self.assertIn("INCOMPLETE_BODY", partial_resp)

                # Server remains healthy immediately after abrupt disconnect
                st_ok, _ = self._http_json(port, "GET", "/api/presets", csrf)
                self.assertEqual(st_ok, 200)

                # Live sync survives activate_following_feed raising CDPError (reports warning + keeps snapshot_id)
                class _OkAPI:
                    def __init__(self, token: str, username: str) -> None:
                        pass

                    def fetch_all_subscriptions(self) -> dict[str, Any]:
                        return {}

                    def fetch_custom_feeds(self) -> list[dict[str, Any]]:
                        return []

                    def sync_subscriptions(self, desired: list[str], **kwargs: Any) -> dict[str, Any]:
                        return {
                            "dry_run": False,
                            "already_subscribed": [],
                            "subscribed": list(desired),
                            "unsubscribed": [],
                            "kept_unmanaged": [],
                            "failed": [],
                        }

                    def sync_custom_feeds(self, feeds: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
                        return {}

                fake_sess = type(
                    "Sess", (), {"access_token": "tok", "username": "u", "ws_url": "ws://127.0.0.1:9222/1"}
                )()
                with (
                    patch("rcurator.cdp_client.acquire_reddit_session", return_value=fake_sess),
                    patch("rcurator.reddit_api.RedditAPIClient", _OkAPI),
                    patch("rcurator.cdp_client.activate_following_feed", side_effect=CDPError("tab closed")),
                ):
                    st_sync, body_sync = self._http_json(
                        port,
                        "POST",
                        "/api/sync",
                        csrf,
                        raw_body=json.dumps(
                            {"manifest": {"anchor_subreddits": ["unixporn"], "feed_mode": "following"}, "dry_run": False}
                        ).encode("utf-8"),
                    )
                self.assertEqual(st_sync, 200)
                self.assertIsNotNone(body_sync["sync"]["snapshot_id"])
                self.assertTrue(body_sync["sync"]["has_failures"])
                self.assertTrue(any("Following feed" in w for w in body_sync["sync"]["warnings"]))
            finally:
                server.shutdown()
                server.server_close()

    def test_doctor_endpoint_statuses_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            backend = DefaultStudioBackend(project_root=REPO_ROOT, snapshots_dir=Path(tmpdir))
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                # Offline CDP -> offline_ready
                with patch.object(backend, "_probe_cdp_passive", return_value=(False, False, None)):
                    st_off, doc_off = self._http_json(port, "GET", "/api/doctor", csrf)
                self.assertEqual(st_off, 200)
                self.assertTrue(doc_off["ok"])
                self.assertEqual(doc_off["status"], "offline_ready")
                self.assertTrue(doc_off["core_ok"])
                self.assertFalse(doc_off["live_sync_ready"])
                check_ids = {c["id"] for c in doc_off["checks"]}
                self.assertEqual(
                    check_ids,
                    {
                        "python",
                        "dependencies",
                        "ontology",
                        "presets",
                        "browsers",
                        "cdp",
                        "reddit_auth",
                        "pdf_extractors",
                        "snapshots_dir",
                    },
                )
                self.assertGreaterEqual(len(doc_off["hints"]), 1)

                # Connected + authenticated CDP -> ready
                with patch.object(backend, "_probe_cdp_passive", return_value=(True, True, "tester")):
                    st_ready, doc_ready = self._http_json(port, "GET", "/api/doctor?cdp_port=9333", csrf)
                self.assertEqual(st_ready, 200)
                self.assertEqual(doc_ready["status"], "ready")
                self.assertTrue(doc_ready["live_sync_ready"])
                self.assertEqual(doc_ready["cdp_port"], 9333)

                # Invalid cdp_port -> 400 INVALID_CDP_PORT
                st_bad, body_bad = self._http_json(port, "GET", "/api/doctor?cdp_port=80", csrf)
                self.assertEqual(st_bad, 400)
                self.assertEqual(body_bad["code"], "INVALID_CDP_PORT")

                # POST /api/doctor -> 405 METHOD_NOT_ALLOWED
                st_405, body_405 = self._http_json(port, "POST", "/api/doctor", csrf, raw_body=b"{}")
                self.assertEqual(st_405, 405)
                self.assertEqual(body_405["code"], "METHOD_NOT_ALLOWED")
            finally:
                server.shutdown()
                server.server_close()

            # Corrupt ontology -> status == "error"
            bad_ont = Path(tmpdir) / "corrupt_ontology.json"
            bad_ont.write_text("{broken", encoding="utf-8")
            bad_backend = DefaultStudioBackend(
                project_root=REPO_ROOT, ontology_path=bad_ont, snapshots_dir=Path(tmpdir)
            )
            with patch.object(bad_backend, "_probe_cdp_passive", return_value=(False, False, None)):
                doc_err = bad_backend.get_doctor()
            self.assertEqual(doc_err["status"], "error")
            self.assertFalse(doc_err["core_ok"])
            ont_check = next(c for c in doc_err["checks"] if c["id"] == "ontology")
            self.assertEqual(ont_check["status"], "error")

    def test_rebalance_endpoint_success_and_validation(self) -> None:
        real_backend = DefaultStudioBackend(project_root=REPO_ROOT)
        server, _ = self._start_server(real_backend)
        try:
            port = server.server_port
            csrf = server.csrf_token

            skewed_manifest = {
                "name": "Skewed Test Diet",
                "anchor_subreddits": ["r/unixporn"],
                "domain_priming_subreddits": ["r/rust", "r/linux", "r/cpp"],
                "custom_feeds": [],
            }
            st_ok, body_ok = self._http_json(
                port,
                "POST",
                "/api/rebalance",
                csrf,
                raw_body=json.dumps({"manifest": skewed_manifest, "target_ratio": [40, 35, 25], "max_swaps": 4}).encode(
                    "utf-8"
                ),
            )
            self.assertEqual(st_ok, 200, body_ok)
            self.assertTrue(body_ok["ok"])
            self.assertIn("manifest", body_ok)
            self.assertIn("before", body_ok)
            self.assertIn("after", body_ok)
            self.assertIsInstance(body_ok["changes"], list)
            self.assertIsInstance(body_ok["improved"], bool)
            self.assertIsInstance(body_ok["score_delta"], float)
            self.assertIsInstance(body_ok["drift_delta"], float)
            self.assertIsInstance(body_ok["warnings"], list)

            # Invalid max_swaps -> 400 INVALID_PARAMETER
            for bad_swaps in (-1, 21, True, "four", 2.5):
                st_sw, body_sw = self._http_json(
                    port,
                    "POST",
                    "/api/rebalance",
                    csrf,
                    raw_body=json.dumps({"manifest": skewed_manifest, "max_swaps": bad_swaps}).encode("utf-8"),
                )
                self.assertEqual(st_sw, 400, f"Expected 400 for max_swaps={bad_swaps!r}")
                self.assertEqual(body_sw["code"], "INVALID_PARAMETER")

            # Missing manifest -> 400 INVALID_MANIFEST
            st_mm, body_mm = self._http_json(
                port, "POST", "/api/rebalance", csrf, raw_body=json.dumps({"max_swaps": 2}).encode("utf-8")
            )
            self.assertEqual(st_mm, 400)
            self.assertEqual(body_mm["code"], "INVALID_MANIFEST")

            # GET /api/rebalance -> 405, missing CSRF -> 403
            st_get, body_get = self._http_json(port, "GET", "/api/rebalance", csrf)
            self.assertEqual(st_get, 405)
            self.assertEqual(body_get["code"], "METHOD_NOT_ALLOWED")

            st_csrf, body_csrf = self._http_json(
                port,
                "POST",
                "/api/rebalance",
                "",
                raw_body=json.dumps({"manifest": skewed_manifest}).encode("utf-8"),
            )
            self.assertEqual(st_csrf, 403)
            self.assertEqual(body_csrf["code"], "INVALID_CSRF")
        finally:
            server.shutdown()
            server.server_close()

    def test_custom_presets_discovery_and_builtin_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            builtin_dir = Path(tmpdir) / "presets"
            custom_dir = Path(tmpdir) / "custom_presets"
            builtin_dir.mkdir()
            custom_dir.mkdir()

            sys_preset = json.loads((REPO_ROOT / "presets" / "systems_engineering.json").read_text(encoding="utf-8"))
            (builtin_dir / "systems_engineering.json").write_text(json.dumps(sys_preset), encoding="utf-8")

            # Collision file with same key in custom_presets/ must NOT override built-in
            colliding = dict(sys_preset)
            colliding["name"] = "SHADOWED CUSTOM"
            (custom_dir / "systems_engineering.json").write_text(json.dumps(colliding), encoding="utf-8")

            # Distinct custom preset
            distinct_custom = {
                "name": "My Weekend Craft",
                "description": "Custom woodworking and photography diet",
                "anchor_subreddits": [{"name": "unixporn", "category": "aesthetic_leisure"}],
                "domain_priming_subreddits": [{"name": "rust", "category": "domain_priming"}],
                "custom_feeds": [],
            }
            (custom_dir / "weekend_craft.json").write_text(json.dumps(distinct_custom), encoding="utf-8")

            backend = DefaultStudioBackend(
                project_root=REPO_ROOT, presets_dir=builtin_dir, custom_presets_dir=custom_dir
            )
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                st_all, body_all = self._http_json(port, "GET", "/api/presets", csrf)
                self.assertEqual(st_all, 200)
                self.assertEqual(body_all["builtin_count"], 1)
                self.assertEqual(body_all["custom_count"], 1)
                by_id = {p["id"]: p for p in body_all["presets"]}
                self.assertEqual(by_id["systems_engineering"]["source"], "builtin")
                self.assertEqual(by_id["systems_engineering"]["name"], "Systems Engineering & Infrastructure")
                self.assertEqual(by_id["weekend_craft"]["source"], "custom")

                # Filter query param ?source=builtin / ?source=custom / invalid
                st_b, body_b = self._http_json(port, "GET", "/api/presets?source=builtin", csrf)
                self.assertEqual(st_b, 200)
                self.assertEqual([p["id"] for p in body_b["presets"]], ["systems_engineering"])

                st_c, body_c = self._http_json(port, "GET", "/api/presets?source=custom", csrf)
                self.assertEqual(st_c, 200)
                self.assertEqual([p["id"] for p in body_c["presets"]], ["weekend_craft"])

                st_bad, body_bad = self._http_json(port, "GET", "/api/presets?source=invalid", csrf)
                self.assertEqual(st_bad, 400)
                self.assertEqual(body_bad["code"], "INVALID_PARAMETER")

                # Detail respects built-in precedence and loads custom presets
                st_det_b, det_b = self._http_json(port, "GET", "/api/presets/systems_engineering", csrf)
                self.assertEqual(st_det_b, 200)
                self.assertEqual(det_b["source"], "builtin")
                self.assertEqual(det_b["name"], "Systems Engineering & Infrastructure")

                st_det_c, det_c = self._http_json(port, "GET", "/api/presets/weekend_craft", csrf)
                self.assertEqual(st_det_c, 200)
                self.assertEqual(det_c["source"], "custom")
                self.assertEqual(det_c["name"], "My Weekend Craft")
            finally:
                server.shutdown()
                server.server_close()

    def test_save_custom_preset_atomic_validation_and_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            custom_dir = Path(tmpdir) / "custom_presets"
            backend = DefaultStudioBackend(project_root=REPO_ROOT, custom_presets_dir=custom_dir)
            server, _ = self._start_server(backend)
            try:
                port = server.server_port
                csrf = server.csrf_token

                sample_manifest = {
                    "name": "My Saved Diet",
                    "description": "Custom diet saved via Studio API",
                    "anchor_subreddits": ["r/unixporn", "r/AskScience"],
                    "domain_priming_subreddits": ["r/rust", "r/linux"],
                    "custom_feeds": [{"feed_name": "kernel_dev", "subreddits": ["r/kernel", "r/ebpf"]}],
                }

                # Save new custom preset -> 200
                st_save, body_save = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    csrf,
                    raw_body=json.dumps({"key": "my_saved_diet", "manifest": sample_manifest}).encode("utf-8"),
                )
                self.assertEqual(st_save, 200, body_save)
                self.assertTrue(body_save["ok"])
                self.assertEqual(body_save["key"], "my_saved_diet")
                self.assertEqual(body_save["source"], "custom")
                self.assertFalse(body_save["overwritten"])
                self.assertTrue((custom_dir / "my_saved_diet.json").is_file())

                # Immediately discoverable via GET /api/presets/<key>
                st_get, body_get = self._http_json(port, "GET", "/api/presets/my_saved_diet", csrf)
                self.assertEqual(st_get, 200)
                self.assertEqual(body_get["source"], "custom")
                self.assertEqual(body_get["name"], "My Saved Diet")

                # Duplicate save without overwrite -> 409 PRESET_EXISTS
                st_dup, body_dup = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    csrf,
                    raw_body=json.dumps({"key": "my_saved_diet", "manifest": sample_manifest}).encode("utf-8"),
                )
                self.assertEqual(st_dup, 409)
                self.assertEqual(body_dup["code"], "PRESET_EXISTS")

                # Overwrite with overwrite=True -> 200 overwritten=True
                updated = dict(sample_manifest, name="My Saved Diet v2")
                st_ov, body_ov = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    csrf,
                    raw_body=json.dumps(
                        {"key": "my_saved_diet", "manifest": updated, "overwrite": True}
                    ).encode("utf-8"),
                )
                self.assertEqual(st_ov, 200)
                self.assertTrue(body_ov["overwritten"])

                # Refuses built-in key overwrite even with overwrite=True -> 409 BUILTIN_PRESET_IMMUTABLE
                st_bi, body_bi = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    csrf,
                    raw_body=json.dumps(
                        {"key": "systems_engineering", "manifest": sample_manifest, "overwrite": True}
                    ).encode("utf-8"),
                )
                self.assertEqual(st_bi, 409)
                self.assertEqual(body_bi["code"], "BUILTIN_PRESET_IMMUTABLE")

                # Rejects invalid/reserved keys -> 400 INVALID_PRESET_KEY
                for bad_key in ("", "a", "BadCase", "../escape", "save", "-leading", "a" * 55, 123):
                    st_bk, body_bk = self._http_json(
                        port,
                        "POST",
                        "/api/presets/save",
                        csrf,
                        raw_body=json.dumps({"key": bad_key, "manifest": sample_manifest}).encode("utf-8"),
                    )
                    self.assertEqual(st_bk, 400, f"Expected 400 for key={bad_key!r}: {body_bk}")
                    self.assertEqual(body_bk["code"], "INVALID_PRESET_KEY")

                # Rejects invalid manifest -> 400 INVALID_MANIFEST
                st_bm, body_bm = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    csrf,
                    raw_body=json.dumps({"key": "valid_slug", "manifest": {"name": "Empty"}}).encode("utf-8"),
                )
                self.assertEqual(st_bm, 400)
                self.assertEqual(body_bm["code"], "INVALID_MANIFEST")

                # GET /api/presets/save -> 405 METHOD_NOT_ALLOWED (never treated as preset lookup)
                st_405, body_405 = self._http_json(port, "GET", "/api/presets/save", csrf)
                self.assertEqual(st_405, 405)
                self.assertEqual(body_405["code"], "METHOD_NOT_ALLOWED")

                # Missing CSRF -> 403 INVALID_CSRF
                st_csrf, body_csrf = self._http_json(
                    port,
                    "POST",
                    "/api/presets/save",
                    "",
                    raw_body=json.dumps({"key": "another_diet", "manifest": sample_manifest}).encode("utf-8"),
                )
                self.assertEqual(st_csrf, 403)
                self.assertEqual(body_csrf["code"], "INVALID_CSRF")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
