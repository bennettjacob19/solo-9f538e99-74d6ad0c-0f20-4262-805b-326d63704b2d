from __future__ import annotations

import pytest

from app.core import (
    OpsService,
    RoundLookupError,
    parse_drop_rules,
    trace_sources,
)
from app.metrics_parse import Sample, render_samples


def s(name, labels, value=1.0):
    return Sample(name=name, labels=dict(labels), value=value)


def make_service(limit=50, history_limit=None):
    calls = {"n": 0}
    payload_holder = {"text": ""}

    def scraper(url, timeout):
        calls["n"] += 1
        return payload_holder["text"]

    service = OpsService(
        limit=limit,
        sample_url="http://example/metrics",
        scraper=scraper,
        sample_base="http://example",
        history_limit=history_limit or 100,
    )
    return service, calls, payload_holder


def publish(service, holder, samples, mode="normal", rules_text=None):
    holder["text"] = render_samples(samples)
    rules = parse_drop_rules(rules_text or "") if rules_text is not None else None
    result = service.commit(samples, mode=mode, proposed_rules=rules)
    assert result.accepted, result.admission
    return result


def ext_key(sample):
    return (sample.name, tuple(sorted(sample.labels.items())))


# ---------------------------------------------------------------------------
# Pure-function behaviour on published rounds
# ---------------------------------------------------------------------------


def test_same_source_kept_under_unchanged_rules():
    service, _, holder = make_service()
    raw = [s("m", {"instance": "a", "user_id": "u1"}, 10)]
    publish(service, holder, raw)
    publish(service, holder, [s("m", {"instance": "a", "user_id": "u1"}, 11)])
    r1, r2 = service.history()
    trace = trace_sources(r1, r2, ext_key(r1.samples[0]))
    assert trace.later_status == "same"
    assert trace.source_changed is False
    assert trace.later_missing is False
    assert trace.earlier_sources[0].value == 10
    assert trace.later_sources[0].value == 11
    # The raw source retains the full pre-drop label set.
    assert trace.earlier_sources[0].labels == {"instance": "a", "user_id": "u1"}
    assert trace.later_external.value == 11


def test_relabelled_source_is_distinct_from_missing_source():
    """After a new drop rule, the same raw source survives under a new label."""
    service, _, holder = make_service()
    raw1 = [s("m", {"instance": "a", "user_id": "u1"}, 1)]
    publish(service, holder, raw1)  # round 1: full labels
    # Round 2 drops instance: the same raw series now exposes fewer labels.
    raw2 = [s("m", {"instance": "a", "user_id": "u1"}, 2)]
    publish(service, holder, raw2, mode="trial", rules_text="instance")
    r1, r2 = service.history()

    old_key = ext_key(r1.samples[0])  # instance still present in round 1
    trace = trace_sources(r1, r2, old_key)
    assert trace.later_status == "relabelled"
    assert trace.source_changed is True
    assert trace.later_missing is False
    # Old external label set no longer exists in the later round ...
    assert trace.later_external is None
    # ... but the source is still there, and its new external label is reported.
    assert trace.later_new_external is not None
    assert trace.later_new_external.labels == {"user_id": "u1"}
    assert trace.later_sources[0].labels == {"instance": "a", "user_id": "u1"}


def test_vanished_source_is_missing_even_when_external_series_reused():
    """A different raw source feeding the same external label set = source swap.

    Both rounds drop ``instance``, so the queried external label set
    ``{user_id=u1}`` exists in both rounds; only the raw source behind it
    changes (instance a -> b).
    """
    service, _, holder = make_service()
    publish(
        service,
        holder,
        [s("m", {"instance": "a", "user_id": "u1"}, 1)],
        mode="trial",
        rules_text="instance",
    )
    publish(
        service,
        holder,
        [s("m", {"instance": "b", "user_id": "u1"}, 2)],
    )
    r1, r2 = service.history()
    trace = trace_sources(r1, r2, ext_key(r1.samples[0]))
    assert trace.later_status == "missing"
    assert trace.later_missing is True
    assert trace.source_changed is True
    assert len(trace.later_sources) == 1
    assert trace.later_sources[0].labels == {"instance": "b", "user_id": "u1"}
    assert trace.later_new_external is None
    # The external series itself is still served, by another source.
    assert trace.later_external is not None
    assert trace.later_external.value == 2


def test_missing_source_with_external_series_gone():
    service, _, holder = make_service()
    publish(service, holder, [s("m", {"instance": "a"}, 1)])
    publish(service, holder, [s("n", {"instance": "z"}, 9)])
    r1, r2 = service.history()
    trace = trace_sources(r1, r2, ext_key(r1.samples[0]))
    assert trace.later_status == "missing"
    assert trace.later_missing is True
    # The whole external series vanished with its source: nothing feeds it now.
    assert trace.source_changed is False
    assert trace.later_external is None


def test_unknown_series_in_earlier_round_raises():
    service, _, holder = make_service()
    publish(service, holder, [s("m", {"a": "1"})])
    publish(service, holder, [s("m", {"a": "1"})])
    r1, r2 = service.history()
    with pytest.raises(KeyError):
        trace_sources(r1, r2, ("m", (("a", "nope"),)))


def test_value_change_alone_is_not_a_source_change():
    service, _, holder = make_service()
    publish(service, holder, [s("m", {"a": "1"}, 100)])
    publish(service, holder, [s("m", {"a": "1"}, 250)])
    r1, r2 = service.history()
    trace = trace_sources(r1, r2, ext_key(r1.samples[0]))
    assert trace.later_status == "same"
    assert trace.source_changed is False
    assert trace.later_sources[0].value == 250


def test_raw_source_mapping_uses_each_rounds_own_rules():
    """The same raw source maps through each round's rules as published."""
    service, _, holder = make_service()
    # Round 1 drops instance; round 2 keeps the same raw source but drops a
    # different label, so its effective label set changes again.
    publish(
        service,
        holder,
        [s("m", {"instance": "a", "user_id": "u1", "region": "eu"}, 1)],
        mode="trial",
        rules_text="instance",
    )
    publish(
        service,
        holder,
        [s("m", {"instance": "a", "user_id": "u1", "region": "eu"}, 2)],
        mode="trial",
        rules_text="instance, region",
    )
    r1, r2 = service.history()
    trace = trace_sources(r1, r2, ext_key(r1.samples[0]))
    assert trace.later_status == "relabelled"
    assert trace.later_new_external.labels == {"user_id": "u1"}
    assert len(trace.earlier_sources) == 1 and len(trace.later_sources) == 1


# ---------------------------------------------------------------------------
# OpsService: lookup, expiry and lock-free tracing
# ---------------------------------------------------------------------------


def test_get_round_distinguishes_expired_from_never_published():
    service, _, holder = make_service(history_limit=3)
    for i in range(5):
        publish(service, holder, [s("m", {"i": str(i)})])
    retained = [r.seq for r in service.history()]
    assert retained == [3, 4, 5]
    with pytest.raises(RoundLookupError) as expired:
        service.get_round(1)
    assert expired.value.expired is True
    with pytest.raises(RoundLookupError) as missing:
        service.get_round(99)
    assert missing.value.expired is False


def test_trace_returns_full_result_after_round_expires_mid_query():
    service, _, holder = make_service(history_limit=3)
    for i in range(3):
        publish(service, holder, [s("m", {"i": str(i)}, i)])
    # Simulate the documented flow: snapshot both rounds first ...
    earlier = service.get_round(1)
    later = service.get_round(3)
    # ... then round 1 ages out while the query is still being worked on.
    publish(service, holder, [s("m", {"i": "99"}, 99)])
    assert service.get_round  # sanity
    with pytest.raises(RoundLookupError):
        service.get_round(1)
    # The frozen snapshot still yields a complete answer.
    trace = trace_sources(earlier, later, ext_key(earlier.samples[0]))
    assert trace.earlier_seq == 1 and trace.later_seq == 3
    assert trace.to_dict()["metric"] == "m"


def test_service_trace_validates_order_and_unknown_rounds():
    service, _, holder = make_service()
    publish(service, holder, [s("m", {"a": "1"})])
    publish(service, holder, [s("m", {"a": "1"})])
    with pytest.raises(ValueError):
        service.trace(2, 1, "m", {"a": "1"})
    with pytest.raises(RoundLookupError):
        service.trace(1, 5, "m", {"a": "1"})


def test_published_rounds_keep_raw_samples_with_pre_drop_labels():
    service, _, holder = make_service()
    raw = [s("m", {"instance": "a", "user_id": "u1"}, 7)]
    publish(service, holder, raw, mode="trial", rules_text="instance")
    round_ = service.last_published()
    assert round_.samples[0].labels == {"user_id": "u1"}
    assert round_.raw_samples[0].labels == {"instance": "a", "user_id": "u1"}
    assert round_.to_dict()["raw_sample_count"] == 1
