"""Comprehensive unit & integration tests for Slice 3 Deterministic Curation Engine."""

from __future__ import annotations

import json
import re
import tempfile
import tomllib
import unittest
from pathlib import Path

import setuptools

from rcurator.analytics import FeedHealthAuditor
from rcurator.engine.graph import BipartitePPRScorer
from rcurator.engine.lexical import LexicalScorer, build_query_vector
from rcurator.engine.ontology import (
    ALL_STOPWORDS,
    CATEGORIES,
    PROTECTED_SHORT_SYMBOLS,
    OntologyRepository,
    canonicalize_token,
    normalize_manifest,
    tokenize_technical_text,
    validate_manifest,
)
from rcurator.engine.optimizer import (
    DOMINANCE_HARD_CAP,
    GoldenRatioOptimizer,
    total_variation_drift,
)
from rcurator.engine.pipeline import AutoPresetGenerator, _build_online_records
from rcurator.mixer import PresetMixer
from rcurator.nlp import tokenizer as nlp_tokenizer

REPO_ROOT = Path(__file__).resolve().parents[1]
ONTOLOGY_PATH = REPO_ROOT / "curator_data" / "subreddit_ontology.json"
PRESETS_DIR = REPO_ROOT / "presets"
FEED_NAME_RE = re.compile(r"^[a-z0-9_]{1,50}$")


class TestOntologyAndNormalization(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ontology = OntologyRepository.load(ONTOLOGY_PATH)

    def test_live_ontology_loads_292_subreddits(self) -> None:
        self.assertEqual(len(self.ontology), 292)
        self.assertEqual(len(self.ontology.domains), 17)
        self.assertEqual(self.ontology.canonical_name("askscience"), "AskScience")
        self.assertEqual(self.ontology.canonical_name("LOCALLLAMA"), "LocalLLaMA")

    def test_load_supports_list_fixture(self) -> None:
        payload = [
            {
                "name": "CustomSub",
                "category": "domain_priming",
                "domains": ["systems_engineering"],
                "estimated_daily_posts": 12.0,
                "signal_density": 0.9,
                "keywords": ["raft"],
                "ecosystems": ["rust"],
                "file_indicators": [".rs"],
                "related_subreddits": [],
                "description": "Custom fixture sub",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir) / "fixture_ont.json"
            tmp_path.write_text(json.dumps(payload), encoding="utf-8")
            repo = OntologyRepository.load(tmp_path)
            self.assertEqual(len(repo), 1)
            self.assertIn("customsub", repo)
            self.assertEqual(repo.canonical_name("customsub"), "CustomSub")

    def test_punctuated_tokens_and_aliases_preserved(self) -> None:
        preserved = [
            ".net",
            "async/await",
            "c#",
            "c++",
            "c++20",
            "c++23",
            "ci/cd",
            "core.async",
            "data.table",
            "gnu/linux",
            "http/3",
            "lazy.nvim",
            "llama.cpp",
            "m&a",
            "node.js",
            "next.js",
            "vue.js",
            "nuxt.js",
            "d3.js",
            "three.js",
            "pub/sub",
            "sdr++",
            "span<t>",
            "tcp/ip",
            "io_uring",
            "scikit-learn",
        ]
        for tok in preserved:
            self.assertEqual(canonicalize_token(tok), tok, f"Failed to preserve {tok}")

        self.assertEqual(canonicalize_token("k8s"), "kubernetes")
        self.assertEqual(canonicalize_token("golang"), "go")
        self.assertEqual(canonicalize_token("postgres"), "postgresql")
        self.assertEqual(canonicalize_token("nodejs"), "node.js")
        self.assertEqual(canonicalize_token("llamacpp"), "llama.cpp")

        toks = dict(tokenize_technical_text("Using node.js, llama.cpp, C++20, and .NET."))
        self.assertIn("node.js", toks)
        self.assertIn("llama.cpp", toks)
        self.assertIn("c++20", toks)
        self.assertIn(".net", toks)

    def test_legacy_curation_manifest_normalization(self) -> None:
        legacy = {
            "version": "0.9",
            "name": "Legacy Diet",
            "metadata": {
                "cognitive_distribution": {
                    "aesthetic_leisure_pct": 40,
                    "cognitive_curiosity_pct": 35,
                    "systems_priming_pct": 25,
                }
            },
            "anchor_subreddits": [
                {"name": "unixporn", "category": "aesthetic_leisure"},
                {"name": "askscience", "category": "cognitive_curiosity"},
            ],
            "tier1_systems_subreddits": [
                {
                    "name": "databasedevelopment",
                    "category": "high_signal_systems_priming",
                },
                "postgresql",
            ],
            "custom_feeds": [
                {
                    "feed_name": "Systems-Core!",
                    "subreddits": ["kernel", "experienceddevs"],
                }
            ],
        }
        norm = normalize_manifest(legacy, self.ontology)
        self.assertIn("golden_ratio_distribution", norm)
        self.assertEqual(
            norm["golden_ratio_distribution"]["domain_priming_target_pct"], 25
        )
        self.assertEqual(
            [s["name"] for s in norm["anchor_subreddits"]],
            ["unixporn", "AskScience"],
        )
        self.assertEqual(
            [s["name"] for s in norm["domain_priming_subreddits"]],
            ["databasedevelopment", "PostgreSQL"],
        )
        self.assertTrue(
            all(
                s["category"] == "domain_priming"
                for s in norm["domain_priming_subreddits"]
            )
        )
        self.assertEqual(norm["custom_feeds"][0]["feed_name"], "systems_core")
        self.assertEqual(
            norm["custom_feeds"][0]["subreddits"], ["kernel", "ExperiencedDevs"]
        )

    def test_manifest_normalization_preserves_explicit_category_and_hardens_inputs(self) -> None:
        raw = {
            "name": "Hardened Manifest",
            "anchor_subreddits": [
                {"name": "r/unixporn", "category": "aesthetic_leisure"},
                {"name": "/r/askscience/", "category": "cognitive_curiosity"},
            ],
            "domain_priming_subreddits": [
                {"name": "r/neuroscience", "category": "domain_priming"},
                {"name": "UnixPorn", "category": "domain_priming"},
                {"name": "r/kernel", "category": "invalid_category_xyz"},
            ],
            "custom_feeds": [
                {"feed_name": "Systems Focus", "subreddits": ["r/rust", "kernel"]},
                {"feed_name": "Systems-Focus", "subreddits": ["cpp"]},
            ],
        }
        norm = normalize_manifest(raw, self.ontology)
        self.assertEqual(
            [s["name"] for s in norm["anchor_subreddits"]],
            ["unixporn", "AskScience"],
        )
        # neuroscience preserves explicit valid domain_priming; unixporn deduped (anchor wins);
        # kernel falls back to ontology category ("domain_priming") on invalid category
        priming_by_name = {s["name"]: s["category"] for s in norm["domain_priming_subreddits"]}
        self.assertEqual(priming_by_name, {"neuroscience": "domain_priming", "kernel": "domain_priming"})
        self.assertEqual(
            [f["feed_name"] for f in norm["custom_feeds"]],
            ["systems_focus", "systems_focus_2"],
        )
        self.assertEqual(norm["custom_feeds"][0]["subreddits"], ["rust", "kernel"])

        # Non-list field guards do not iterate characters of strings
        malformed = {
            "anchor_subreddits": "unixporn",
            "domain_priming_subreddits": 123,
            "custom_feeds": {"feed_name": "bad"},
        }
        norm_bad = normalize_manifest(malformed, self.ontology)
        self.assertEqual(norm_bad["anchor_subreddits"], [])
        self.assertEqual(norm_bad["domain_priming_subreddits"], [])
        self.assertEqual(norm_bad["custom_feeds"], [])

    def test_validate_manifest_reports_errors_warnings_and_summary(self) -> None:
        valid_preset = json.loads((PRESETS_DIR / "cognitive_science.json").read_text(encoding="utf-8"))
        res_ok = validate_manifest(valid_preset, self.ontology)
        self.assertTrue(res_ok["valid"])
        self.assertEqual(res_ok["errors"], [])
        self.assertEqual(res_ok["summary"]["pillar_counts"]["domain_priming"], 8)

        res_bad = validate_manifest({"anchor_subreddits": "not-a-list"}, self.ontology)
        self.assertFalse(res_bad["valid"])
        self.assertTrue(any("anchor_subreddits" in e for e in res_bad["errors"]))

        res_warn = validate_manifest(
            {
                "anchor_subreddits": [{"name": "unixporn", "category": "aesthetic_leisure"}],
                "domain_priming_subreddits": [
                    {"name": "unixporn", "category": "domain_priming"},
                    {"name": "brand_new_unrecognized_sub_xyz", "category": "domain_priming"},
                ],
                "custom_feeds": [
                    {"feed_name": "dup_feed", "subreddits": ["rust"]},
                    {"feed_name": "dup-feed", "subreddits": ["python"]},
                ],
            },
            self.ontology,
        )
        self.assertTrue(res_warn["valid"])
        self.assertTrue(any("Duplicate" in w for w in res_warn["warnings"]))
        self.assertTrue(any("Colliding" in w for w in res_warn["warnings"]))
        self.assertTrue(any("unrecognized" in w for w in res_warn["warnings"]))

    def test_tokenizer_unified_between_nlp_and_engine(self) -> None:
        self.assertIs(PROTECTED_SHORT_SYMBOLS, nlp_tokenizer.PROTECTED_SHORT_SYMBOLS)
        self.assertIs(ALL_STOPWORDS, nlp_tokenizer.ALL_STOPWORDS)
        self.assertIs(tokenize_technical_text, nlp_tokenizer.tokenize_technical_text)

    def test_pyproject_pep420_packaging_discovers_presets_and_curator_data(self) -> None:
        pyproject_data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        find_cfg = pyproject_data["tool"]["setuptools"]["packages"]["find"]
        pkg_data = pyproject_data["tool"]["setuptools"]["package-data"]
        self.assertTrue(find_cfg.get("namespaces"))
        self.assertIn("curator_data*", find_cfg["include"])
        self.assertIn("presets*", find_cfg["include"])
        self.assertEqual(pkg_data["curator_data"], ["*.json"])
        self.assertEqual(pkg_data["presets"], ["*.json"])

        discovered = setuptools.PEP420PackageFinder.find(
            where=str(REPO_ROOT),
            include=find_cfg["include"],
        )
        self.assertIn("curator_data", discovered)
        self.assertIn("presets", discovered)
        self.assertIn("rcurator", discovered)
        self.assertIn("rcurator.studio.static", discovered)


class TestLexicalAndGraphScoring(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ontology = OntologyRepository.load(ONTOLOGY_PATH)
        cls.lexical = LexicalScorer(cls.ontology)
        cls.ppr = BipartitePPRScorer(cls.ontology, cls.lexical)

    def test_eq1_multi_source_synergy_vector(self) -> None:
        evidences = [
            {"term": "rust", "weight": 2.0, "source_type": "workspace"},
            {"term": "rust", "weight": 2.0, "source_type": "resume"},
            {"term": "rust", "weight": 2.0, "source_type": "github"},
            {"term": "python", "weight": 2.0, "source_type": "workspace"},
        ]
        qp = build_query_vector(evidences)
        # rust corroborated across 3 sources should receive synergy 1 + 0.25*(3-1) = 1.5x
        self.assertIn("rust", qp.weights)
        self.assertAlmostEqual(
            qp.weights["rust"], (1.0 + 1.0 + 0.9) * 1.5, places=6
        )
        self.assertAlmostEqual(qp.weights["python"], 1.0, places=6)

    def test_ppr_activates_non_lexically_mentioned_related_subreddits(self) -> None:
        ev = [
            {
                "term": "pyarrow",
                "weight": 3.5,
                "source_type": "workspace",
                "source_detail": "pyproject.toml",
            },
            {
                "term": "parquet",
                "weight": 3.2,
                "source_type": "workspace",
                "source_detail": "etl.py",
            },
        ]
        lex_res = self.lexical.score(ev)
        ppr_res = self.ppr.score(lex_res)

        # duckdb lexically matches pyarrow & parquet; databasedevelopment does NOT
        self.assertGreater(lex_res.lexical_scores["duckdb"], 0.8)
        self.assertEqual(lex_res.lexical_scores["databasedevelopment"], 0.0)

        # PPR must propagate activation to databasedevelopment and explain the bridge
        self.assertGreater(ppr_res.ppr_norm["databasedevelopment"], 0.03)
        self.assertFalse(ppr_res.cold_start)
        bridges = ppr_res.graph_bridges["databasedevelopment"]
        self.assertTrue(any("duckdb" in b for b in bridges), f"Unexpected bridges: {bridges}")

    def test_cold_start_zero_evidence_uses_quality_prior(self) -> None:
        lex_res = self.lexical.score([])
        ppr_res = self.ppr.score(lex_res)

        self.assertTrue(ppr_res.cold_start)
        self.assertEqual(sum(lex_res.lexical_scores.values()), 0.0)
        self.assertGreater(max(ppr_res.ppr_norm.values()), 0.99)
        self.assertTrue(all(v > 0.0 for v in ppr_res.ppr_raw.values()))


class TestGoldenRatioOptimizerAndPipeline(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ontology = OntologyRepository.load(ONTOLOGY_PATH)
        cls.generator = AutoPresetGenerator(cls.ontology)

    def test_multi_source_systems_ml_cogsci_ricing_profile(self) -> None:
        evidences = [
            {"term": "rust", "weight": 3.5, "source_type": "workspace", "source_detail": "Cargo.toml"},
            {"term": "rocksdb", "weight": 3.0, "source_type": "workspace", "source_detail": "Cargo.toml"},
            {"term": "ebpf", "weight": 3.2, "source_type": "github", "source_detail": "repo:kernel-probe"},
            {"term": "pytorch", "weight": 3.5, "source_type": "resume", "source_detail": "Skills"},
            {"term": "llama.cpp", "weight": 3.0, "source_type": "resume", "source_detail": "Projects"},
            {"term": "hyprland", "weight": 2.8, "source_type": "workspace", "source_detail": "hyprland.conf"},
            {"term": "predictive processing", "weight": 2.5, "source_type": "query", "source_detail": "query"},
        ]
        manifest = self.generator.generate(
            evidences, name="Systems ML CogSci Diet", tier1_count=18
        )

        # V1 & V2 keys present
        for key in (
            "version",
            "name",
            "description",
            "feed_mode",
            "golden_ratio_distribution",
            "anchor_subreddits",
            "domain_priming_subreddits",
            "custom_feeds",
            "curation_provenance",
        ):
            self.assertIn(key, manifest)

        tier1 = manifest["anchor_subreddits"] + manifest["domain_priming_subreddits"]
        self.assertEqual(len(tier1), 18)

        prov = manifest["curation_provenance"]
        self.assertEqual(
            prov["algorithm"], "bm25f_tfidf_bipartite_ppr_velocity_gr_v2"
        )
        self.assertEqual(
            sorted(prov["sources_used"]), ["github", "query", "resume", "workspace"]
        )

        health = prov["diet_health"]
        self.assertLessEqual(health["golden_ratio_tvd_drift"], 0.08)
        self.assertGreaterEqual(health["golden_ratio_fidelity_score"], 92.0)
        self.assertLessEqual(health["max_subreddit_dominance_pct"], 50.0)

        # Tier 2 custom feeds: 1-3 valid private feeds <= 100 subs each
        feeds = manifest["custom_feeds"]
        self.assertGreaterEqual(len(feeds), 1)
        self.assertLessEqual(len(feeds), 3)
        all_t2_subs = set()
        for f in feeds:
            self.assertRegex(f["feed_name"], FEED_NAME_RE)
            self.assertEqual(f["visibility"], "private")
            self.assertLessEqual(len(f["subreddits"]), 100)
            all_t2_subs.update(f["subreddits"])

        # High-velocity LocalLLaMA (180/day) should be routed to Tier 2 custom feed
        tier1_names = {s["name"] for s in tier1}
        self.assertIn("LocalLLaMA", all_t2_subs)
        self.assertNotIn("LocalLLaMA", tier1_names)

        # Explanations schema check
        explanations = prov["explanations"]
        for sname in tier1_names:
            exp = explanations[sname]
            self.assertIn(exp["tier"], ("tier1_following", "both"))
            self.assertIn("matched_terms", exp)
            self.assertIn("graph_bridges", exp)
            self.assertIn("routing_reason", exp)

    def test_small_k_tier1_count_3_and_invalid_k_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.generator.generate([], tier1_count=2)

        manifest = self.generator.generate(
            [{"term": "ebpf", "weight": 3.0, "source_type": "query"}], tier1_count=3
        )
        tier1 = manifest["anchor_subreddits"] + manifest["domain_priming_subreddits"]
        self.assertEqual(len(tier1), 3)
        cats = {s["category"] for s in tier1}
        self.assertEqual(cats, set(CATEGORIES))
        health = manifest["curation_provenance"]["diet_health"]
        self.assertLessEqual(health["max_subreddit_dominance_pct"], 50.0)
        self.assertGreaterEqual(health["golden_ratio_tvd_drift"], 0.0)
        self.assertLessEqual(health["golden_ratio_tvd_drift"], 1.0)

    def test_cold_start_pipeline_stability(self) -> None:
        manifest = self.generator.generate([], tier1_count=18)
        health = manifest["curation_provenance"]["diet_health"]
        self.assertEqual(manifest["curation_provenance"]["sources_used"], [])
        self.assertLessEqual(health["golden_ratio_tvd_drift"], 0.05)
        self.assertLessEqual(health["max_subreddit_dominance_pct"], 50.0)

    def test_online_candidates_filtering_and_enrichment(self) -> None:
        online = [
            {
                "name": "nsfw_bad_sub",
                "over18": True,
                "subscribers": 500000,
                "public_description": "rust systems kernel",
            },
            {
                "name": "tiny_sub",
                "over18": False,
                "subscribers": 400,
                "public_description": "rust systems kernel",
            },
            {
                "name": "ZigKernelDev",
                "over18": False,
                "subscribers": 18000,
                "title": "Zig Kernel and Bare Metal Systems",
                "public_description": "zig osdev kernel bare metal systems",
            },
        ]
        manifest = self.generator.generate(
            [{"term": "zig", "weight": 4.0, "source_type": "workspace"}],
            tier1_count=18,
            online_candidates=online,
        )
        all_names = {
            s["name"]
            for s in manifest["anchor_subreddits"] + manifest["domain_priming_subreddits"]
        }
        for f in manifest["custom_feeds"]:
            all_names.update(f["subreddits"])

        self.assertNotIn("nsfw_bad_sub", all_names)
        self.assertNotIn("tiny_sub", all_names)
        self.assertIn("ZigKernelDev", all_names)

    def test_dominance_cap_enforced_under_high_velocity_inputs(self) -> None:
        opt = GoldenRatioOptimizer(self.ontology)
        lex = {r.name: 0.0 for r in self.ontology.all_subreddits()}
        ppr = {r.name: 0.0 for r in self.ontology.all_subreddits()}
        # Heavily spike LocalLLaMA (180 posts/day) and unixporn (95 posts/day)
        fused = {r.name: 0.01 for r in self.ontology.all_subreddits()}
        fused["LocalLLaMA"] = 10.0
        fused["unixporn"] = 8.0
        res = opt.optimize(fused, lex, ppr, tier1_count=6)
        self.assertLessEqual(res.max_dominance, DOMINANCE_HARD_CAP + 1e-9)
        self.assertGreaterEqual(
            res.final_relevance_sum + 1e-9, 0.95 * res.greedy_relevance_sum
        )

    def test_custom_feed_partitioning_respects_100_sub_limit(self) -> None:
        from rcurator.engine.ontology import SubredditRecord
        from rcurator.engine.optimizer import CandidateScore

        opt = GoldenRatioOptimizer(self.ontology)
        cands = [
            CandidateScore(
                record=SubredditRecord(
                    name=f"domsub_{i}",
                    category="domain_priming",
                    domains=("systems_engineering",),
                ),
                final_relevance=1.0 - i * 0.001,
                pillar_norm_relevance=1.0,
                lexical_score=1.0,
                pagerank_score=1.0,
            )
            for i in range(105)
        ]
        feeds = opt._build_custom_feeds(cands)
        self.assertEqual(len(feeds), 2)
        self.assertEqual(len(feeds[0]["subreddits"]), 100)
        self.assertEqual(len(feeds[1]["subreddits"]), 5)
        for f in feeds:
            self.assertRegex(f["feed_name"], FEED_NAME_RE)
        self.assertEqual(feeds[0]["display_name"], "Systems Engineering")
        self.assertEqual(feeds[1]["display_name"], "Systems Engineering (2)")

    def test_custom_feed_display_name_numbering_on_sanitized_collision(self) -> None:
        from rcurator.engine.ontology import SubredditRecord
        from rcurator.engine.optimizer import CandidateScore

        opt = GoldenRatioOptimizer(self.ontology)
        cands = [
            CandidateScore(
                record=SubredditRecord(
                    name="sub_alpha",
                    category="domain_priming",
                    domains=("foo-bar",),
                ),
                final_relevance=2.0,
                pillar_norm_relevance=1.0,
                lexical_score=1.0,
                pagerank_score=1.0,
            ),
            CandidateScore(
                record=SubredditRecord(
                    name="sub_beta",
                    category="domain_priming",
                    domains=("foo_bar",),
                ),
                final_relevance=1.0,
                pillar_norm_relevance=1.0,
                lexical_score=1.0,
                pagerank_score=1.0,
            ),
        ]
        feeds = opt._build_custom_feeds(cands)
        self.assertEqual(len(feeds), 2)
        self.assertEqual([f["feed_name"] for f in feeds], ["foo_bar", "foo_bar_2"])
        self.assertEqual(feeds[0]["display_name"], "Foo-Bar")
        self.assertEqual(feeds[1]["display_name"], "Foo Bar")

    def test_online_records_filter_non_ontology_bigrams(self) -> None:
        records = _build_online_records(
            [
                {
                    "name": "r/TypeTheoryLab",
                    "subscribers": 5000,
                    "title": "Arbitrary words here",
                    "public_description": "type theory discussions and random adjacent phrases",
                }
            ],
            self.ontology,
        )
        self.assertEqual(len(records), 1)
        kw = set(records[0].keywords)
        self.assertIn("type theory", kw)
        self.assertNotIn("arbitrary words", kw)
        self.assertNotIn("random adjacent", kw)


class TestAuditorAndPresetMixer(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ontology = OntologyRepository.load(ONTOLOGY_PATH)
        cls.auditor = FeedHealthAuditor(cls.ontology)
        cls.mixer = PresetMixer(cls.ontology, PRESETS_DIR)

    def test_all_17_presets_audit_cleanly(self) -> None:
        preset_files = sorted(PRESETS_DIR.glob("*.json"))
        self.assertEqual(len(preset_files), 17)
        for pfile in preset_files:
            data = json.loads(pfile.read_text(encoding="utf-8"))
            report = self.auditor.audit_manifest(data)
            self.assertEqual(report["unrecognized_subreddits"], [], pfile.name)
            for cat in CATEGORIES:
                self.assertGreaterEqual(
                    report["pillar_counts"][cat],
                    1,
                    f"{pfile.name} missing pillar {cat}",
                )
            self.assertGreaterEqual(
                report["golden_ratio_fidelity_score"],
                75.0,
                f"{pfile.name} low fidelity {report['golden_ratio_fidelity_score']}",
            )
            self.assertGreaterEqual(report["golden_ratio_tvd_drift"], 0.0)
            self.assertLessEqual(report["golden_ratio_tvd_drift"], 1.0)
            self.assertGreaterEqual(report["golden_ratio_fidelity_score"], 0.0)
            self.assertLessEqual(report["golden_ratio_fidelity_score"], 100.0)
            self.assertGreaterEqual(report["shannon_domain_entropy_norm"], 0.0)
            self.assertLessEqual(report["shannon_domain_entropy_norm"], 1.0)
            self.assertGreaterEqual(report["gini_velocity_concentration"], 0.0)
            self.assertLessEqual(report["gini_velocity_concentration"], 1.0)
            self.assertGreaterEqual(report["composite_health_score"], 0.0)
            self.assertLessEqual(report["composite_health_score"], 100.0)

    def test_simplex_bounds_on_extreme_single_pillar_inputs(self) -> None:
        # 100% domain_priming feed vs (40, 35, 25) target
        report_dom = self.auditor.audit_live(
            ["databasedevelopment", "LocalLLaMA", "kernel"], target_ratio=(40, 35, 25)
        )
        self.assertAlmostEqual(report_dom["golden_ratio_tvd_drift"], 0.75, places=6)
        self.assertAlmostEqual(report_dom["golden_ratio_fidelity_score"], 25.0, places=2)
        self.assertGreaterEqual(report_dom["golden_ratio_tvd_drift"], 0.0)
        self.assertLessEqual(report_dom["golden_ratio_tvd_drift"], 1.0)

        # 100% aesthetic_leisure feed
        report_aes = self.auditor.audit_live(
            ["unixporn", "linux"], target_ratio=(40, 35, 25)
        )
        self.assertAlmostEqual(report_aes["golden_ratio_tvd_drift"], 0.60, places=6)
        self.assertAlmostEqual(report_aes["golden_ratio_fidelity_score"], 40.0, places=2)

        # TVD helper direct bound check
        self.assertAlmostEqual(
            total_variation_drift(
                {"aesthetic_leisure": 1.0, "cognitive_curiosity": 0.0, "domain_priming": 0.0},
                {"aesthetic_leisure": 0.0, "cognitive_curiosity": 0.0, "domain_priming": 1.0},
            ),
            1.0,
        )

    def test_audit_live_handles_unrecognized_and_empty(self) -> None:
        empty = self.auditor.audit_live([])
        self.assertEqual(empty["subreddit_count"], 0)
        self.assertEqual(empty["golden_ratio_tvd_drift"], 1.0)
        self.assertEqual(empty["composite_health_score"], 0.0)

        mixed = self.auditor.audit_live(["unixporn", "not_a_real_sub_xyz", "askscience"])
        self.assertEqual(mixed["unrecognized_subreddits"], ["not_a_real_sub_xyz"])
        self.assertEqual(mixed["subreddit_count"], 3)
        self.assertGreaterEqual(mixed["golden_ratio_tvd_drift"], 0.0)
        self.assertLessEqual(mixed["golden_ratio_tvd_drift"], 1.0)

        all_unrec = self.auditor.audit_live(["not_a_real_sub_1", "not_a_real_sub_2"])
        self.assertLessEqual(all_unrec["golden_ratio_fidelity_score"], 0.0)
        self.assertEqual(all_unrec["composite_health_score"], 0.0)

        # Explicit manifest category overrides ontology category in audit_manifest, not audit_live
        explicit_manifest = {
            "anchor_subreddits": [{"name": "unixporn", "category": "aesthetic_leisure"}],
            "domain_priming_subreddits": [{"name": "neuroscience", "category": "domain_priming"}],
        }
        rep_manifest = self.auditor.audit_manifest(explicit_manifest)
        self.assertEqual(rep_manifest["pillar_counts"]["domain_priming"], 1)
        rep_live = self.auditor.audit_live(["unixporn", "neuroscience"])
        self.assertEqual(rep_live["pillar_counts"]["cognitive_curiosity"], 1)
        self.assertEqual(rep_live["pillar_counts"]["domain_priming"], 0)

    def test_preset_mixer_convex_blend_and_validation(self) -> None:
        mixed = self.mixer.mix(
            {"systems_engineering": 0.6, "machine_learning": 0.4},
            target_ratio=(40, 35, 25),
            tier1_count=18,
        )
        prov = mixed["curation_provenance"]
        self.assertEqual(prov["sources_used"], ["preset_mixer"])
        health = prov["diet_health"]
        self.assertLessEqual(health["golden_ratio_tvd_drift"], 0.05)
        self.assertGreaterEqual(health["golden_ratio_fidelity_score"], 95.0)
        self.assertLessEqual(health["max_subreddit_dominance_pct"], 50.0)
        self.assertGreaterEqual(len(mixed["custom_feeds"]), 1)

        with self.assertRaises(ValueError):
            self.mixer.mix({})
        with self.assertRaises(ValueError):
            self.mixer.mix({"../curator_data/subreddit_ontology": 1.0})
        with self.assertRaises(FileNotFoundError):
            self.mixer.mix({"nonexistent_preset_xyz": 1.0})

    def test_auto_preset_generator_reuses_base_scorers_deterministically(self) -> None:
        gen = AutoPresetGenerator(self.ontology)
        self.assertIsNone(gen._base_lexical_scorer)
        first = gen.generate(["rust compilers llvm ebpf"], target_ratio=(40, 35, 25), tier1_count=18)
        lex_ref = gen._base_lexical_scorer
        ppr_ref = gen._base_ppr_scorer
        self.assertIsNotNone(lex_ref)
        self.assertIsNotNone(ppr_ref)

        second = gen.generate(["rust compilers llvm ebpf"], target_ratio=(40, 35, 25), tier1_count=18)
        self.assertIs(gen._base_lexical_scorer, lex_ref)
        self.assertIs(gen._base_ppr_scorer, ppr_ref)
        self.assertEqual(first, second)

        # Online candidate extension must not mutate cached base ontology scorers
        extended = gen.generate(
            ["rust compilers llvm ebpf"],
            target_ratio=(40, 35, 25),
            tier1_count=18,
            online_candidates=[
                {
                    "name": "CustomOnlineCompilerLab",
                    "title": "Compiler Research",
                    "public_description": "LLVM MLIR Rust compilers",
                    "subscribers": 8000,
                    "over18": False,
                }
            ],
        )
        self.assertIs(gen._base_lexical_scorer, lex_ref)
        self.assertEqual(len(gen.ontology), 292)
        self.assertEqual(extended["version"], "2.0.0")

    def test_velocity_optimizer_outperforms_naive_topk_baseline(self) -> None:
        gen = AutoPresetGenerator(self.ontology)
        query = "pytorch transformers cuda triton quantization llama.cpp mlops"
        optimized = gen.generate([query], target_ratio=(40, 35, 25), tier1_count=18)
        opt_health = optimized["curation_provenance"]["diet_health"]

        # Naive Top-18 by fused relevance ignoring velocity simplex constraints
        lex = LexicalScorer(self.ontology)
        lres = lex.score([{"term": t, "weight": 1.0, "source_type": "query"} for t in query.split()])
        gres = BipartitePPRScorer(self.ontology, lex).score(lres)
        top18_naive = [
            name
            for name, _ in sorted(
                gres.fused_relevance.items(), key=lambda kv: (-kv[1], kv[0])
            )[:18]
        ]
        naive_health = self.auditor.audit_live(top18_naive, target_ratio=(40, 35, 25))

        self.assertLess(
            opt_health["golden_ratio_tvd_drift"],
            naive_health["golden_ratio_tvd_drift"],
        )
        self.assertGreater(
            opt_health["golden_ratio_fidelity_score"],
            naive_health["golden_ratio_fidelity_score"] + 25.0,
        )
        self.assertGreater(
            opt_health["composite_health_score"],
            naive_health["composite_health_score"],
        )


class TestEngineEdgeCasesAndHardening(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ontology = OntologyRepository.load(ONTOLOGY_PATH)
        cls.generator = AutoPresetGenerator(cls.ontology)
        cls.auditor = FeedHealthAuditor(cls.ontology)
        cls.mixer = PresetMixer(cls.ontology, PRESETS_DIR)

    def test_empty_non_ascii_and_stopword_queries_fallback_cleanly(self) -> None:
        for query in ("", "   ", "日本語 プログラミング 🚀", "the and of for in"):
            manifest = self.generator.generate([query], tier1_count=12)
            tier1 = manifest["anchor_subreddits"] + manifest["domain_priming_subreddits"]
            self.assertEqual(len(tier1), 12)
            prov = manifest["curation_provenance"]
            self.assertTrue(prov["warnings"], f"Expected cold-start warning for query={query!r}")
            health = prov["diet_health"]
            self.assertGreaterEqual(health["golden_ratio_fidelity_score"], 90.0)
            self.assertLessEqual(health["max_subreddit_dominance_pct"], 50.0)

    def test_extreme_and_invalid_ratios_and_tier1_counts(self) -> None:
        from rcurator.engine.optimizer import normalize_target_ratio

        # Zero-sum & negative ratios clamp/fallback cleanly with warnings
        m_zero = self.generator.generate(["rust"], target_ratio=(0, 0, 0), tier1_count=9)
        self.assertEqual(
            m_zero["golden_ratio_distribution"],
            {
                "aesthetic_leisure_target_pct": 40.0,
                "cognitive_curiosity_target_pct": 35.0,
                "domain_priming_target_pct": 25.0,
            },
        )
        self.assertTrue(
            any("Zero-sum" in w for w in m_zero["curation_provenance"]["warnings"])
        )

        m_neg = self.generator.generate(["rust"], target_ratio=(-10, 50, 50), tier1_count=9)
        self.assertEqual(
            m_neg["golden_ratio_distribution"]["aesthetic_leisure_target_pct"], 0.0
        )
        self.assertTrue(
            any("Negative" in w for w in m_neg["curation_provenance"]["warnings"])
        )

        # Single-pillar extreme ratio (100, 0, 0) produces finite bounded metrics
        m_extreme = self.generator.generate(["rust"], target_ratio=(100, 0, 0), tier1_count=9)
        health = m_extreme["curation_provenance"]["diet_health"]
        self.assertTrue(0.0 <= health["golden_ratio_tvd_drift"] <= 1.0)
        self.assertTrue(0.0 <= health["golden_ratio_fidelity_score"] <= 100.0)

        # NaN / inf / bool / wrong-length ratios rejected
        for bad_ratio in (
            (float("nan"), 35, 25),
            (float("inf"), 35, 25),
            (True, 35, 25),
            (40, 60),
        ):
            with self.assertRaises(ValueError):
                normalize_target_ratio(bad_ratio)  # type: ignore[arg-type]

        # Huge tier1_count clamped to ontology size with warning
        m_huge = self.generator.generate(["rust"], tier1_count=9999)
        tier1_huge = m_huge["anchor_subreddits"] + m_huge["domain_priming_subreddits"]
        self.assertEqual(len(tier1_huge), len(self.ontology))
        self.assertTrue(
            any("clamped" in w for w in m_huge["curation_provenance"]["warnings"])
        )

        # Invalid tier1_count types rejected
        for bad_k in (2, 0, -5, True, "abc"):
            with self.assertRaises(ValueError):
                self.generator.generate(["rust"], tier1_count=bad_k)  # type: ignore[arg-type]

    def test_nan_inf_and_malformed_ontology_and_evidences_are_sanitized(self) -> None:
        import math
        from rcurator.engine.ontology import SubredditRecord

        rec = SubredditRecord.from_dict(
            "WeirdSub",
            {
                "name": "WeirdSub",
                "category": "custom_unknown_cat",
                "estimated_daily_posts": float("inf"),
                "signal_density": float("nan"),
                "subscribers": "not_an_int",
            },
        )
        self.assertTrue(math.isfinite(rec.velocity))
        self.assertEqual(rec.velocity, 20.0)
        self.assertEqual(rec.signal_density, 0.85)
        self.assertEqual(rec.subscribers, 0)

        # NaN / inf / negative / string evidence weights do not poison query vector
        qp = build_query_vector(
            [
                {"term": "rust", "weight": float("nan"), "source_type": "query"},
                {"term": "python", "weight": float("inf"), "source_type": "query"},
                {"term": "go", "weight": -5.0, "source_type": "query"},
                {"term": "linux", "weight": "bad", "source_type": "query"},
                {"term": "ebpf", "weight": 2.0, "source_type": "workspace"},
            ]
        )
        self.assertEqual(list(qp.weights.keys()), ["ebpf"])
        self.assertTrue(math.isfinite(qp.weights["ebpf"]))

        # Custom ontology with non-canonical category does not crash optimizer local search
        mini_ont = OntologyRepository(
            [
                SubredditRecord(name="SubA", category="aesthetic_leisure", estimated_daily_posts=10),
                SubredditRecord(name="SubB", category="cognitive_curiosity", estimated_daily_posts=10),
                SubredditRecord(name="SubC", category="domain_priming", estimated_daily_posts=10),
                SubredditRecord(name="SubD", category="weird_cat", estimated_daily_posts=10),
            ]
        )
        mini_gen = AutoPresetGenerator(mini_ont)
        mini_manifest = mini_gen.generate(["SubA"], tier1_count=3)
        self.assertEqual(
            len(mini_manifest["anchor_subreddits"] + mini_manifest["domain_priming_subreddits"]),
            3,
        )

    def test_analytics_and_validate_manifest_guard_nan_inf_and_null_inputs(self) -> None:
        import math
        from rcurator.analytics import _compute_gini

        self.assertEqual(_compute_gini([]), 0.0)
        self.assertEqual(_compute_gini([10.0]), 0.0)
        self.assertEqual(_compute_gini([0.0, 0.0, 0.0]), 0.0)
        g = _compute_gini([float("nan"), float("inf"), -5.0, 10.0, 30.0])
        self.assertTrue(math.isfinite(g) and 0.0 <= g <= 1.0)

        # validate_manifest rejects NaN, inf, and bool ratio values
        for bad_val in (float("nan"), float("inf"), "nan", True):
            res = validate_manifest(
                {
                    "golden_ratio_distribution": {
                        "aesthetic_leisure_target_pct": bad_val,
                        "cognitive_curiosity_target_pct": 35,
                        "domain_priming_target_pct": 25,
                    },
                    "anchor_subreddits": ["unixporn"],
                },
                self.ontology,
            )
            self.assertFalse(res["valid"], f"Expected invalid manifest for ratio={bad_val!r}")

        # audit_manifest falls back gracefully on corrupt ratio fields and emits warnings
        corrupt_manifest = {
            "golden_ratio_distribution": {
                "aesthetic_leisure_target_pct": "nan",
                "cognitive_curiosity_target_pct": None,
                "domain_priming_target_pct": -10,
            },
            "anchor_subreddits": [{"name": "unixporn", "category": "aesthetic_leisure"}],
            "domain_priming_subreddits": [{"name": "rust", "category": "domain_priming"}],
        }
        rep = self.auditor.audit_manifest(corrupt_manifest)
        self.assertTrue(math.isfinite(rep["composite_health_score"]))
        self.assertTrue(len(rep["warnings"]) >= 3)

        # audit_live ignores None/empty/non-string items cleanly
        live_rep = self.auditor.audit_live([None, "", "  ", "r/unixporn", True, {"bad": 1}])  # type: ignore[list-item]
        self.assertEqual(live_rep["subreddit_count"], 1)
        self.assertEqual(live_rep["unrecognized_subreddits"], [])

    def test_preset_mixer_edge_cases_and_invariants(self) -> None:
        # Invalid weights rejected
        for bad_weights in (
            {"systems_engineering": float("nan")},
            {"systems_engineering": float("inf")},
            {"systems_engineering": -0.5},
            {"systems_engineering": True},
            {"systems_engineering": "high"},
            {"systems_engineering": 0.0, "machine_learning": 0.0},
            {"": 1.0},
        ):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad_weights!r}"):
                self.mixer.mix(bad_weights)  # type: ignore[arg-type]

        # Duplicate preset keys (with/without .json) are merged with warning; zero-weight ignored with warning
        mixed = self.mixer.mix(
            {
                "systems_engineering": 0.4,
                "systems_engineering.json": 0.6,
                "machine_learning": 0.0,
            },
            tier1_count=12,
        )
        warns = mixed["curation_provenance"]["warnings"]
        self.assertTrue(any("Duplicate" in w for w in warns))
        self.assertTrue(any("zero-weight" in w for w in warns))
        self.assertEqual(
            len(mixed["anchor_subreddits"] + mixed["domain_priming_subreddits"]), 12
        )

        # Corrupt preset JSON raises ValueError with clear message
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            (pdir / "broken.json").write_text("{not valid json", encoding="utf-8")
            bad_mixer = PresetMixer(self.ontology, pdir)
            with self.assertRaises(ValueError) as ctx:
                bad_mixer.mix({"broken": 1.0})
            self.assertIn("corrupted", str(ctx.exception).lower())

    def test_auto_preset_generator_concurrent_cache_safety(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        gen = AutoPresetGenerator(self.ontology)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(gen.generate, ["rust ebpf kernel"], tier1_count=12)
                for _ in range(4)
            ]
            results = [f.result() for f in futs]
        for r in results[1:]:
            self.assertEqual(r, results[0])

    def test_rebalance_manifest_improves_drifted_and_dominant_presets_deterministically(self) -> None:
        import copy
        from rcurator.analytics import rebalance_manifest

        for preset_name in ("systems_engineering", "data_engineering_analytics"):
            raw = json.loads((PRESETS_DIR / f"{preset_name}.json").read_text(encoding="utf-8"))
            snapshot = copy.deepcopy(raw)
            res1 = rebalance_manifest(raw, self.ontology, max_swaps=4)
            res2 = rebalance_manifest(raw, self.ontology, max_swaps=4)

            # Input must never be mutated, and output must be 100% deterministic
            self.assertEqual(raw, snapshot)
            self.assertEqual(res1, res2)

            self.assertTrue(res1["improved"], preset_name)
            self.assertGreater(res1["score_delta"], 0.0)
            self.assertLess(res1["drift_delta"], 0.0)
            self.assertGreaterEqual(len(res1["changes"]), 1)
            self.assertLessEqual(len(res1["changes"]), 4)

            # Invariants: all 3 pillars non-empty, no duplicate Tier 1 subreddits
            after = res1["after"]
            for cat in CATEGORIES:
                self.assertGreaterEqual(after["pillar_counts"][cat], 1)
            tier1 = (
                res1["manifest"]["anchor_subreddits"]
                + res1["manifest"]["domain_priming_subreddits"]
            )
            names_lower = [s["name"].lower() for s in tier1]
            self.assertEqual(len(names_lower), len(set(names_lower)))

            # Every change entry matches documented schema
            for ch in res1["changes"]:
                self.assertIn(ch["action"], ("add", "swap", "demote_to_custom_feed"))
                self.assertIn("removed", ch)
                self.assertIn("added", ch)
                self.assertIn(ch["category"], CATEGORIES)
                self.assertTrue(ch["reason"])

    def test_rebalance_manifest_missing_pillar_healthy_custom_and_invalid_inputs(self) -> None:
        import math
        from rcurator.analytics import rebalance_manifest

        # 1. Missing cognitive_curiosity pillar (with 1 sub in each existing pillar) -> restores via 'add'
        missing_pillar = {
            "name": "Missing Pillar Diet",
            "anchor_subreddits": [{"name": "unixporn", "category": "aesthetic_leisure"}],
            "domain_priming_subreddits": [
                {"name": "kernel", "category": "domain_priming"},
            ],
            "custom_feeds": [],
        }
        res_add = rebalance_manifest(missing_pillar, self.ontology, max_swaps=3)
        self.assertTrue(res_add["improved"])
        self.assertGreaterEqual(res_add["after"]["pillar_counts"]["cognitive_curiosity"], 1)
        self.assertTrue(any(c["action"] == "add" for c in res_add["changes"]))

        # 2. Already-healthy manifest short-circuits without churn
        healthy_manifest = self.generator.generate(["rust compilers ebpf"], tier1_count=18)
        res_healthy = rebalance_manifest(healthy_manifest, self.ontology, max_swaps=4)
        self.assertIsInstance(res_healthy["improved"], bool)
        self.assertGreaterEqual(res_healthy["score_delta"], 0.0)
        if not res_healthy["improved"]:
            self.assertEqual(res_healthy["changes"], [])

        # 3. Mostly non-ontology custom manifest (each <=25% share) preserves custom subs and emits warning
        custom_manifest = {
            "name": "Custom Gardening Diet",
            "anchor_subreddits": [
                {"name": "custom_garden_1", "category": "aesthetic_leisure"},
                {"name": "custom_garden_2", "category": "aesthetic_leisure"},
                {"name": "custom_garden_3", "category": "cognitive_curiosity"},
                {"name": "custom_garden_4", "category": "cognitive_curiosity"},
            ],
            "domain_priming_subreddits": [
                {"name": "custom_garden_5", "category": "domain_priming"},
            ],
            "custom_feeds": [],
        }
        res_custom = rebalance_manifest(custom_manifest, self.ontology, max_swaps=2)
        self.assertTrue(any("non-ontology" in w for w in res_custom["warnings"]))
        custom_t1 = {
            s["name"]
            for s in res_custom["manifest"]["anchor_subreddits"]
            + res_custom["manifest"]["domain_priming_subreddits"]
        }
        self.assertTrue(
            {"custom_garden_1", "custom_garden_2", "custom_garden_3", "custom_garden_4", "custom_garden_5"}.issubset(custom_t1)
        )

        # 4. Invalid / NaN target_ratio falls back cleanly with warning and finite deltas
        res_nan = rebalance_manifest(
            missing_pillar,
            self.ontology,
            target_ratio=(float("nan"), 35, 25),
            max_swaps=2,
        )
        self.assertTrue(any("Invalid target_ratio" in w for w in res_nan["warnings"]))
        self.assertTrue(math.isfinite(res_nan["score_delta"]))
        self.assertTrue(math.isfinite(res_nan["drift_delta"]))

        # 5. max_swaps=0 returns unchanged manifest
        res_zero = rebalance_manifest(missing_pillar, self.ontology, max_swaps=0)
        self.assertFalse(res_zero["improved"])
        self.assertEqual(res_zero["changes"], [])

        # 6. Accepts raw list of SubredditRecord / dicts as ontology_records
        res_seq = rebalance_manifest(
            missing_pillar,
            ontology_records=self.ontology.all_subreddits()[:40],
            max_swaps=1,
        )
        self.assertIn("manifest", res_seq)

        # 7. Invalid manifest / max_swaps raise ValueError
        with self.assertRaises(ValueError):
            rebalance_manifest("not-a-dict")  # type: ignore[arg-type]
        for bad_swaps in (-1, True, "two"):
            with self.assertRaises(ValueError):
                rebalance_manifest(missing_pillar, self.ontology, max_swaps=bad_swaps)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
