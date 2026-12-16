"""Fuzzy text matching for the fuzzy_lookup and fuzzy_group transforms (pure Python).

Text is normalised first (case, accents, punctuation, repeated spaces, business suffixes
such as Ltd / Limited / Inc at the end, a leading "the"), then compared with one of:

- `token_sort`: the indel similarity of the tokens in sorted order (word order ignored);
- `token_set`: the best indel similarity of the shared tokens against each side's full
  token set, as in the common token-set ratio (1.0 when one side's words are all in the
  other);
- `jaro_winkler`: Jaro-Winkler similarity of the whole normalised texts;
- `combined` (the default): the mean of token_set and token_sort, so word order and a
  missing word cost little and typos cost in proportion.

Indel similarity is 2 * LCS / (len(a) + len(b)); the longest common subsequence uses the
bit-parallel algorithm (Hyyrö 2004), one pass of integer operations per character.

Matching is kept far from all-pairs: exact `block` values split the data into blocks;
inside a block an inverted index maps each normalised token to the records holding it,
weighted by rarity (very common tokens are skipped while rarer ones exist), and a token
missing from the index (a typo) is looked up through a character trigram index over the
vocabulary. Only the best-ranked `max_candidates` records per row are scored exactly.
Building the index is O(R * t) for R reference rows of t tokens; a lookup costs the
postings of the row's rare tokens plus `max_candidates` exact scores, so matching I input
rows is about O(I * (p + k * L)) with p the postings read, k the candidates and L the text
length, instead of O(I * R * L).
"""

from __future__ import annotations

import heapq
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import chain

from d365tool.jobs.exprfuncs import remove_accents

METHODS = ("combined", "token_set", "token_sort", "jaro_winkler")

SUFFIXES = frozenset(
    """ltd limited plc inc incorporated llc llp lp corp corporation co company cos gmbh ag
    kg sa sas sarl srl spa bv nv oy ab as aps asa pty pte bhd sl se kft zrt doo sro""".split()
)
_PUNCT = re.compile(r"[^\w\s]|_", re.UNICODE)
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class Normalize:
    ignore_accents: bool = True
    ignore_punctuation: bool = True
    remove_suffixes: bool = True
    stopwords: frozenset[str] = frozenset()


def normalize(text: object, opts: Normalize) -> str:
    """Lower-case text with single spaces, after the chosen clean-ups."""
    if text is None:
        return ""
    s = str(text)
    if isinstance(text, float) and text.is_integer():
        s = str(int(text))
    s = unicodedata.normalize("NFKC", s).casefold().replace("&", " and ")
    if opts.ignore_accents and not s.isascii():
        s = remove_accents(s)
    if opts.ignore_punctuation:
        s = _PUNCT.sub(" ", s.replace("'", "").replace("’", ""))
    tokens = _SPACE.sub(" ", s).strip().split(" ")
    tokens = [t for t in tokens if t and t not in opts.stopwords]
    if opts.remove_suffixes:
        while len(tokens) > 1 and tokens[-1] in SUFFIXES:
            tokens.pop()
        if len(tokens) > 1 and tokens[0] == "the":
            tokens.pop(0)
    return " ".join(tokens)


def _masks(s: str) -> dict[str, int]:
    m: dict[str, int] = {}
    bit = 1
    for ch in s:
        m[ch] = m.get(ch, 0) | bit
        bit <<= 1
    return m


def lcs_length(a: str, b: str, masks: dict[str, int] | None = None) -> int:
    """Length of the longest common subsequence (bit-parallel)."""
    if not a or not b:
        return 0
    pm = masks if masks is not None else _masks(a)
    full = (1 << len(a)) - 1
    v = full
    for ch in b:
        u = v & pm.get(ch, 0)
        v = ((v + u) | (v - u)) & full
    return len(a) - v.bit_count()


def ratio(a: str, b: str, masks: dict[str, int] | None = None) -> float:
    """Indel similarity in [0, 1]."""
    total = len(a) + len(b)
    if total == 0:
        return 1.0
    return 2.0 * lcs_length(a, b, masks) / total


def jaro_winkler(a: str, b: str, prefix_scale: float = 0.1) -> float:
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb:
        return 0.0
    window = max(max(la, lb) // 2 - 1, 0)
    used = [False] * lb
    a_match = []
    for i, ch in enumerate(a):
        lo, hi = max(0, i - window), min(lb, i + window + 1)
        for j in range(lo, hi):
            if not used[j] and b[j] == ch:
                used[j] = True
                a_match.append(ch)
                break
    m = len(a_match)
    if not m:
        return 0.0
    b_match = [b[j] for j in range(lb) if used[j]]
    transpositions = sum(x != y for x, y in zip(a_match, b_match, strict=True)) / 2
    jaro = (m / la + m / lb + (m - transpositions) / m) / 3
    prefix = 0
    for x, y in zip(a[:4], b[:4], strict=False):
        if x != y:
            break
        prefix += 1
    return jaro + prefix * prefix_scale * (1 - jaro)


def token_set_ratio(ta: frozenset[str], tb: frozenset[str]) -> float:
    inter = ta & tb
    if not inter:
        return ratio(" ".join(sorted(ta)), " ".join(sorted(tb)))
    t0 = " ".join(sorted(inter))
    d1 = " ".join(sorted(ta - tb))
    d2 = " ".join(sorted(tb - ta))
    t1 = f"{t0} {d1}".strip()
    t2 = f"{t0} {d2}".strip()
    return max(ratio(t0, t1), ratio(t0, t2), ratio(t1, t2))


@dataclass
class Text:
    """One normalised value, ready to compare."""

    norm: str
    tokens: frozenset[str]
    sorted_text: str
    masks: dict[str, int]

    @classmethod
    def of(cls, norm: str) -> Text:
        toks = norm.split(" ") if norm else []
        st = " ".join(sorted(toks))
        return cls(norm, frozenset(toks), st, _masks(st))


def similarity(a: Text, b: Text, method: str) -> float:
    if a.norm == b.norm:
        return 1.0
    if not a.norm or not b.norm:
        return 0.0
    if method == "jaro_winkler":
        return jaro_winkler(a.norm, b.norm)
    sort = ratio(b.sorted_text, a.sorted_text, b.masks)
    if method == "token_sort":
        return sort
    tset = sort if a.tokens == b.tokens else token_set_ratio(a.tokens, b.tokens)
    if method == "token_set":
        return tset
    return (tset + sort) / 2


@dataclass
class Record:
    block: tuple[str, ...]
    texts: list[Text]
    tokens: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        self.tokens = frozenset().union(*(t.tokens for t in self.texts))


def score(a: Record, b: Record, weights: Sequence[float], method: str) -> float:
    """Weighted mean similarity over the match columns; a column empty on both sides is
    left out, empty on one side scores 0."""
    total = got = 0.0
    for ta, tb, w in zip(a.texts, b.texts, weights, strict=True):
        if not ta.norm and not tb.norm:
            continue
        total += w
        got += w * similarity(ta, tb, method)
    return got / total if total else 0.0


def column_scores(a: Record, b: Record, method: str) -> list[float | None]:
    """Similarity per match column (None where both sides are empty)."""
    return [
        None if not ta.norm and not tb.norm else similarity(ta, tb, method)
        for ta, tb in zip(a.texts, b.texts, strict=True)
    ]


def _grams(token: str) -> set[str]:
    t = f"^{token}$"
    return {t[i : i + 3] for i in range(len(t) - 2)}


@dataclass
class Index:
    """Records indexed by (block, token), with a trigram index over the vocabulary for
    tokens that don't occur exactly (typos)."""

    max_candidates: int = 12
    records: list[Record] = field(default_factory=list)
    blocks: dict[tuple[str, ...], list[int]] = field(default_factory=dict)
    postings: dict[tuple[tuple[str, ...], str], list[int]] = field(default_factory=dict)
    exact: dict[tuple[tuple[str, ...], tuple[str, ...]], list[int]] = field(default_factory=dict)
    vocab_grams: dict[str, set[str]] = field(default_factory=dict)
    vocab: set[str] = field(default_factory=set)
    _variants: dict[str, list[str]] = field(default_factory=dict)

    def add_vocab(self, tokens: set[str]) -> None:
        for t in tokens - self.vocab:
            self.vocab.add(t)
            if len(t) >= 4:
                for g in _grams(t):
                    self.vocab_grams.setdefault(g, set()).add(t)
        if tokens:
            self._variants.clear()

    def add(self, rec: Record) -> int:
        i = len(self.records)
        self.records.append(rec)
        self.blocks.setdefault(rec.block, []).append(i)
        for t in rec.tokens:
            self.postings.setdefault((rec.block, t), []).append(i)
        key = tuple(t.norm for t in rec.texts)
        self.exact.setdefault((rec.block, key), []).append(i)
        return i

    def variants(self, token: str) -> list[str]:
        """Vocabulary tokens that look like a typo of `token` (Jaro-Winkler >= 0.85)."""
        got = self._variants.get(token)
        if got is not None:
            return got
        out: list[str] = []
        if len(token) >= 4:
            grams = _grams(token)
            posts = [self.vocab_grams.get(g) for g in grams]
            # The rarer grams pin the token down; very common ones only add cost.
            usable = sorted((p for p in posts if p), key=len)[: max(3, len(grams) - 2)]
            counts = Counter(chain.from_iterable(p for p in usable if len(p) <= 3000))
            need = max(2, (len(grams) + 1) // 2 - (len(grams) - len(usable)))
            near = [
                (c, v) for v, c in counts.items() if c >= need and abs(len(v) - len(token)) <= 2
            ]
            near = heapq.nlargest(30, near)
            scored = sorted(((jaro_winkler(token, v), v) for _, v in near), reverse=True)
            out = [v for s, v in scored[:8] if s >= 0.85]
        self._variants[token] = out
        return out

    def candidates(self, rec: Record, skip: int | None = None) -> list[int]:
        """Records of the same block worth scoring, best first."""
        members = self.blocks.get(rec.block)
        if not members:
            return []
        k = self.max_candidates
        if len(members) <= k:
            return [i for i in members if i != skip]
        found: list[tuple[str, list[int]]] = []
        for t in rec.tokens:
            post = self.postings.get((rec.block, t))
            if post is not None:
                found.append((t, post))
            else:
                for v in self.variants(t):
                    p = self.postings.get((rec.block, v))
                    if p is not None:
                        found.append((v, p))
        if not found:
            return []
        cap = max(200, len(members) // 20)
        found.sort(key=lambda x: len(x[1]))
        weights: dict[int, float] = {}
        rare = [post for _, post in found if len(post) <= cap]
        if rare:
            for post in rare:
                w = 1.0 / (1.0 + math.log(len(post)))
                for i in post:
                    weights[i] = weights.get(i, 0.0) + w
            # Common tokens only rank the records the rare ones found.
            for t, post in found[len(rare) :]:
                w = 1.0 / (1.0 + math.log(len(post)))
                for i in weights:
                    if t in self.records[i].tokens:
                        weights[i] += w
        else:
            # Every token is common: the records holding the most of the rarest ones.
            sets = [set(post) for _, post in found[:3]]
            pool = set.intersection(*sets) or sets[0]
            for i in sorted(pool)[: cap * 4]:
                weights[i] = float(sum(i in st for st in sets))
        weights.pop(skip, None)  # type: ignore[arg-type]
        exact = self.exact.get((rec.block, tuple(t.norm for t in rec.texts)), [])
        for i in exact:
            if i != skip:
                weights[i] = weights.get(i, 0.0) + 1e6
        best = heapq.nlargest(k, weights.items(), key=lambda kv: (kv[1], -kv[0]))
        return [i for i, _ in best]


def best_matches(
    index: Index,
    rec: Record,
    weights: Sequence[float],
    method: str,
    threshold: float,
    top: int,
    skip: int | None = None,
) -> list[tuple[float, int]]:
    """Up to `top` (score, record) pairs at or above the threshold, best first (ties: the
    earlier record)."""
    return scored_matches(index, rec, weights, method, threshold, skip)[:top]


def scored_matches(
    index: Index,
    rec: Record,
    weights: Sequence[float],
    method: str,
    threshold: float,
    skip: int | None = None,
) -> list[tuple[float, int]]:
    """Every candidate at or above the threshold as (score, record), best first."""
    scored = []
    for i in index.candidates(rec, skip):
        s = score(rec, index.records[i], weights, method)
        if s >= threshold:
            scored.append((s, i))
    scored.sort(key=lambda p: (-p[0], p[1]))
    return scored


@dataclass
class Match:
    """One reference row matched to an input row."""

    score: float
    ref: int
    confidence: float
    columns: list[float | None]


def confidence(scores: Sequence[float], k: int) -> float:
    """How sure the k-th match is the right one: its similarity times its share of the
    scores of every candidate at or above the threshold. One clear match keeps its
    similarity; two equally close candidates get half each (as SSIS _Confidence, it falls
    when other reference rows are nearly as similar)."""
    total = sum(scores)
    return scores[k] * scores[k] / total if total else 0.0


def make_record(values: Sequence[object], block: Sequence[object], opts: Normalize) -> Record:
    bkey = tuple("" if b is None else str(b).strip().casefold() for b in block)
    return Record(bkey, [Text.of(normalize(v, opts)) for v in values])


def lookup(
    inputs: Sequence[tuple[Sequence[object], Sequence[object]]],
    refs: Sequence[tuple[Sequence[object], Sequence[object]]],
    *,
    opts: Normalize,
    weights: Sequence[float],
    method: str = "combined",
    threshold: float = 0.8,
    top: int = 1,
    max_candidates: int = 12,
) -> list[list[tuple[float, int]]]:
    """Per input (values, block values): the best reference rows as (score, ref index)."""
    index = Index(max_candidates=max(max_candidates, top * 3))
    for vals, block in refs:
        rec = make_record(vals, block, opts)
        index.add_vocab(rec.tokens)
        index.add(rec)
    out = []
    for vals, block in inputs:
        rec = make_record(vals, block, opts)
        out.append(best_matches(index, rec, weights, method, threshold, top))
    return out


def lookup_matches(
    inputs: Sequence[tuple[Sequence[object], Sequence[object]]],
    refs: Sequence[tuple[Sequence[object], Sequence[object]]],
    *,
    opts: Normalize,
    weights: Sequence[float],
    method: str = "combined",
    threshold: float = 0.8,
    top: int = 1,
    max_candidates: int = 12,
) -> list[list[Match]]:
    """As `lookup`, with each match's confidence and per-column similarities."""
    index = Index(max_candidates=max(max_candidates, top * 3))
    for vals, block in refs:
        rec = make_record(vals, block, opts)
        index.add_vocab(rec.tokens)
        index.add(rec)
    out = []
    for vals, block in inputs:
        rec = make_record(vals, block, opts)
        hits = scored_matches(index, rec, weights, method, threshold)
        scores = [s for s, _ in hits]
        out.append(
            [
                Match(s, i, confidence(scores, k), column_scores(rec, index.records[i], method))
                for k, (s, i) in enumerate(hits[:top])
            ]
        )
    return out


def group(
    rows: Sequence[tuple[Sequence[object], Sequence[object]]],
    *,
    opts: Normalize,
    weights: Sequence[float],
    method: str = "combined",
    threshold: float = 0.85,
    max_candidates: int = 12,
) -> list[tuple[int, float]]:
    """Per row, in the given (canonical-first) order: (index of its group's canonical row,
    similarity to it). Each row joins the best earlier canonical row at or above the
    threshold, else starts a group of its own; comparing with canonical rows only keeps
    chains of near matches (A~B~C) from merging unlike rows."""
    got = _group(rows, opts, weights, method, threshold, max_candidates)
    return [(lead, s) for lead, s, _ in got]


def group_columns(
    rows: Sequence[tuple[Sequence[object], Sequence[object]]],
    *,
    opts: Normalize,
    weights: Sequence[float],
    method: str = "combined",
    threshold: float = 0.85,
    max_candidates: int = 12,
) -> list[tuple[int, float, list[float | None]]]:
    """As `group`, with each row's per-column similarity to its canonical row."""
    return _group(rows, opts, weights, method, threshold, max_candidates)


def _group(
    rows: Sequence[tuple[Sequence[object], Sequence[object]]],
    opts: Normalize,
    weights: Sequence[float],
    method: str,
    threshold: float,
    max_candidates: int,
) -> list[tuple[int, float, list[float | None]]]:
    recs = [make_record(v, b, opts) for v, b in rows]
    index = Index(max_candidates=max_candidates)
    for r in recs:
        index.add_vocab(r.tokens)
    leaders: list[int] = []
    out: list[tuple[int, float, list[float | None]]] = []
    for n, rec in enumerate(recs):
        hit = best_matches(index, rec, weights, method, threshold, 1)
        if hit:
            s, li = hit[0]
            lead = leaders[li]
            out.append((lead, s, column_scores(rec, recs[lead], method)))
        else:
            index.add(rec)
            leaders.append(n)
            out.append((n, 1.0, [None if not t.norm else 1.0 for t in rec.texts]))
    return out
