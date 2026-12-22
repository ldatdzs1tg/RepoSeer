from scripts.label_d09_package_cessation import (
    balance,
    classify_snapshot,
    verified_late_releases,
)

CUTOFF = "2021-01-01T00:00:00.000Z"
END = "2022-01-01T00:00:00.000Z"
PACKAGE = "pypi:example"


def release_censuses(new_dates):
    times = ["2020-12-01T00:00:00.000Z", *new_dates]
    history = [
        {"version": str(i), "uploaded_at": time, "available_at": time, "sha256": str(i) * 64}
        for i, time in enumerate(times)
    ]
    publisher = {
        row["version"]: (row["uploaded_at"], row["available_at"], {row["sha256"]})
        for row in history
    }
    return history, publisher


def test_continued_maintenance_requires_matching_late_releases_in_distinct_months():
    early = "2021-03-03T00:00:00.000Z"
    late = "2021-12-12T00:00:00.000Z"
    history, publisher = release_censuses([early, late])
    proof, reason = verified_late_releases(history, publisher, CUTOFF, END)
    assert reason is None
    assert proof["months_with_new_versions"] == 2
    assert proof["late_release_at"] == late

    history, publisher = release_censuses([early, "2021-03-04T00:00:00.000Z"])
    assert verified_late_releases(history, publisher, CUTOFF, END) == (
        None,
        "insufficient_recent_maintenance_evidence",
    )
    history, publisher = release_censuses([early, late])
    del publisher["2"]
    assert verified_late_releases(history, publisher, CUTOFF, END) == (
        None,
        "release_censuses_disagree",
    )


def test_silence_and_unresolved_terminal_notices_abstain():
    row = {"package_id": PACKAGE, "cutoff_at": CUTOFF, "horizon_end_at": END, "label": 1}
    assert classify_snapshot(row, {}, {}, {}, set(), set(), {})[:2] == (
        None,
        "publishing_silence_is_unverified",
    )
    event = {(PACKAGE, CUTOFF): {"event_id": "matched"}}
    draft = {(PACKAGE, CUTOFF): {"suggestion_reason": "cessation_maintenance_conflict"}}
    assert classify_snapshot(row, event, {}, {}, set(), set(), draft)[:2] == (
        None,
        "cessation_or_transition_evidence_requires_resolution",
    )
    assert classify_snapshot(row, event, {}, {}, set(), set(), {}) == (
        1,
        "publisher_confirmed_cessation",
        {"event_id": "matched"},
    )


def test_balance_keeps_unique_identities_and_prefers_nearby_cutoff():
    def snapshot(subject, group, cutoff, label, allowed=True):
        return {
            "package_id": f"pypi:{subject}",
            "identity_group_id": group,
            "cutoff_at": cutoff,
            "label": label,
            "eligible_for_balanced_research": allowed,
            "strict_model_a_eligible": False,
        }

    rows = [
        snapshot("a", "repo1", CUTOFF, 1),
        snapshot("a-alias", "repo1", "2021-02-01T00:00:00.000Z", 1),
        snapshot("a-earlier", "repo1", CUTOFF, 0),
        snapshot("held-out", "repo2", CUTOFF, 0, allowed=False),
        snapshot("near", "repo3", "2021-01-31T00:00:00.000Z", 0),
        snapshot("far", "repo4", "2019-01-01T00:00:00.000Z", 0),
    ]
    result = balance(rows, 42)
    assert [row["label"] for row in result] == [1, 0]
    assert result[1]["package_id"] == "pypi:near"
    assert len({row["identity_group_id"] for row in result}) == 2
