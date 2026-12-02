from __future__ import annotations

import fnmatch
import json
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from .metrics_parse import MetricsParseError, Sample, parse_samples, render_samples

LABEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
METRIC_PATTERN_RE = re.compile(r"^[A-Za-z_:*?\[\]0-9-]+$")


class ScrapeError(RuntimeError):
    """The sample source could not produce a usable exposition payload."""


class SampleConfigError(ScrapeError):
    """The sample source rejected a configuration payload (a client error)."""


class RuleError(ValueError):
    """A drop-list could not be parsed."""


class RoundLookupError(LookupError):
    """A requested round sequence is not available."""

    def __init__(self, seq: int, expired: bool = False) -> None:
        self.seq = seq
        self.expired = expired
        super().__init__(
            f"round {seq} has expired and left the retained history"
            if expired
            else f"round {seq} was never published"
        )


# ---------------------------------------------------------------------------
# Drop rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DropRule:
    """Drop ``labels`` from every series whose metric name matches ``metric``.

    ``metric`` is an fnmatch/glob pattern; ``*`` means every metric.  Rules only
    affect future rounds -- published rounds keep the labels they were admitted
    with.
    """

    metric: str
    labels: Tuple[str, ...]


RuleSet = Tuple[DropRule, ...]


def _split_label_list(raw: str, lineno: int) -> List[str]:
    parts = [p.strip() for p in raw.replace(" ", ",").split(",")]
    labels = [p for p in parts if p]
    if not labels:
        raise RuleError(f"line {lineno}: no label names given")
    for label in labels:
        if not LABEL_RE.match(label):
            raise RuleError(f"line {lineno}: invalid label name {label!r}")
    return labels


def parse_drop_rules(text: str) -> RuleSet:
    """Parse a drop list.

    Accepted line forms (blank lines and ``#`` comments are ignored)::

        instance                         # drop ``instance`` on every metric
        instance, tenant                 # drop both, on every metric
        *: instance                      # explicit global form
        http_requests_total: user_id     # scoped to one metric
        http_requests_total user_id      # same, whitespace form
        http_*: session_id               # glob metric selector

    Duplicate rules are merged.  Labels that do not occur are silently no-ops.
    """
    merged: Dict[str, List[str]] = {}
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if ":" in line:
            metric, rest = line.split(":", 1)
            metric = metric.strip()
            labels = _split_label_list(rest, lineno)
        else:
            tokens = line.split()
            if len(tokens) == 1 or any("," in t for t in tokens):
                # A bare label list (``instance`` / ``instance, tenant``)
                # applies to every metric.
                metric = "*"
                labels = _split_label_list(" ".join(tokens), lineno)
            elif len(tokens) == 2:
                metric, labels = tokens[0], _split_label_list(tokens[1], lineno)
            else:
                metric = tokens[0]
                labels = _split_label_list(" ".join(tokens[1:]), lineno)
        if not metric:
            raise RuleError(f"line {lineno}: empty metric selector")
        if not METRIC_PATTERN_RE.match(metric):
            raise RuleError(f"line {lineno}: invalid metric selector {metric!r}")
        bucket = merged.setdefault(metric, [])
        for label in labels:
            if label not in bucket:
                bucket.append(label)
    return tuple(DropRule(metric=m, labels=tuple(sorted(v))) for m, v in sorted(merged.items()))


def rules_to_text(rules: RuleSet) -> str:
    if not rules:
        return ""
    return "\n".join(f"{r.metric}: {', '.join(r.labels)}" for r in rules)


def apply_rules(sample: Sample, rules: RuleSet) -> Sample:
    if not rules:
        return sample
    dropped: List[str] = []
    for rule in rules:
        if fnmatch.fnmatchcase(sample.name, rule.metric):
            dropped.extend(rule.labels)
    if not dropped:
        return sample
    kept = {k: v for k, v in sample.labels.items() if k not in dropped}
    return Sample(name=sample.name, labels=kept, value=sample.value)


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Conflict:
    name: str
    labels: Tuple[Tuple[str, str], ...]  # effective labels after the drop list
    originals: Tuple[str, ...]  # original sample label sets, as scraped

    @property
    def label_text(self) -> str:
        if not self.labels:
            return "{}"
        return "{" + ", ".join(f'{k}="{v}"' for k, v in self.labels) + "}"


@dataclass(frozen=True)
class Admission:
    accepted: bool
    limit: int
    current_count: int
    prior_count: int
    shared_count: int
    distinct_count: int
    excess: int
    conflicts: Tuple[Conflict, ...]
    effective_samples: Tuple[Sample, ...]
    prior_round_seqs: Tuple[int, ...]
    overflow_series: Tuple[Tuple[str, Tuple[Tuple[str, str], ...]], ...] = ()

    @property
    def rejection_reason(self) -> Optional[str]:
        if self.accepted:
            return None
        if self.conflicts:
            return "collision"
        if self.excess:
            return "quota"
        return None

    # Short alias used by callers and the UI.
    reason = rejection_reason

    def to_dict(self, preview_limit: int = 100) -> dict:
        preview = [
            {
                "name": s.name,
                "labels": dict(s.labels),
                "label_text": s.label_text(),
                "value": s.value,
            }
            for s in self.effective_samples[:preview_limit]
        ]
        return {
            "accepted": self.accepted,
            "reason": self.rejection_reason,
            "limit": self.limit,
            "current_count": self.current_count,
            "prior_count": self.prior_count,
            "shared_count": self.shared_count,
            "distinct_count": self.distinct_count,
            "excess": self.excess,
            "prior_round_seqs": list(self.prior_round_seqs),
            "conflicts": [
                {
                    "name": c.name,
                    "series": f"{c.name}{c.label_text}",
                    "originals": list(c.originals),
                }
                for c in self.conflicts
            ],
            "overflow_series": [
                {"name": name, "labels": dict(labels), "label_text": _label_text(labels)}
                for name, labels in self.overflow_series[:preview_limit]
            ],
            "effective_samples": preview,
            "effective_count": len(self.effective_samples),
        }


def _label_text(labels: Sequence[Tuple[str, str]]) -> str:
    if not labels:
        return "{}"
    return "{" + ", ".join(f'{k}="{v}"' for k, v in labels) + "}"


def _series_key(sample: Sample) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    return (sample.name, tuple(sorted(sample.labels.items())))


def evaluate_round(samples: Sequence[Sample], rules: RuleSet, history: Sequence["PublishedRound"], limit: int) -> Admission:
    """Evaluate one candidate round against rule set and published history.

    Identity is metric name plus the *effective* label set after the drop list.
    Quota is the number of distinct series in the candidate round plus the two
    most recently published rounds; historical rounds carry the labels they had
    when they were published (they are never re-labelled by a later drop list).
    """
    effective = tuple(apply_rules(s, rules) for s in samples)

    groups: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], List[Sample]] = {}
    for original, transformed in zip(samples, effective):
        groups.setdefault(_series_key(transformed), []).append(original)
    conflicts = tuple(
        Conflict(
            name=key[0],
            labels=key[1],
            originals=tuple(s.label_text() for s in group),
        )
        for key, group in sorted(groups.items())
        if len(group) > 1
    )

    current_series = set(groups.keys())
    prior_rounds = list(history[-2:])
    prior_series = set()
    for round_ in prior_rounds:
        prior_series.update(round_.series)
    distinct = current_series | prior_series
    excess = max(0, len(distinct) - limit)
    accepted = not conflicts and excess == 0
    overflow = tuple(sorted(distinct - prior_series)) if excess else ()
    return Admission(
        accepted=accepted,
        limit=limit,
        current_count=len(current_series),
        prior_count=len(prior_series),
        shared_count=len(current_series & prior_series),
        distinct_count=len(distinct),
        excess=excess,
        conflicts=conflicts,
        effective_samples=effective,
        prior_round_seqs=tuple(r.seq for r in prior_rounds),
        overflow_series=overflow,
    )


# ---------------------------------------------------------------------------
# Published rounds and commit
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishedRound:
    seq: int
    published_at: float
    mode: str  # "normal" | "trial"
    rules: RuleSet
    samples: Tuple[Sample, ...]  # effective samples, frozen at publish time
    series: frozenset
    admission: Admission
    scraped_count: int
    # Raw samples exactly as scraped, before that round's drop list.  They are
    # the only place the pre-drop ("source") label sets survive, so source
    # tracing must read them; effective samples alone cannot be reversed.
    raw_samples: Tuple[Sample, ...] = ()

    def to_dict(self, preview_limit: int = 100) -> dict:
        return {
            "seq": self.seq,
            "published_at": self.published_at,
            "mode": self.mode,
            "rules": [{"metric": r.metric, "labels": list(r.labels)} for r in self.rules],
            "rules_text": rules_to_text(self.rules),
            "scraped_count": self.scraped_count,
            "distinct_count": len(self.series),
            "raw_sample_count": len(self.raw_samples),
            "admission": self.admission.to_dict(preview_limit=preview_limit),
            "samples": [
                {"name": s.name, "labels": dict(s.labels), "label_text": s.label_text(), "value": s.value}
                for s in self.samples[:preview_limit]
            ],
            "sample_count": len(self.samples),
            "raw_samples_truncated": len(self.raw_samples) > preview_limit,
        }


@dataclass(frozen=True)
class CommitResult:
    accepted: bool
    mode: str
    seq: Optional[int]
    admission: Admission
    applied_rules: RuleSet
    proposed_rules: RuleSet
    published_at: Optional[float]
    scraped_count: int

    def to_dict(self, preview_limit: int = 100) -> dict:
        return {
            "accepted": self.accepted,
            "mode": self.mode,
            "seq": self.seq,
            "published_at": self.published_at,
            "applied_rules": [{"metric": r.metric, "labels": list(r.labels)} for r in self.applied_rules],
            "applied_rules_text": rules_to_text(self.applied_rules),
            "proposed_rules": [{"metric": r.metric, "labels": list(r.labels)} for r in self.proposed_rules],
            "proposed_rules_text": rules_to_text(self.proposed_rules),
            "admission": self.admission.to_dict(preview_limit=preview_limit),
        }


# ---------------------------------------------------------------------------
# Source tracing across two published rounds
# ---------------------------------------------------------------------------


def _source_key(sample: Sample) -> Tuple[str, Tuple[Tuple[str, str], ...]]:
    """Source identity: metric name plus the sample's *full* label set.

    Sources are identified by the pre-drop labels, i.e. the raw scraped
    samples, never by the effective (post-drop) external labels.
    """
    return (sample.name, tuple(sorted(sample.labels.items())))


def _sample_out(sample: Optional[Sample]) -> Optional[dict]:
    if sample is None:
        return None
    return {
        "name": sample.name,
        "labels": dict(sample.labels),
        "label_text": sample.label_text(),
        "value": sample.value,
    }


@dataclass(frozen=True)
class SourceTrace:
    """Where one externally exposed series gets its samples in two rounds.

    ``external_key`` identifies the queried series: metric name plus the
    effective label set of the earlier round.  Each ``*_entry`` reports the
    raw sample(s) and the effective sample backing the series in that round.
    Source presence is judged on the raw samples of the later round, so a
    re-labelled source (``relabelled``) stays distinct from a source that has
    vanished (``missing``).
    """

    earlier_seq: int
    later_seq: int
    metric: str
    external_labels: Tuple[Tuple[str, str], ...]
    external_label_text: str
    earlier_external: Optional[Sample]
    earlier_sources: Tuple[Sample, ...]
    later_external: Optional[Sample]
    later_sources: Tuple[Sample, ...]
    later_status: str  # "same" | "relabelled" | "missing"
    source_changed: bool
    later_missing: bool
    later_new_external: Optional[Sample] = None

    def to_dict(self) -> dict:
        return {
            "earlier_seq": self.earlier_seq,
            "later_seq": self.later_seq,
            "metric": self.metric,
            "external_labels": dict(self.external_labels),
            "external_label_text": self.external_label_text,
            "source_changed": self.source_changed,
            "later_missing": self.later_missing,
            "later_status": self.later_status,
            "earlier": {
                "external": _sample_out(self.earlier_external),
                "sources": [_sample_out(s) for s in self.earlier_sources],
            },
            "later": {
                "external": _sample_out(self.later_external),
                "new_external": _sample_out(self.later_new_external),
                "sources": [_sample_out(s) for s in self.later_sources],
            },
        }


def trace_sources(earlier: "PublishedRound", later: "PublishedRound", external_key: Tuple) -> SourceTrace:
    """Trace one external series from ``earlier`` into ``later``.

    ``external_key`` is a series key (metric name, sorted effective labels)
    taken from the earlier round.  The source is the raw sample (or the group
    of raw samples, under a pre-drop rule set) that produced the series.  In
    the later round:

    * the same raw source still exists and maps to the same external label
      set -> ``same``;
    * the same raw source still exists but now maps to a different external
      label set -> ``relabelled`` (the new external sample is reported);
    * the raw source has no sample at all -> ``missing``.
    """
    metric, label_pairs = external_key
    external_labels: Tuple[Tuple[str, str], ...] = tuple(label_pairs)
    label_text = _label_text(external_labels)

    earlier_effective = [s for s in earlier.samples if _series_key(s) == external_key]
    if not earlier_effective:
        raise KeyError(f"series {metric}{label_text} is not part of round {earlier.seq}")
    # Every admitted round is collision-free, so an effective key maps to
    # exactly one effective sample and a non-empty group of raw sources.
    earlier_external = earlier_effective[0]
    earlier_sources = tuple(s for s in earlier.raw_samples if apply_rules(s, earlier.rules) == earlier_external)
    if not earlier_sources:
        # Defensive fallback: a round without stored raw samples (e.g. one
        # constructed directly in tests) traces via its effective sample.
        earlier_sources = (earlier_external,)

    later_raw_by_source: Dict[Tuple, List[Sample]] = {}
    for raw in later.raw_samples:
        later_raw_by_source.setdefault(_source_key(raw), []).append(raw)
    surviving: List[Sample] = []
    for source in earlier_sources:
        surviving.extend(later_raw_by_source.get(_source_key(source), ()))

    later_external = next((s for s in later.samples if _series_key(s) == external_key), None)

    if not surviving:
        # Old source has no raw sample at all.  The external series may have
        # vanished with it, or may still be served by a different raw source.
        later_status = "missing"
        later_sources: Tuple[Sample, ...] = ()
        later_new_external = None
        source_changed = later_external is not None
        if later_external is not None:
            # Surface whichever raw sample now backs the same external label
            # set, so a source swap is not confused with a plain disappearance.
            later_sources = tuple(
                raw for raw in later.raw_samples if _series_key(apply_rules(raw, later.rules)) == external_key
            )
    else:
        # Raw -> effective mapping under the later round's own rules.
        mapped_keys = {_series_key(apply_rules(s, later.rules)) for s in surviving}
        later_sources = tuple(surviving)
        if external_key in mapped_keys:
            later_status = "same"
            source_changed = False
            later_new_external = None
        else:
            later_status = "relabelled"
            source_changed = True
            new_key = next(iter(mapped_keys)) if len(mapped_keys) == 1 else None
            later_new_external = (
                next((s for s in later.samples if _series_key(s) == new_key), None)
                if new_key is not None
                else None
            )

    return SourceTrace(
        earlier_seq=earlier.seq,
        later_seq=later.seq,
        metric=metric,
        external_labels=external_labels,
        external_label_text=label_text,
        earlier_external=earlier_external,
        earlier_sources=earlier_sources,
        later_external=later_external,
        later_sources=later_sources,
        later_status=later_status,
        source_changed=source_changed,
        later_missing=later_status == "missing",
        later_new_external=later_new_external,
    )


# ---------------------------------------------------------------------------
# Default scraper
# ---------------------------------------------------------------------------


def default_scrape(url: str, timeout: float) -> str:
    request = urllib.request.Request(url, headers={"Accept": "text/plain"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            body = response.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as exc:
        raise ScrapeError(f"scrape {url} failed: {exc}") from exc
    except TimeoutError as exc:
        raise ScrapeError(f"scrape {url} timed out after {timeout}s") from exc
    if status != 200:
        raise ScrapeError(f"scrape {url} returned HTTP {status}")
    if not body.strip():
        raise ScrapeError(f"scrape {url} returned an empty payload")
    return body


# ---------------------------------------------------------------------------
# Service: jobs, commit ordering, published snapshot
# ---------------------------------------------------------------------------


@dataclass
class ScrapeJob:
    id: str
    mode: str
    rules_text: Optional[str]
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    error: Optional[str] = None
    scraped_count: int = 0
    result: Optional[CommitResult] = None
    attempts: int = 0

    TERMINAL = {"accepted", "rejected", "failed"}

    def to_dict(self, preview_limit: int = 100) -> dict:
        return {
            "id": self.id,
            "mode": self.mode,
            "status": self.status,
            "rules_text": self.rules_text,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "scraped_count": self.scraped_count,
            "attempts": self.attempts,
            "result": self.result.to_dict(preview_limit=preview_limit) if self.result else None,
        }


class OpsService:
    """Owns the drop rules, published history and the external /metrics snapshot.

    Commits are serialized by ``_lock``; the round sequence number is assigned
    at commit time, so concurrent scrapes are accounted for in publish order
    regardless of which capture started or finished first.
    """

    def __init__(
        self,
        limit: int,
        sample_url: str,
        scrape_timeout: float = 5.0,
        scraper=None,
        max_workers: int = 4,
        history_limit: int = 100,
        sample_base: Optional[str] = None,
    ) -> None:
        if limit < 1:
            raise ValueError("series limit must be >= 1")
        self._limit = int(limit)
        self._sample_url = sample_url
        self._scrape_timeout = float(scrape_timeout)
        self._scraper = scraper or default_scrape
        self._sample_base = sample_base or _derive_base(sample_url)
        self._history_limit = max(3, history_limit)
        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)
        self._rules: RuleSet = ()
        self._history: List[PublishedRound] = []
        self._last: Optional[PublishedRound] = None
        self._seq = 0
        self._jobs: Dict[str, ScrapeJob] = {}
        self._active = 0
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="scrape")

    # -- public state -------------------------------------------------------

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def sample_url(self) -> str:
        return self._sample_url

    @property
    def sample_base(self) -> str:
        return self._sample_base

    def current_rules(self) -> RuleSet:
        with self._lock:
            return self._rules

    def last_published(self) -> Optional[PublishedRound]:
        with self._lock:
            return self._last

    def history(self) -> List[PublishedRound]:
        with self._lock:
            return list(self._history)

    def get_round(self, seq: int) -> PublishedRound:
        """Return the retained round with sequence ``seq``.

        Raises :class:`RoundLookupError` distinguishing a sequence that was
        never published from one that aged out of the retained history.
        """
        with self._lock:
            for round_ in self._history:
                if round_.seq == seq:
                    return round_
            if self._history and seq > self._history[0].seq and seq <= self._history[-1].seq:
                # Inside the observed range but gone: it was compacted away.
                raise RoundLookupError(seq, expired=True)
            raise RoundLookupError(seq, expired=bool(self._history) and seq < self._history[0].seq)

    def trace(
        self, earlier_seq: int, later_seq: int, metric: str, labels: Dict[str, str]
    ) -> Tuple[SourceTrace, Tuple[PublishedRound, PublishedRound]]:
        """Run a source-trace query between two retained published rounds.

        Both rounds are snapshotted inside the lock, then the comparison runs
        on the frozen dataclasses without holding it, so publishing continues
        normally during the query.  Because the rounds themselves are frozen,
        a round moved out of history mid-query still produces a full result.
        """
        with self._lock:
            earlier = self.get_round(earlier_seq)
            later = self.get_round(later_seq)
        if earlier.seq >= later.seq:
            raise ValueError("earlier_seq must be strictly smaller than later_seq")
        external_key = (metric, tuple(sorted(labels.items())))
        return trace_sources(earlier, later, external_key), (earlier, later)

    def quota_preview(self) -> dict:
        """What the next round would share with the two most recent rounds."""
        with self._lock:
            prior_rounds = self._history[-2:]
            series_map: Dict[Tuple, List[int]] = {}
            for round_ in prior_rounds:
                for key in round_.series:
                    series_map.setdefault(key, []).append(round_.seq)
            entries = [
                {
                    "name": key[0],
                    "labels": dict(key[1]),
                    "label_text": _label_text(key[1]),
                    "rounds": sorted(set(seqs)),
                }
                for key, seqs in sorted(series_map.items())
            ]
            return {
                "limit": self._limit,
                "occupied": len(series_map),
                "remaining": max(0, self._limit - len(series_map)),
                "round_seqs": [r.seq for r in prior_rounds],
                "series": entries,
            }

    def served_samples(self) -> Tuple[Sample, ...]:
        with self._lock:
            return self._last.samples if self._last else ()

    def served_meta(self) -> dict:
        with self._lock:
            if not self._last:
                return {"seq": None, "published_at": None, "sample_count": 0}
            return {
                "seq": self._last.seq,
                "published_at": self._last.published_at,
                "sample_count": len(self._last.samples),
                "rules_text": rules_to_text(self._last.rules),
            }

    def render_served(self) -> str:
        return render_samples(self.served_samples())

    # -- commits ------------------------------------------------------------

    def _commit_locked(self, samples: Sequence[Sample], mode: str, rules: RuleSet, scraped_count: int) -> CommitResult:
        admission = evaluate_round(samples, rules, self._history, self._limit)
        proposed = rules
        if not admission.accepted:
            return CommitResult(
                accepted=False,
                mode=mode,
                seq=None,
                admission=admission,
                applied_rules=self._rules,
                proposed_rules=proposed,
                published_at=None,
                scraped_count=scraped_count,
            )
        seq = self._seq + 1
        now = time.time()
        round_ = PublishedRound(
            seq=seq,
            published_at=now,
            mode=mode,
            rules=rules,
            samples=admission.effective_samples,
            series=frozenset(_series_key(s) for s in admission.effective_samples),
            admission=admission,
            scraped_count=scraped_count,
            raw_samples=tuple(samples),
        )
        self._seq = seq
        self._history.append(round_)
        if len(self._history) > self._history_limit:
            self._history = self._history[-self._history_limit :]
        # Rules and externally served samples change together, under one lock.
        self._rules = rules
        self._last = round_
        return CommitResult(
            accepted=True,
            mode=mode,
            seq=seq,
            admission=admission,
            applied_rules=rules,
            proposed_rules=proposed,
            published_at=now,
            scraped_count=scraped_count,
        )

    def commit(self, samples: Sequence[Sample], mode: str = "normal", proposed_rules: Optional[RuleSet] = None) -> CommitResult:
        if mode not in ("normal", "trial"):
            raise ValueError("mode must be 'normal' or 'trial'")
        if mode == "trial" and proposed_rules is None:
            raise ValueError("trial commits require a proposed drop rule set")
        with self._lock:
            rules = proposed_rules if mode == "trial" else self._rules
            return self._commit_locked(samples, mode, rules, len(samples))

    # -- scraping jobs ------------------------------------------------------

    def start_scrape(
        self,
        mode: str = "normal",
        drop_rules_text: Optional[str] = None,
        retries: int = 0,
        sample_url: Optional[str] = None,
    ) -> ScrapeJob:
        if mode not in ("normal", "trial"):
            raise ValueError("mode must be 'normal' or 'trial'")
        proposed: Optional[RuleSet] = None
        if mode == "trial":
            proposed = parse_drop_rules(drop_rules_text or "")
        job = ScrapeJob(id=uuid.uuid4().hex[:10], mode=mode, rules_text=drop_rules_text if mode == "trial" else None)
        with self._lock:
            self._jobs[job.id] = job
            self._active += 1
            self._compact_jobs()
        url = sample_url or self._sample_url
        self._executor.submit(self._run_job, job.id, mode, proposed, retries, url)
        return self._snapshot_job(job.id)

    def _run_job(self, job_id: str, mode: str, proposed: Optional[RuleSet], retries: int, url: str) -> None:
        with self._lock:
            job = self._jobs[job_id]
            job.status = "capturing"
            job.started_at = time.time()
        payload: Optional[str] = None
        error: Optional[str] = None
        for attempt in range(retries + 1):
            with self._lock:
                job.attempts = attempt + 1
            try:
                payload = self._scraper(url, self._scrape_timeout)
                error = None
                break
            except Exception as exc:  # noqa: BLE001 - surfaced to the UI
                error = f"{type(exc).__name__}: {exc}"
                if attempt < retries:
                    time.sleep(min(2.0, 0.5 * (attempt + 1)))
        samples: Optional[List[Sample]] = None
        if payload is not None:
            try:
                samples = parse_samples(payload)
                if not samples:
                    error = "scrape returned no samples"
                    samples = None
            except MetricsParseError as exc:
                error = f"MetricsParseError: {exc}"
                samples = None

        if samples is None:
            with self._lock:
                job.status = "failed"
                job.error = error or "scrape failed"
                job.finished_at = time.time()
                self._finish_active()
            return

        # Only the commit crosses the serialization point, so a slow/failed
        # capture never blocks other jobs and never touches served samples.
        try:
            result = self.commit(samples, mode=mode, proposed_rules=proposed)
        except Exception as exc:  # noqa: BLE001 - keep the job observable
            with self._lock:
                job.status = "failed"
                job.error = f"commit {type(exc).__name__}: {exc}"
                job.finished_at = time.time()
        else:
            with self._lock:
                job.result = result
                job.scraped_count = result.scraped_count
                job.status = "accepted" if result.accepted else "rejected"
                job.error = None
                job.finished_at = time.time()
        finally:
            with self._lock:
                self._finish_active()

    def _finish_active(self) -> None:
        self._active = max(0, self._active - 1)
        self._idle.notify_all()

    def _compact_jobs(self, keep: int = 200) -> None:
        if len(self._jobs) <= keep:
            return
        terminal = [j for j in self._jobs.values() if j.status in ScrapeJob.TERMINAL]
        terminal.sort(key=lambda j: j.finished_at or j.created_at)
        for job in terminal[: len(self._jobs) - keep]:
            self._jobs.pop(job.id, None)

    def _snapshot_job(self, job_id: str) -> ScrapeJob:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            return self._copy_job(job)

    @staticmethod
    def _copy_job(job: ScrapeJob) -> ScrapeJob:
        # Dataclass copy so callers can serialize without holding the lock.
        return ScrapeJob(
            id=job.id,
            mode=job.mode,
            rules_text=job.rules_text,
            status=job.status,
            created_at=job.created_at,
            started_at=job.started_at,
            finished_at=job.finished_at,
            error=job.error,
            scraped_count=job.scraped_count,
            result=job.result,
            attempts=job.attempts,
        )

    def get_job(self, job_id: str) -> Optional[ScrapeJob]:
        with self._lock:
            job = self._jobs.get(job_id)
            return self._copy_job(job) if job else None

    def jobs(self) -> List[ScrapeJob]:
        with self._lock:
            return [self._copy_job(j) for j in sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)]

    def wait_idle(self, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        with self._lock:
            while self._active > 0:
                remaining = deadline - time.time()
                if remaining <= 0:
                    return False
                self._idle.wait(remaining)
            return True

    def seed(self, retries: int = 2) -> ScrapeJob:
        return self.start_scrape(mode="normal", retries=retries)

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    # -- sample-source proxy ------------------------------------------------

    def fetch_sample_status(self, timeout: float = 3.0) -> dict:
        url = f"{self._sample_base}/api/status"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ScrapeError(f"sample source unreachable at {self._sample_base}: {exc}") from exc

    def configure_sample(self, payload: dict, timeout: float = 3.0) -> dict:
        url = f"{self._sample_base}/api/config"
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = exc.read().decode("utf-8")
            except Exception:  # noqa: BLE001
                detail = str(exc)
            if 400 <= exc.code < 500:
                raise SampleConfigError(f"sample source rejected config: {detail.strip()}") from exc
            raise ScrapeError(f"sample source returned HTTP {exc.code}: {detail.strip()}") from exc
        except urllib.error.URLError as exc:
            raise ScrapeError(f"sample source unreachable at {self._sample_base}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ScrapeError(f"sample source unreachable at {self._sample_base}: {exc}") from exc

    def reset_sample(self, timeout: float = 3.0) -> dict:
        """Reset the sample source to its defaults."""
        url = f"{self._sample_base}/api/reset"
        request = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise ScrapeError(f"sample source unreachable at {self._sample_base}: {exc}") from exc

    def state(self) -> dict:
        with self._lock:
            history = list(self._history)
            jobs = [self._copy_job(j) for j in sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)]
            rules = self._rules
            last = self._last
        quota = self.quota_preview()
        return {
            "limit": self._limit,
            "sample_url": self._sample_url,
            "sample_base": self._sample_base,
            "rules": [{"metric": r.metric, "labels": list(r.labels)} for r in rules],
            "rules_text": rules_to_text(rules),
            "quota": quota,
            "last": last.to_dict() if last else None,
            "history": [r.to_dict() for r in reversed(history)],
            "jobs": [j.to_dict() for j in jobs],
        }


def _derive_base(sample_url: str) -> str:
    if sample_url.endswith("/metrics"):
        return sample_url[: -len("/metrics")]
    return sample_url.rstrip("/")


def format_label_text(labels: Dict[str, str]) -> str:
    return _label_text(tuple(sorted(labels.items())))


__all__ = [
    "Admission",
    "CommitResult",
    "Conflict",
    "DropRule",
    "OpsService",
    "PublishedRound",
    "RoundLookupError",
    "RuleError",
    "RuleSet",
    "SampleConfigError",
    "ScrapeError",
    "ScrapeJob",
    "SourceTrace",
    "apply_rules",
    "default_scrape",
    "evaluate_round",
    "format_label_text",
    "parse_drop_rules",
    "rules_to_text",
    "trace_sources",
]
