"""Information diet health auditor and rebalancing recommender."""

from __future__ import annotations

import copy
import math
from collections import defaultdict
from typing import Any, Sequence

from rcurator.engine.ontology import (
    CATEGORIES,
    OntologyRepository,
    SubredditRecord,
    _strip_r_prefix,
    normalize_manifest,
    sanitize_feed_name,
)
from rcurator.engine.optimizer import (
    MAX_CUSTOM_FEED_SUBS,
    normalize_target_ratio,
    total_variation_drift,
)

EPS: float = 1e-9
DEFAULT_UNRECOGNIZED_VELOCITY: float = 15.0
DEFAULT_UNRECOGNIZED_SIGNAL_DENSITY: float = 0.50


def _compute_gini(values: Sequence[float]) -> float:
    """Compute Gini concentration coefficient in [0.0, 1.0]."""
    n = len(values)
    if n <= 1:
        return 0.0
    clean_vals: list[float] = []
    for raw in values:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            v = 0.0
        if not math.isfinite(v) or v < 0.0:
            v = 0.0
        clean_vals.append(v)
    sorted_vals = sorted(clean_vals)
    total = sum(sorted_vals)
    if total <= 0.0 or not math.isfinite(total):
        return 0.0
    weighted_sum = sum((2 * (i + 1) - n - 1) * v for i, v in enumerate(sorted_vals))
    gini = weighted_sum / (n * total)
    if not math.isfinite(gini):
        return 0.0
    return max(0.0, min(1.0, gini))


class FeedHealthAuditor:
    """Deterministic auditor measuring Golden Ratio drift, entropy, Gini, and dominance."""

    def __init__(self, ontology: OntologyRepository | None = None) -> None:
        self.ontology = ontology or OntologyRepository.load()

    def audit_manifest(self, manifest: dict[str, Any]) -> dict[str, Any]:
        """Audit a v1/v2 or legacy curation manifest."""
        norm = normalize_manifest(manifest, self.ontology)
        ratio_dict = norm.get("golden_ratio_distribution", {})
        warnings: list[str] = []

        def _parse_ratio_val(key: str, default: float) -> float:
            raw = ratio_dict.get(key, default)
            if raw is None or isinstance(raw, bool):
                warnings.append(
                    f"Invalid golden_ratio_distribution.{key} ({raw!r}); using default {default:g}."
                )
                return default
            try:
                val = float(raw)
            except (TypeError, ValueError):
                warnings.append(
                    f"Non-numeric golden_ratio_distribution.{key} ({raw!r}); using default {default:g}."
                )
                return default
            if not math.isfinite(val) or val < 0.0:
                warnings.append(
                    f"Out-of-range golden_ratio_distribution.{key} ({raw!r}); using default {default:g}."
                )
                return default
            return val

        target_ratio = (
            _parse_ratio_val("aesthetic_leisure_target_pct", 40.0),
            _parse_ratio_val("cognitive_curiosity_target_pct", 35.0),
            _parse_ratio_val("domain_priming_target_pct", 25.0),
        )

        entries: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for item in norm.get("anchor_subreddits", []) + norm.get(
            "domain_priming_subreddits", []
        ):
            name = str(item.get("name", "")).strip()
            cat = str(item.get("category", "")).strip() or None
            if name and name.lower() not in seen:
                seen.add(name.lower())
                entries.append((name, cat))

        return self._evaluate_entries(
            entries, target_ratio=target_ratio, extra_warnings=warnings
        )

    def audit_live(
        self,
        subscribed_names: Sequence[str],
        target_ratio: tuple[float, float, float] | list[float] = (40, 35, 25),
    ) -> dict[str, Any]:
        """Audit a live list of subscribed subreddit names."""
        entries: list[tuple[str, str | None]] = []
        seen: set[str] = set()
        for raw in subscribed_names or ():
            if raw is None or isinstance(raw, (bool, dict, list)):
                continue
            name = _strip_r_prefix(str(raw))
            if name and name.lower() not in seen:
                seen.add(name.lower())
                entries.append((name, None))
        return self._evaluate_entries(entries, target_ratio=target_ratio)

    def _evaluate_entries(
        self,
        entries: Sequence[tuple[str, str | None]],
        target_ratio: tuple[float, float, float] | list[float],
        extra_warnings: Sequence[str] = (),
    ) -> dict[str, Any]:
        warnings = list(extra_warnings)
        try:
            tau = normalize_target_ratio(target_ratio)
        except ValueError as exc:
            warnings.append(
                f"Invalid target_ratio ({exc}); fell back to default Golden Ratio (40/35/25)."
            )
            tau = normalize_target_ratio((40, 35, 25))
        target_pct = {c: round(tau[c] * 100.0, 2) for c in CATEGORIES}

        if not entries:
            return {
                "subreddit_count": 0,
                "total_daily_velocity": 0.0,
                "target_distribution_pct": target_pct,
                "actual_velocity_distribution_pct": {c: 0.0 for c in CATEGORIES},
                "pillar_counts": {c: 0 for c in CATEGORIES},
                "golden_ratio_tvd_drift": 1.0,
                "golden_ratio_fidelity_score": 0.0,
                "shannon_domain_entropy_norm": 0.0,
                "gini_velocity_concentration": 0.0,
                "max_subreddit_dominance_pct": 0.0,
                "dominant_subreddit": None,
                "mean_signal_density": 0.0,
                "composite_health_score": 0.0,
                "unrecognized_subreddits": [],
                "warnings": warnings,
                "recommendations": [
                    "Feed is empty. Generate or apply a preset manifest to populate Tier 1 subscriptions."
                ],
                "per_subreddit_shares": [],
            }

        items: list[dict[str, Any]] = []
        unrecognized: list[str] = []
        pillar_counts: dict[str, int] = {c: 0 for c in CATEGORIES}
        pillar_vel: dict[str, float] = {c: 0.0 for c in CATEGORIES}
        domain_weights: dict[str, float] = defaultdict(float)

        total_velocity = 0.0
        weighted_signal_sum = 0.0

        for raw_name, fallback_cat in entries:
            rec = self.ontology.get(raw_name)
            explicit_cat = (
                "domain_priming"
                if fallback_cat == "high_signal_systems_priming"
                else fallback_cat
            )
            if rec is not None:
                cname = rec.name
                cat = explicit_cat if explicit_cat in CATEGORIES else rec.category
                vel = rec.velocity
                sig = rec.signal_density
                domains = rec.domains
            else:
                unrecognized.append(raw_name)
                cname = raw_name
                cat = explicit_cat if explicit_cat in CATEGORIES else "unrecognized"
                vel = DEFAULT_UNRECOGNIZED_VELOCITY
                sig = DEFAULT_UNRECOGNIZED_SIGNAL_DENSITY
                domains = ()

            total_velocity += vel
            weighted_signal_sum += vel * sig
            if cat in CATEGORIES:
                pillar_counts[cat] += 1
                pillar_vel[cat] += vel

            if domains:
                per_dom = vel / len(domains)
                for d in domains:
                    domain_weights[d] += per_dom

            items.append(
                {
                    "name": cname,
                    "category": cat,
                    "estimated_daily_posts": vel,
                    "signal_density": sig,
                }
            )

        denom_total = max(total_velocity, EPS)
        per_subreddit_shares: list[dict[str, Any]] = []
        max_dom_pct = 0.0
        dominant_sub: str | None = None

        for item in items:
            share_pct = 100.0 * (item["estimated_daily_posts"] / denom_total)
            if share_pct > max_dom_pct:
                max_dom_pct = share_pct
                dominant_sub = item["name"]
            per_subreddit_shares.append(
                {
                    "name": item["name"],
                    "category": item["category"],
                    "estimated_daily_posts": round(item["estimated_daily_posts"], 2),
                    "impression_share_pct": round(share_pct, 2),
                    "signal_density": round(item["signal_density"], 4),
                }
            )

        per_subreddit_shares.sort(
            key=lambda x: (-x["impression_share_pct"], x["name"])
        )

        # Simplex distribution over the 3 canonical pillars
        pillar_vel_total = sum(pillar_vel.values())
        if pillar_vel_total > 0.0:
            p_vel = {c: pillar_vel[c] / pillar_vel_total for c in CATEGORIES}
            actual_pct = {c: round(p_vel[c] * 100.0, 2) for c in CATEGORIES}
            tvd = total_variation_drift(p_vel, tau)
            fidelity = max(0.0, min(100.0, 100.0 * (1.0 - tvd)))
        else:
            p_vel = {c: 0.0 for c in CATEGORIES}
            actual_pct = {c: 0.0 for c in CATEGORIES}
            tvd = 1.0
            fidelity = 0.0

        # Normalized Shannon domain entropy across ontology domains
        n_domains = max(len(self.ontology.domains), len(domain_weights))
        dom_total = sum(domain_weights.values())
        if n_domains > 1 and dom_total > 0.0:
            entropy = 0.0
            for w in domain_weights.values():
                if w > 0.0:
                    p = w / dom_total
                    entropy -= p * math.log(p)
            shannon_norm = max(0.0, min(1.0, entropy / math.log(n_domains)))
        else:
            shannon_norm = 0.0

        gini = _compute_gini([x["estimated_daily_posts"] for x in items])
        mean_signal = max(0.0, min(1.0, weighted_signal_sum / denom_total))

        # Composite health score in [0, 100]
        dominance_health = max(0.0, 100.0 * (1.0 - max(0.0, max_dom_pct - 25.0) / 75.0))
        gini_health = 100.0 * (1.0 - gini)
        balance_health = 0.60 * dominance_health + 0.40 * gini_health
        unknown_penalty = min(15.0, 3.0 * len(unrecognized))

        if pillar_vel_total <= 0.0:
            composite = 0.0
        else:
            composite = (
                0.50 * fidelity
                + 0.25 * (100.0 * mean_signal)
                + 0.15 * balance_health
                + 0.10 * (100.0 * shannon_norm)
                - unknown_penalty
            )
            composite = max(0.0, min(100.0, composite))

        recommendations = self._build_recommendations(
            items=items,
            actual_pct=actual_pct,
            target_pct=target_pct,
            pillar_counts=pillar_counts,
            tvd=tvd,
            max_dom_pct=max_dom_pct,
            dominant_sub=dominant_sub,
            shannon_norm=shannon_norm,
            unrecognized=unrecognized,
        )

        return {
            "subreddit_count": len(items),
            "total_daily_velocity": round(total_velocity, 2),
            "target_distribution_pct": target_pct,
            "actual_velocity_distribution_pct": actual_pct,
            "pillar_counts": pillar_counts,
            "golden_ratio_tvd_drift": round(tvd, 6),
            "golden_ratio_fidelity_score": round(fidelity, 2),
            "shannon_domain_entropy_norm": round(shannon_norm, 6),
            "gini_velocity_concentration": round(gini, 6),
            "max_subreddit_dominance_pct": round(max_dom_pct, 2),
            "dominant_subreddit": dominant_sub,
            "mean_signal_density": round(mean_signal, 4),
            "composite_health_score": round(composite, 2),
            "unrecognized_subreddits": unrecognized,
            "warnings": warnings,
            "recommendations": recommendations,
            "per_subreddit_shares": per_subreddit_shares,
        }

    def _build_recommendations(
        self,
        items: list[dict[str, Any]],
        actual_pct: dict[str, float],
        target_pct: dict[str, float],
        pillar_counts: dict[str, int],
        tvd: float,
        max_dom_pct: float,
        dominant_sub: str | None,
        shannon_norm: float,
        unrecognized: list[str],
    ) -> list[str]:
        recs: list[str] = []

        for cat in CATEGORIES:
            if pillar_counts.get(cat, 0) == 0:
                recs.append(
                    f"Missing '{cat}' pillar in Tier 1; add moderate-velocity '{cat}' communities to restore cognitive balance."
                )

        if max_dom_pct > 25.0 and dominant_sub:
            recs.append(
                f"r/{dominant_sub} accounts for {max_dom_pct:.1f}% of daily post velocity (>25% cap); consider moving it to a Tier 2 custom feed."
            )

        dom_diff = actual_pct["domain_priming"] - target_pct["domain_priming"]
        if dom_diff > 6.0:
            dom_subs = [x for x in items if x["category"] == "domain_priming"]
            if dom_subs:
                top_dom = max(dom_subs, key=lambda x: x["estimated_daily_posts"])
                recs.append(
                    f"domain_priming velocity is +{dom_diff:.1f}% above target; offload high-velocity r/{top_dom['name']} ({top_dom['estimated_daily_posts']:.0f} posts/day) to a private custom feed."
                )

        aes_diff = actual_pct["aesthetic_leisure"] - target_pct["aesthetic_leisure"]
        if aes_diff < -6.0:
            recs.append(
                f"aesthetic_leisure velocity is {aes_diff:.1f}% below target; add a healthy aesthetic anchor (e.g. unixporn, Fedora, or commandline)."
            )

        cog_diff = actual_pct["cognitive_curiosity"] - target_pct["cognitive_curiosity"]
        if cog_diff < -6.0:
            recs.append(
                f"cognitive_curiosity velocity is {cog_diff:.1f}% below target; add reflective communities (e.g. AskHistorians, DepthHub, or cogsci)."
            )

        if unrecognized:
            sample = ", ".join(f"r/{u}" for u in unrecognized[:5])
            recs.append(
                f"{len(unrecognized)} subreddit(s) not in curated ontology ({sample}); velocity/signal defaults were estimated."
            )

        if shannon_norm < 0.35 and len(items) >= 6:
            recs.append(
                f"Domain entropy is narrow ({shannon_norm:.2f}); broaden cognitive_curiosity or adjacent technical domains."
            )

        if not recs and tvd <= 0.08:
            recs.append(
                "Information diet is well-balanced across all three Golden Ratio pillars with healthy velocity dispersion."
            )

        return recs


def _resolve_ontology_repo(
    ontology_records: OntologyRepository | Sequence[Any] | None,
) -> OntologyRepository:
    """Resolve an OntologyRepository from None, an existing repo, or a sequence of records."""
    if ontology_records is None:
        return OntologyRepository.load()
    if isinstance(ontology_records, OntologyRepository):
        return ontology_records
    records: list[SubredditRecord] = []
    for item in ontology_records:
        if isinstance(item, SubredditRecord):
            records.append(item)
        elif isinstance(item, dict) and item.get("name"):
            records.append(SubredditRecord.from_dict(str(item["name"]), item))
    return OntologyRepository(records)


def _tier1_entries_of(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    return list(manifest.get("anchor_subreddits", [])) + list(
        manifest.get("domain_priming_subreddits", [])
    )


def _set_tier1_entries(
    manifest: dict[str, Any], entries: list[dict[str, Any]]
) -> None:
    manifest["anchor_subreddits"] = [
        e for e in entries if e.get("category") in ("aesthetic_leisure", "cognitive_curiosity")
    ]
    manifest["domain_priming_subreddits"] = [
        e for e in entries if e.get("category") == "domain_priming"
    ]


def _add_to_custom_feed(
    manifest: dict[str, Any],
    sub_name: str,
    rec: SubredditRecord | None,
) -> str:
    """Route a demoted subreddit into an existing or new Tier 2 custom feed without duplicates."""
    feeds = manifest.setdefault("custom_feeds", [])
    low = sub_name.lower()
    for feed in feeds:
        subs = feed.get("subreddits")
        if isinstance(subs, list) and any(str(s).lower() == low for s in subs):
            return str(feed.get("feed_name") or "domain_focus")

    # Prefer a feed with room (< 100 subs)
    for feed in feeds:
        subs = feed.get("subreddits")
        if isinstance(subs, list) and len(subs) < MAX_CUSTOM_FEED_SUBS:
            subs.append(sub_name)
            return str(feed.get("feed_name") or "domain_focus")

    # Create a new private custom feed
    dom = rec.domains[0] if (rec is not None and rec.domains) else "domain_overflow"
    used_names = {str(f.get("feed_name") or "") for f in feeds if isinstance(f, dict)}
    base_name = sanitize_feed_name(dom, fallback="domain_overflow")
    fname = base_name
    idx = 2
    while fname in used_names:
        suffix = f"_{idx}"
        fname = sanitize_feed_name(f"{base_name[: 50 - len(suffix)]}{suffix}")
        idx += 1
    feeds.append(
        {
            "feed_name": fname,
            "display_name": dom.replace("_", " ").title(),
            "description_md": "Private custom feed for high-velocity communities demoted from Tier 1.",
            "icon_name": "programming",
            "visibility": "private",
            "subreddits": [sub_name],
        }
    )
    return fname


def _manifest_domain_affinity(
    manifest: dict[str, Any], ontology: OntologyRepository
) -> dict[str, float]:
    """Compute normalized domain affinity weights across Tier 1 and Tier 2 subreddits."""
    counts: dict[str, float] = defaultdict(float)
    for item in _tier1_entries_of(manifest):
        rec = ontology.get(str(item.get("name", "")))
        if rec is not None:
            for d in rec.domains:
                counts[d] += 1.0
    for feed in manifest.get("custom_feeds", []):
        if not isinstance(feed, dict):
            continue
        for sraw in feed.get("subreddits", []):
            rec = ontology.get(str(sraw))
            if rec is not None:
                for d in rec.domains:
                    counts[d] += 0.5
    total = sum(counts.values())
    if total <= 0.0:
        return {}
    return {d: c / total for d, c in counts.items()}


def _candidate_domain_score(
    rec: SubredditRecord, domain_affinity: dict[str, float]
) -> float:
    if not domain_affinity or not rec.domains:
        return 0.0
    return sum(domain_affinity.get(d, 0.0) for d in rec.domains)


def rebalance_manifest(
    manifest: dict[str, Any],
    ontology_records: OntologyRepository | Sequence[Any] | None = None,
    target_ratio: tuple[float, float, float] | list[float] | None = None,
    max_swaps: int = 4,
) -> dict[str, Any]:
    """Deterministically rebalance a manifest to improve health score and Golden Ratio drift.

    Performs up to ``max_swaps`` ontology-backed additions, 1-for-1 swaps, or
    demotions to Tier 2 custom feeds while preserving domain identity, never
    emptying a pillar, and never duplicating subreddits.
    """
    if not isinstance(manifest, dict):
        raise ValueError("Manifest payload must be a JSON object")
    if isinstance(max_swaps, bool):
        raise ValueError(f"max_swaps must be a non-negative integer, got {max_swaps!r}")
    try:
        swap_budget = int(max_swaps)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_swaps must be a non-negative integer, got {max_swaps!r}") from exc
    if swap_budget < 0:
        raise ValueError(f"max_swaps must be >= 0, got {swap_budget}")
    swap_budget = min(swap_budget, 20)

    ontology = _resolve_ontology_repo(ontology_records)
    auditor = FeedHealthAuditor(ontology)
    warnings: list[str] = []

    working = normalize_manifest(copy.deepcopy(manifest), ontology)

    # Resolve target_ratio override if provided
    if target_ratio is not None:
        try:
            tau = normalize_target_ratio(target_ratio)
        except ValueError as exc:
            warnings.append(
                f"Invalid target_ratio ({exc}); fell back to default Golden Ratio (40/35/25)."
            )
            tau = normalize_target_ratio((40.0, 35.0, 25.0))
        working["golden_ratio_distribution"] = {
            "aesthetic_leisure_target_pct": round(tau["aesthetic_leisure"] * 100.0, 2),
            "cognitive_curiosity_target_pct": round(tau["cognitive_curiosity"] * 100.0, 2),
            "domain_priming_target_pct": round(tau["domain_priming"] * 100.0, 2),
        }

    before = auditor.audit_manifest(working)
    if before.get("warnings"):
        warnings.extend(before["warnings"])

    if before["unrecognized_subreddits"]:
        n_unrec = len(before["unrecognized_subreddits"])
        warnings.append(
            f"Manifest includes {n_unrec} non-ontology subreddit(s); custom communities are preserved unless causing dominance or pillar imbalance."
        )

    # Short-circuit if budget is 0 or ontology is empty
    if swap_budget == 0 or len(ontology) == 0:
        return {
            "manifest": working,
            "before": before,
            "after": before,
            "changes": [],
            "improved": False,
            "score_delta": 0.0,
            "drift_delta": 0.0,
            "warnings": warnings,
        }

    # Short-circuit if manifest is already highly balanced and free of dominance/pillar issues
    if (
        before["subreddit_count"] >= 3
        and all(before["pillar_counts"].get(c, 0) >= 1 for c in CATEGORIES)
        and before["max_subreddit_dominance_pct"] <= 25.0
        and before["golden_ratio_tvd_drift"] <= 0.03
        and before["composite_health_score"] >= 92.0
    ):
        return {
            "manifest": working,
            "before": before,
            "after": before,
            "changes": [],
            "improved": False,
            "score_delta": 0.0,
            "drift_delta": 0.0,
            "warnings": warnings,
        }

    domain_affinity = _manifest_domain_affinity(working, ontology)
    all_by_cat: dict[str, list[SubredditRecord]] = {}
    for cat in CATEGORIES:
        recs = ontology.by_category(cat)
        # Deterministic candidate ordering: domain affinity, signal density, moderate velocity, name
        recs_sorted = sorted(
            recs,
            key=lambda r: (
                -_candidate_domain_score(r, domain_affinity),
                -r.signal_density,
                abs(r.velocity - 22.0),
                r.name,
            ),
        )
        # Also include lowest-velocity high-signal options for fine drift tuning
        low_vel_sorted = sorted(
            recs,
            key=lambda r: (
                r.velocity,
                -_candidate_domain_score(r, domain_affinity),
                -r.signal_density,
                r.name,
            ),
        )
        pool: list[SubredditRecord] = []
        seen_pool: set[str] = set()
        for r in recs_sorted[:30] + low_vel_sorted[:15]:
            if r.name not in seen_pool:
                seen_pool.add(r.name)
                pool.append(r)
        all_by_cat[cat] = pool

    # Extract resolved numeric target_ratio tuple for fast inner-loop evaluation
    ratio_dict = working.get("golden_ratio_distribution", {})
    resolved_ratio = (
        float(before["target_distribution_pct"]["aesthetic_leisure"]),
        float(before["target_distribution_pct"]["cognitive_curiosity"]),
        float(before["target_distribution_pct"]["domain_priming"]),
    )

    current_report = before
    changes: list[dict[str, Any]] = []
    mostly_custom = (
        before["subreddit_count"] > 0
        and len(before["unrecognized_subreddits"]) > before["subreddit_count"] / 2.0
    )

    for _ in range(swap_budget):
        cur_entries = _tier1_entries_of(working)
        cur_pairs: list[tuple[str, str | None]] = [
            (str(e.get("name", "")).strip(), str(e.get("category", "")).strip() or None)
            for e in cur_entries
        ]
        cur_names_lower = {name.lower() for name, _ in cur_pairs}
        cur_score = current_report["composite_health_score"]
        cur_tvd = current_report["golden_ratio_tvd_drift"]
        cur_counts = current_report["pillar_counts"]
        cur_actual = current_report["actual_velocity_distribution_pct"]
        cur_target = current_report["target_distribution_pct"]
        share_by_name = {
            s["name"].lower(): s["impression_share_pct"]
            for s in current_report.get("per_subreddit_shares", [])
        }

        # Best candidate tuple:
        # (rank_key, move_spec, trial_report)
        best_move: tuple[tuple[Any, ...], dict[str, Any], dict[str, Any]] | None = None

        def _consider(
            trial_pairs: list[tuple[str, str | None]],
            move_spec: dict[str, Any],
            dom_aff: float,
            sig_dens: float,
            action_prio: int,
        ) -> None:
            nonlocal best_move
            trial_report = auditor._evaluate_entries(trial_pairs, target_ratio=resolved_ratio)
            new_score = trial_report["composite_health_score"]
            new_tvd = trial_report["golden_ratio_tvd_drift"]
            score_gain = new_score - cur_score
            tvd_reduction = cur_tvd - new_tvd

            # Must strictly improve composite_health_score OR strictly reduce TVD without regressing health
            if not (
                score_gain > 1e-6
                or (tvd_reduction > 1e-6 and score_gain >= -1e-6)
            ):
                return

            rank_key = (
                round(score_gain, 6),
                round(tvd_reduction, 6),
                round(dom_aff, 6),
                round(sig_dens, 4),
                action_prio,
                move_spec["added"] or "",
                move_spec["removed"] or "",
            )
            if best_move is None or rank_key > best_move[0]:
                best_move = (rank_key, move_spec, trial_report)

        # 1. Fill any missing pillar via "add"
        missing_pillars = [c for c in CATEGORIES if cur_counts.get(c, 0) == 0]
        for cat in missing_pillars:
            for cand in all_by_cat.get(cat, ()):
                if cand.name.lower() in cur_names_lower:
                    continue
                trial_pairs = cur_pairs + [(cand.name, cand.category)]
                _consider(
                    trial_pairs,
                    {
                        "action": "add",
                        "removed": None,
                        "added": cand.name,
                        "category": cand.category,
                        "cand": cand,
                        "idx": -1,
                        "reason": (
                            f"Added r/{cand.name} ({cand.velocity:.0f} posts/day) to restore "
                            f"missing '{cand.category}' pillar."
                        ),
                    },
                    _candidate_domain_score(cand, domain_affinity),
                    cand.signal_density,
                    3,
                )

        # 2. Demote high-velocity dominant or over-represented sub to Tier 2 custom feed
        for idx, entry in enumerate(cur_entries):
            ename = str(entry.get("name", ""))
            ecat = str(entry.get("category", "domain_priming"))
            if cur_counts.get(ecat, 0) <= 1:
                continue  # Never empty a pillar
            share_pct = share_by_name.get(ename.lower(), 0.0)
            over_pillar = (cur_actual.get(ecat, 0.0) - cur_target.get(ecat, 0.0)) > 4.0
            if share_pct <= 25.0 and not over_pillar:
                continue
            rec = ontology.get(ename)
            if mostly_custom and rec is None and share_pct <= 25.0:
                continue

            trial_pairs = cur_pairs[:idx] + cur_pairs[idx + 1 :]
            _consider(
                trial_pairs,
                {
                    "action": "demote_to_custom_feed",
                    "removed": ename,
                    "added": None,
                    "category": ecat,
                    "cand": rec,
                    "idx": idx,
                    "share_pct": share_pct,
                    "reason": "",
                },
                0.0,
                0.0,
                2,
            )

        # 3. 1-for-1 Swap (same pillar to fix dominance/velocity, or over-represented -> under-represented pillar)
        under_pillars = [
            c for c in CATEGORIES if cur_actual.get(c, 0.0) < cur_target.get(c, 0.0) - 2.0
        ]
        for idx, entry in enumerate(cur_entries):
            ename = str(entry.get("name", ""))
            ecat = str(entry.get("category", "domain_priming"))
            rec_out = ontology.get(ename)
            share_pct = share_by_name.get(ename.lower(), 0.0)

            if mostly_custom and rec_out is None and share_pct <= 25.0:
                continue

            can_change_cat = cur_counts.get(ecat, 0) > 1
            target_cats: list[str] = [ecat]
            if can_change_cat:
                for uc in under_pillars:
                    if uc not in target_cats:
                        target_cats.append(uc)

            for tcat in target_cats:
                for cand in all_by_cat.get(tcat, ()):
                    if cand.name.lower() in cur_names_lower:
                        continue
                    trial_pairs = list(cur_pairs)
                    trial_pairs[idx] = (cand.name, cand.category)
                    if share_pct > 25.0:
                        reason = (
                            f"Replaced dominant r/{ename} ({share_pct:.1f}% share) with "
                            f"r/{cand.name} ({cand.velocity:.0f} posts/day) to cap velocity concentration."
                        )
                    elif cand.category != ecat:
                        reason = (
                            f"Swapped r/{ename} ({ecat}) for r/{cand.name} ({cand.category}) "
                            f"to align pillar velocity with Golden Ratio target."
                        )
                    else:
                        reason = (
                            f"Swapped r/{ename} for r/{cand.name} ({cand.velocity:.0f} posts/day) "
                            f"within '{cand.category}' to improve Golden Ratio balance."
                        )
                    _consider(
                        trial_pairs,
                        {
                            "action": "swap",
                            "removed": ename,
                            "added": cand.name,
                            "category": cand.category,
                            "cand": cand,
                            "idx": idx,
                            "reason": reason,
                        },
                        _candidate_domain_score(cand, domain_affinity),
                        cand.signal_density,
                        1,
                    )

        if best_move is None:
            break

        _, move_spec, _ = best_move
        action = move_spec["action"]
        updated_entries = _tier1_entries_of(working)
        if action == "add":
            cand = move_spec["cand"]
            updated_entries.append(
                {
                    "name": cand.name,
                    "category": cand.category,
                    "description": cand.description,
                }
            )
            _set_tier1_entries(working, updated_entries)
            reason = move_spec["reason"]
        elif action == "demote_to_custom_feed":
            updated_entries.pop(move_spec["idx"])
            _set_tier1_entries(working, updated_entries)
            feed_name = _add_to_custom_feed(working, move_spec["removed"], move_spec["cand"])
            sp = move_spec["share_pct"]
            reason = (
                f"Demoted dominant r/{move_spec['removed']} ({sp:.1f}% Tier 1 velocity share) to custom feed '{feed_name}'."
                if sp > 25.0
                else f"Offloaded r/{move_spec['removed']} to custom feed '{feed_name}' to reduce '{move_spec['category']}' velocity drift."
            )
        else:  # swap
            cand = move_spec["cand"]
            updated_entries[move_spec["idx"]] = {
                "name": cand.name,
                "category": cand.category,
                "description": cand.description,
            }
            _set_tier1_entries(working, updated_entries)
            reason = move_spec["reason"]

        current_report = auditor.audit_manifest(working)
        changes.append(
            {
                "action": action,
                "removed": move_spec["removed"],
                "added": move_spec["added"],
                "category": move_spec["category"],
                "reason": reason,
            }
        )

    after = current_report
    score_delta = round(
        after["composite_health_score"] - before["composite_health_score"], 2
    )
    drift_delta = round(
        after["golden_ratio_tvd_drift"] - before["golden_ratio_tvd_drift"], 6
    )
    improved = bool(changes) and (
        score_delta > 0.0 or (drift_delta < 0.0 and score_delta >= 0.0)
    )

    return {
        "manifest": working,
        "before": before,
        "after": after,
        "changes": changes,
        "improved": improved,
        "score_delta": score_delta,
        "drift_delta": drift_delta,
        "warnings": warnings,
    }
