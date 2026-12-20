"""Indexed candidate discovery with cached features and fast live projection."""

from collections import defaultdict
from dataclasses import dataclass, replace
import math
import platform
import threading

from . import __version__
from .imports import Submission
from .io_utils import sha256_text
from .tokens import fingerprints_from_values, tokenize_views

_CACHE_LIMIT = 16_384
_CACHE_LOCK = threading.Lock()
_ANALYSIS_CACHE: dict[tuple, "_Analyzed"] = {}
_INTERPRETATION = (
    "Similarity is a review signal, not a plagiarism probability or finding. "
    "No flags does not establish independent authorship. "
    "Evidence spans are representative, not a complete alignment."
)
_BROAD_CAUTION = (
    "Broad retrieval only: this pair did not meet the selected binding-aware criteria. "
    "Its score and excerpts use flattened identifiers; inspect variable relationships and parser diagnostics."
)


@dataclass(frozen=True)
class Options:
    threshold: float = 0.5
    min_tokens: int = 30
    min_shared: int = 3
    k: int = 9
    window: int = 4
    common_fraction: float = 0.8
    max_candidates: int = 100_000
    max_posting: int = 500
    corpus_filter: bool = True
    normalization: str = "relationships"
    broad_retrieval: bool = True

    def validate(self):
        if self.normalization not in ("relationships", "raw", "legacy"):
            raise ValueError("Unknown normalization mode")
        if not 0 <= self.threshold <= 1 or not 0 < self.common_fraction <= 1:
            raise ValueError("Threshold must be in [0, 1]; common fraction in (0, 1]")
        if any(v < 1 for v in (self.min_tokens, self.min_shared, self.k, self.window,
                               self.max_candidates, self.max_posting)):
            raise ValueError("Token, fingerprint and capacity limits must be positive")


class _Analyzed:
    __slots__ = ("sha256", "k", "window", "rel_vals", "leg_vals", "raw_vals", "lines",
                 "declined", "rel_fp", "leg_fp", "_raw_fp", "_raw_keys", "_source_lines")

    def __init__(self, sha: str, source: str, lang: str, k: int, window: int, need_rel: bool, need_leg: bool):
        self.sha256, self.k, self.window = sha, k, window
        self.rel_vals, self.leg_vals, self.raw_vals, self.lines, self.declined = tokenize_views(
            source, lang, need_relationships=need_rel, need_legacy=need_leg,
        )
        self.rel_fp = fingerprints_from_values(self.rel_vals, k, window) if (need_rel and not self.declined) else {}
        self.leg_fp = fingerprints_from_values(self.leg_vals, k, window) if need_leg else {}
        self._raw_fp = self._raw_keys = self._source_lines = None

    def raw_keys(self) -> frozenset[int]:
        if self._raw_keys is None:
            if self._raw_fp is None:
                self._raw_fp = fingerprints_from_values(self.raw_vals, self.k, self.window)
            self._raw_keys = frozenset(self._raw_fp)
        return self._raw_keys

    def source_lines(self, source: str) -> list[str]:
        if self._source_lines is None:
            self._source_lines = source.splitlines()
        return self._source_lines

    def view(self, mode: str) -> tuple[list[str], dict[int, int]]:
        if mode == "relationships":
            return self.rel_vals, self.rel_fp
        if mode == "legacy":
            return self.leg_vals, self.leg_fp
        if self._raw_fp is None:
            self._raw_fp = fingerprints_from_values(self.raw_vals, self.k, self.window)
        return self.raw_vals, self._raw_fp


def _analyze(item: Submission, k: int, window: int, need_rel: bool, need_leg: bool, digest: str | None = None) -> _Analyzed:
    sha = digest if digest is not None else sha256_text(item.source)
    key = (sha, item.language, k, window, need_rel, need_leg)
    with _CACHE_LOCK:
        cached = _ANALYSIS_CACHE.get(key)
        if cached is not None:
            return cached
    entry = _Analyzed(sha, item.source, item.language, k, window, need_rel, need_leg)
    with _CACHE_LOCK:
        if len(_ANALYSIS_CACHE) >= _CACHE_LIMIT:
            for old in list(_ANALYSIS_CACHE)[:_CACHE_LIMIT // 2]:
                del _ANALYSIS_CACHE[old]
        _ANALYSIS_CACHE[key] = entry
    return entry


def _evidence(src_a, src_b, va, vb, la, lb, fa, fb, shared, k):
    """Expand representative shared shingles without whole-file alignment."""
    spans, occupied, na, nb = [], [], len(va), len(vb)
    ta, tb = len(src_a), len(src_b)
    for fp in sorted(shared, key=lambda h: (fa[h], fb[h])):
        i, j = fa[fp], fb[fp]
        if any(s <= i < e for s, e in occupied) or va[i:i + k] != vb[j:j + k]:
            continue
        ia, ib, ea, eb = i, j, i + k, j + k
        for _ in range(min(200, ia, ib)):
            if va[ia - 1] != vb[ib - 1]:
                break
            ia -= 1
            ib -= 1
        for _ in range(min(200, na - ea, nb - eb)):
            if va[ea] != vb[eb]:
                break
            ea += 1
            eb += 1
        occupied.append((ia, ea))
        s1, e1, s2, e2 = min(la[ia], ta), min(la[ea - 1], ta), min(lb[ib], tb), min(lb[eb - 1], tb)
        spans.append({"tokens": ea - ia,
                      "left": {"start_line": s1, "end_line": e1, "excerpt": "\n".join(src_a[s1 - 1:e1])},
                      "right": {"start_line": s2, "end_line": e2, "excerpt": "\n".join(src_b[s2 - 1:e2])}})
        if len(spans) == 5:
            break
    return spans


def _build_group_state(submissions, analyzed, baseline_hashes, options: Options, mode: str, groups, author_ids):
    diagnostics, group_data, total = [], [], 0
    shift = max(1, len(submissions).bit_length())
    low_mask = (1 << shift) - 1
    for (task, language), indexes in sorted(groups.items()):
        eligible, posting, eligible_authors, declined = [], defaultdict(list), set(), 0
        for i in indexes:
            item = analyzed[i]
            if item.declined and (mode == "relationships" or not item.raw_vals):
                declined += 1
            vals, fp_map = item.view(mode)
            if len(vals) >= options.min_tokens:
                eligible.append(i)
                eligible_authors.add(author_ids[i])
                for h in fp_map:
                    posting[h].append(i)
        n_auth = len(eligible_authors)
        common = set(baseline_hashes.get((task, language), ())) | set(baseline_hashes.get(("*", language), ()))
        crowded, weights = set(), {}
        freq_thresh = math.ceil(n_auth * options.common_fraction)
        do_corpus = options.corpus_filter and n_auth >= 5
        for h, members in posting.items():
            ac = len({author_ids[i] for i in members})
            if do_corpus and ac >= freq_thresh:
                common.add(h)
            if len(members) > options.max_posting:
                crowded.add(h)
            weights[h] = 1.0 + math.log((n_auth + 1) / (ac + 1))
        excluded = common | crowded
        retained = {i: analyzed[i].view(mode)[1].keys() - excluded for i in eligible}
        ret_len = {i: len(s) for i, s in retained.items()}
        weight_sum = {i: sum(weights[h] for h in s) for i, s in retained.items()}
        counts: dict[int, int] = {}
        get_c = counts.get
        for h, members in posting.items():
            if h in excluded or len(members) < 2:
                continue
            m = len(members)
            for a_idx in range(m - 1):
                i = members[a_idx]
                ai, hi = author_ids[i], i << shift
                for b_idx in range(a_idx + 1, m):
                    j = members[b_idx]
                    if ai == author_ids[j]:
                        continue
                    key = hi | j
                    prev = get_c(key)
                    if prev is None:
                        if total + len(counts) >= options.max_candidates:
                            raise ValueError("Candidate limit exceeded; split the export by task or increase --max-candidates")
                        counts[key] = 1
                    else:
                        counts[key] = prev + 1
        total += len(counts)
        diagnostics.append({
            "task": task, "language": language, "submissions": len(indexes), "eligible": len(eligible),
            "short_sources": len(indexes) - declined - len(eligible), "declined_sources": declined,
            "excluded_common_fingerprints": len(posting.keys() & common),
            "excluded_crowded_fingerprints": len(crowded), "candidate_pairs": len(counts),
        })
        group_data.append((task, language, n_auth, weights, retained, ret_len, weight_sum, counts))
    return group_data, diagnostics, total, shift, low_mask


def _baseline_hashes(baselines, k: int, window: int, mode: str):
    hashes = defaultdict(set)
    for item in baselines or ():
        entry = _analyze(item, k, window, mode == "relationships", mode == "legacy")
        if entry.declined and (mode == "relationships" or not entry.raw_vals):
            raise ValueError(entry.declined)
        hashes[(item.task, item.language)].update(entry.view(mode)[1])
    return hashes


class CorpusIndex:
    """Pre-analyzed corpus with cached candidate tables and memoized pair metrics."""

    def __init__(self, submissions: list[Submission], baselines: list[Submission] | None = None):
        self.submissions = list(submissions)
        self.baselines = list(baselines or [])
        self._id_to_idx = {s.id: idx for idx, s in enumerate(self.submissions)}
        self._groups: dict[tuple[str, str], list[int]] = defaultdict(list)
        self._author_ids, self._digests, amap = [], [], {}
        for idx, item in enumerate(self.submissions):
            self._digests.append(sha256_text(item.source))
            self._groups[(item.task, item.language)].append(idx)
            self._author_ids.append(amap.setdefault(item.author, len(amap)))
        self._lock = threading.Lock()
        self._tables: dict[tuple, dict] = {}

    def _index_rows(self, gdata, shift, low_mask):
        rows, lookup = [], {}
        for gi, (_, _, _, _, _, ret_len, _, counts) in enumerate(gdata):
            for pair_int, count in counts.items():
                i, j = pair_int >> shift, pair_int & low_mask
                cont = count / min(ret_len[i], ret_len[j])
                row = (pair_int, i, j, count, cont, gi)
                rows.append(row)
                lookup[pair_int] = row
        rows.sort(key=lambda r: (-round(r[4], 6), -r[3], self.submissions[r[1]].id, self.submissions[r[2]].id))
        return rows, lookup

    def _get_table(self, options: Options) -> dict:
        key = (options.k, options.window, options.min_tokens, options.common_fraction,
               options.max_posting, options.max_candidates, options.corpus_filter,
               options.normalization, options.broad_retrieval)
        with self._lock:
            if key in self._tables:
                return self._tables[key]
        mode = options.normalization
        do_broad = options.broad_retrieval and mode == "relationships"
        analyzed = [_analyze(item, options.k, options.window, mode == "relationships",
                             mode == "legacy" or do_broad, digest=sha)
                    for item, sha in zip(self.submissions, self._digests)]
        gdata, diag, cand_total, shift, low_mask = _build_group_state(
            self.submissions, analyzed, _baseline_hashes(self.baselines, options.k, options.window, mode),
            options, mode, self._groups, self._author_ids,
        )
        p1_rows, p1_lookup = self._index_rows(gdata, shift, low_mask)
        p2_rows, p2_lookup, bgdata, retrieval_groups, broad_total = [], {}, [], [], 0
        if do_broad:
            remaining = options.max_candidates - cand_total
            if remaining < 1:
                raise ValueError("Combined candidate budget exhausted before broad retrieval; increase --max-candidates")
            bopts = replace(options, normalization="legacy", broad_retrieval=False, max_candidates=remaining)
            bgdata, retrieval_groups, broad_total, bshift, bmask = _build_group_state(
                self.submissions, analyzed, _baseline_hashes(self.baselines, options.k, options.window, "legacy"),
                bopts, "legacy", self._groups, self._author_ids,
            )
            p2_rows, p2_lookup = self._index_rows(bgdata, bshift, bmask)
        meta = []
        for item, entry in zip(self.submissions, analyzed):
            is_dec = bool(entry.declined and (mode == "relationships" or not entry.raw_vals))
            meta.append({**item.metadata(), "sha256": entry.sha256,
                         "normalized_tokens": 0 if is_dec else len(entry.view(mode)[0]),
                         "analysis_status": "declined" if is_dec else "analyzed",
                         "analysis_note": entry.declined if is_dec else ""})
        table = {"mode": mode, "do_broad": do_broad, "analyzed": analyzed, "gdata": gdata, "bgdata": bgdata,
                 "p1_rows": p1_rows, "p2_rows": p2_rows, "p1_lookup": p1_lookup, "p2_lookup": p2_lookup,
                 "diag": diag, "retrieval_groups": retrieval_groups, "cand_total": cand_total,
                 "broad_total": broad_total, "shift": shift, "meta": meta, "pair_metrics": {}}
        with self._lock:
            self._tables[key] = table
        return table

    def _materialize(self, table: dict, row: tuple, options: Options, *, is_broad: bool, include_evidence: bool) -> dict:
        pair_int, i, j, count, cont, gi = row
        mode = "legacy" if is_broad else table["mode"]
        task, language, n_auth, weights, retained, ret_len, weight_sum, _ = (table["bgdata"] if is_broad else table["gdata"])[gi]
        analyzed, sub_i, sub_j = table["analyzed"], self.submissions[i], self.submissions[j]
        memo_key = (is_broad, pair_int)
        metrics = table["pair_metrics"].get(memo_key)
        shared = None
        if metrics is None or include_evidence:
            left_s, right_s = retained[i], retained[j]
            shared = (left_s & right_s) if len(left_s) <= len(right_s) else (right_s & left_s)
        if metrics is None:
            jaccard = round(count / (ret_len[i] + ret_len[j] - count), 6)
            weighted = round(sum(weights[h] for h in shared) / min(weight_sum[i], weight_sum[j]), 6)
            rl, rr = analyzed[i].raw_keys(), analyzed[j].raw_keys()
            raw_c = round((len(rl & rr) if len(rl) <= len(rr) else len(rr & rl)) / min(len(rl), len(rr)), 6) if rl and rr else 0.0
            metrics = (jaccard, raw_c, weighted)
            table["pair_metrics"][memo_key] = metrics
        jaccard, raw_c, weighted = metrics
        spans = []
        if include_evidence:
            va, fa = analyzed[i].view(mode)
            vb, fb = analyzed[j].view(mode)
            spans = _evidence(analyzed[i].source_lines(sub_i.source), analyzed[j].source_lines(sub_j.source),
                              va, vb, analyzed[i].lines, analyzed[j].lines, fa, fb, shared, options.k)
        cautions = [_BROAD_CAUTION] if is_broad else []
        if n_auth < 10:
            cautions.append("Small author corpus: fingerprint rarity is not a reliable population baseline.")
        if min(ret_len[i], ret_len[j]) < 10:
            cautions.append("Few distinct retained fingerprints: a high percentage may describe little code.")
        if spans and max(s["tokens"] for s in spans) < 30:
            cautions.append("Only short representative matches; inspect whether the algorithm forces this structure.")
        return {
            "left": sub_i.id, "right": sub_j.id, "task": task, "language": language,
            "containment": round(cont, 6), "jaccard": jaccard, "shared_fingerprints": count,
            "left_fingerprints": ret_len[i], "right_fingerprints": ret_len[j],
            "signals": {"raw_containment": raw_c, "rarity_weighted_containment": weighted,
                        "rarity_basis_authors": n_auth, "longest_representative_span": max((s["tokens"] for s in spans), default=0)},
            "cautions": cautions, "evidence": spans,
            "category": "broad_candidate" if is_broad else "review_flag", "evidence_normalization": mode,
        }

    def project(self, options: Options = Options(), *, include_evidence: bool = True) -> dict:
        options.validate()
        table = self._get_table(options)
        th, ms = options.threshold, options.min_shared
        findings, flagged_int = [], set()
        for row in table["p1_rows"]:
            if row[4] < th:
                continue
            if row[3] >= ms:
                flagged_int.add(row[0])
                findings.append(self._materialize(table, row, options, is_broad=False, include_evidence=include_evidence))
        additional = []
        if table["do_broad"]:
            for row in table["p2_rows"]:
                if row[4] < th:
                    continue
                if row[3] >= ms and row[0] not in flagged_int:
                    additional.append(self._materialize(table, row, options, is_broad=True, include_evidence=include_evidence))
        interp = _INTERPRETATION
        if table["do_broad"]:
            interp += " Broad-only candidates are separate leads, not additional review flags. Declined analyses must be checked manually; absence of flags is not a complete assessment."
        return {
            "schema_version": 1, "tool_version": __version__, "python_version": platform.python_version(),
            "options": dict(options.__dict__), "submissions": table["meta"],
            "summary": {"submissions": len(self.submissions), "groups": len(self._groups),
                        "candidate_pairs": table["cand_total"], "flagged_pairs": len(findings),
                        "additional_candidates": len(additional), "broad_candidate_pairs": table["broad_total"]},
            "groups": table["diag"], "retrieval_groups": table["retrieval_groups"],
            "findings": findings, "additional_candidates": additional, "interpretation": interp,
        }

    def pair_evidence(self, left_id: str, right_id: str, options: Options = Options()) -> dict:
        options.validate()
        i, j = self._id_to_idx.get(left_id), self._id_to_idx.get(right_id)
        if i is None or j is None or i == j:
            raise ValueError("Unknown submission pair")
        if i > j:
            i, j = j, i
        table = self._get_table(options)
        pair_int = (i << table["shift"]) | j
        row = table["p1_lookup"].get(pair_int)
        if row is not None and row[3] >= options.min_shared and row[4] >= options.threshold:
            return self._materialize(table, row, options, is_broad=False, include_evidence=True)
        if table["do_broad"]:
            row = table["p2_lookup"].get(pair_int)
            if row is not None and row[3] >= options.min_shared and row[4] >= options.threshold:
                return self._materialize(table, row, options, is_broad=True, include_evidence=True)
        raise ValueError("Pair does not meet the selected thresholds")


def compare(submissions: list[Submission], options: Options = Options(),
            baselines: list[Submission] | None = None) -> dict:
    """Separate broad retrieval leads from flags supported by the selected mode."""
    return CorpusIndex(submissions, baselines).project(options, include_evidence=True)
