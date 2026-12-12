"""End-to-end deterministic AutoPresetGenerator pipeline."""

from __future__ import annotations

import math
import threading
from typing import Any, Sequence

from rcurator.engine.explain import build_manifest_with_provenance
from rcurator.engine.graph import BipartitePPRScorer
from rcurator.engine.lexical import LexicalScorer
from rcurator.engine.ontology import (
    OntologyRepository,
    SubredditRecord,
    _safe_finite_float,
    _safe_nonneg_int,
    tokenize_technical_text,
)
from rcurator.engine.optimizer import GoldenRatioOptimizer

MIN_ONLINE_SUBSCRIBERS = 1500


def _normalize_evidences(
    evidences: Sequence[Any], known_phrases: frozenset[str]
) -> list[Any]:
    """Accept SignalEvidence objects, dicts, or raw query strings uniformly."""
    out: list[Any] = []
    for item in evidences:
        if isinstance(item, str):
            for tok, mult in tokenize_technical_text(
                item, known_phrases=known_phrases, include_subtokens=True, max_ngram=3
            ):
                out.append(
                    {
                        "term": tok,
                        "raw_term": tok,
                        "weight": 1.0 * mult,
                        "source_type": "query",
                        "source_detail": "query_text",
                        "signal_kind": "keyword",
                    }
                )
        else:
            out.append(item)
    return out


def _build_online_records(
    online_candidates: Sequence[dict[str, Any]] | None,
    ontology: OntologyRepository,
) -> list[SubredditRecord]:
    """Filter online Reddit search candidates (SFW, >= 1500 subscribers) into records."""
    if not online_candidates:
        return []

    extra: list[SubredditRecord] = []
    seen: set[str] = set()
    for raw in online_candidates:
        if not isinstance(raw, dict):
            continue
        if bool(raw.get("over18", False)):
            continue
        subs = _safe_nonneg_int(raw.get("subscribers"), 0)
        if subs < MIN_ONLINE_SUBSCRIBERS:
            continue

        raw_name = str(raw.get("name") or raw.get("display_name") or "").strip()
        if raw_name.startswith("/r/"):
            raw_name = raw_name[3:]
        elif raw_name.startswith("r/"):
            raw_name = raw_name[2:]
        raw_name = raw_name.strip("/")
        if not raw_name or raw_name in ontology or raw_name.lower() in seen:
            continue
        seen.add(raw_name.lower())

        title = str(raw.get("title") or "").strip()
        pub_desc = str(raw.get("public_description") or "").strip()
        combined_desc = f"{title}. {pub_desc}".strip(". ") or f"Online discovered r/{raw_name}"
        tokens = [
            tok
            for tok, _ in tokenize_technical_text(
                combined_desc,
                known_phrases=ontology.known_phrases,
                include_subtokens=False,
                max_ngram=2,
            )
        ]
        kw = tuple(dict.fromkeys(tokens))[:12]
        default_vel = min(60.0, max(5.0, subs / 5000.0))
        est_vel = _safe_finite_float(
            raw.get("estimated_daily_posts"), default_vel, min_val=0.5
        )
        sig_density = _safe_finite_float(
            raw.get("signal_density"), 0.76, min_val=0.1, max_val=1.0
        )

        extra.append(
            SubredditRecord(
                name=raw_name,
                category="domain_priming",
                domains=("domain_discovery",),
                estimated_daily_posts=max(0.5, est_vel),
                signal_density=max(0.1, min(1.0, sig_density)),
                keywords=kw,
                ecosystems=(),
                file_indicators=(),
                related_subreddits=(),
                description=combined_desc[:240],
                is_online_candidate=True,
                subscribers=subs,
            )
        )
    return extra


class AutoPresetGenerator:
    """Orchestrates lexical scoring, bipartite PPR, Golden Ratio optimization, and provenance."""

    def __init__(self, ontology: OntologyRepository | None = None) -> None:
        self.ontology = ontology or OntologyRepository.load()
        self._lock = threading.RLock()
        self._base_lexical_scorer: LexicalScorer | None = None
        self._base_ppr_scorer: BipartitePPRScorer | None = None
        self._base_optimizer: GoldenRatioOptimizer | None = None

    def _get_base_components(
        self,
    ) -> tuple[LexicalScorer, BipartitePPRScorer, GoldenRatioOptimizer]:
        """Lazily build and cache immutable base-ontology index, graph, and optimizer."""
        with self._lock:
            if self._base_lexical_scorer is None:
                self._base_lexical_scorer = LexicalScorer(self.ontology)
            if self._base_ppr_scorer is None:
                self._base_ppr_scorer = BipartitePPRScorer(
                    self.ontology, self._base_lexical_scorer
                )
            if self._base_optimizer is None:
                self._base_optimizer = GoldenRatioOptimizer(self.ontology)
            return self._base_lexical_scorer, self._base_ppr_scorer, self._base_optimizer

    def generate(
        self,
        evidences: Sequence[Any],
        name: str = "Auto-Generated Curation",
        target_ratio: tuple[int, int, int] = (40, 35, 25),
        tier1_count: int = 18,
        online_candidates: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        warnings: list[str] = []
        extra_records = _build_online_records(online_candidates, self.ontology)
        if extra_records:
            working_ont = self.ontology.extend_with(extra_records)
            lexical_scorer = LexicalScorer(working_ont)
            ppr_scorer = BipartitePPRScorer(working_ont, lexical_scorer)
            optimizer = GoldenRatioOptimizer(working_ont)
        else:
            working_ont = self.ontology
            lexical_scorer, ppr_scorer, optimizer = self._get_base_components()

        if isinstance(target_ratio, (tuple, list)) and len(target_ratio) == 3:
            try:
                raw_r = [float(x) for x in target_ratio]
                if all(math.isfinite(x) for x in raw_r):
                    if any(x < 0.0 for x in raw_r):
                        warnings.append(
                            "Negative target_ratio values were clamped to 0 before normalization."
                        )
                    if sum(max(0.0, x) for x in raw_r) <= 0.0:
                        warnings.append(
                            "Zero-sum target_ratio fell back to default Golden Ratio (40/35/25)."
                        )
            except (TypeError, ValueError):
                pass

        if not isinstance(tier1_count, bool):
            try:
                if int(tier1_count) > len(working_ont):
                    warnings.append(
                        f"Requested tier1_count ({tier1_count}) exceeds ontology size ({len(working_ont)}); clamped to {len(working_ont)}."
                    )
            except (TypeError, ValueError):
                pass

        norm_evidences = _normalize_evidences(evidences or (), working_ont.known_phrases)
        lexical_res = lexical_scorer.score(norm_evidences)
        graph_res = ppr_scorer.score(lexical_res)
        if graph_res.cold_start:
            if evidences:
                warnings.append(
                    "Input signals matched no ontology concepts; used cold-start quality prior."
                )
            else:
                warnings.append(
                    "No input signals provided; used cold-start quality prior."
                )

        opt_res = optimizer.optimize(
            fused_relevance=graph_res.fused_relevance,
            lexical_scores=lexical_res.lexical_scores,
            ppr_scores=graph_res.ppr_norm,
            target_ratio=target_ratio,
            tier1_count=tier1_count,
        )

        sources_str = (
            ", ".join(lexical_res.query_profile.sources_used)
            if lexical_res.query_profile.sources_used
            else "cold-start quality baseline"
        )
        description = (
            f"Deterministically curated Golden Ratio diet ({sources_str}) "
            f"optimizing velocity-weighted impression balance across {len(opt_res.tier1_subreddits)} Tier 1 communities."
        )

        return build_manifest_with_provenance(
            ontology=working_ont,
            opt=opt_res,
            lexical_res=lexical_res,
            graph_res=graph_res,
            name=name,
            description=description,
            warnings=warnings,
        )
