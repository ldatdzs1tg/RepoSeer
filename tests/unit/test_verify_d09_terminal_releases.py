from hashlib import sha256

import pytest
from scripts.verify_d09_paired_retirements import notice as paired_notice
from scripts.verify_d09_terminal_releases import INACTIVE, check_candidate, classify_notice

SUBJECT = "pypi:example"
FIRST = "2021-01-01T12:00:00.000Z"
TERMINAL = "2022-01-01T12:00:00.000Z"
AFTER = "2022-02-01T12:00:00.000Z"
RETRIEVED = "2024-01-01T00:00:00.000Z"
ANNOUNCEMENT = (
    "2.0 (2022-01-01)\n----------------\n"
    "Formally deprecate and archive the project; this package is no longer maintained."
)


def distribution(timestamp, character):
    return {"upload_time_iso_8601": timestamp, "digests": {"sha256": character * 64}}


def archive(version, timestamp, character):
    return {
        "version": version,
        "uploaded_at": timestamp,
        "available_at": timestamp,
        "sha256": character * 64,
    }


def terminal_payload():
    return {
        "info": {
            "name": "example",
            "version": "2.0",
            "description": ANNOUNCEMENT,
            "classifiers": [INACTIVE],
        },
        "releases": {"1.0": [distribution(FIRST, "a")], "2.0": [distribution(TERMINAL, "b")]},
    }


def checked_predecessor(tmp_path, description):
    import json

    path = tmp_path / "prior.json"
    bytes_ = json.dumps(
        {
            "info": {"name": "example", "version": "1.0", "description": description},
            "urls": [distribution(FIRST, "a")],
        }
    ).encode()
    path.write_bytes(bytes_)
    return {
        (SUBJECT, "1.0"): {
            (
                RETRIEVED,
                str(path),
                sha256(bytes_).hexdigest(),
                "https://pypi.org/pypi/example/1.0/json",
            )
        }
    }


@pytest.mark.parametrize(
    ("description", "classifiers"),
    [
        ("This package is no longer maintained.", [INACTIVE]),
        (ANNOUNCEMENT.replace("2022-01-01", "2021-12-31"), [INACTIVE]),
        (ANNOUNCEMENT, []),
        (
            "The maintainers of dependency decided to discontinue support of this package "
            "effective today.",
            [INACTIVE],
        ),
        ("2.0 (2022-01-01)\nDrop support for Python 2.7 because it is unmaintained.", [INACTIVE]),
        (ANNOUNCEMENT.replace("this package", "that dependency"), [INACTIVE]),
        (ANNOUNCEMENT.replace("this package", "\n1.0 (2021-01-01)\nthis package"), [INACTIVE]),
    ],
)
def test_ambiguous_scope_date_or_authority_stays_a_lead(description, classifiers):
    result, citations = classify_notice(description, SUBJECT, "2.0", TERMINAL[:10], classifiers)
    assert result == "ambiguous_terminal_language"
    assert citations == []


def test_source_checked_terminal_release_stays_a_shadow_event(tmp_path):
    result = check_candidate(
        SUBJECT,
        terminal_payload(),
        {"retrieved_at": RETRIEVED},
        [archive("1.0", FIRST, "a"), archive("2.0", TERMINAL, "b")],
        checked_predecessor(tmp_path, "Initial package release."),
        {},
    )
    assert result["status"] == "passes_shadow_checks"
    assert result["candidate_effective_at"] == TERMINAL
    assert result["previous_version"] == "1.0"
    assert result["label"] is None
    assert not result["strict_training_eligible"]
    for row in result["citations"]:
        assert ANNOUNCEMENT[row["start_offset"] : row["end_offset"]] == row["quote"]


@pytest.mark.parametrize(
    ("description", "rule"),
    [
        (
            "Unmaintained (2022-01-01)\n-------------------------\n\nI stopped maintaining this package.",
            "dated_publisher_retirement",
        ),
        (
            "Authors of other and example decided to discontinue support of\nthese libraries. "
            "Do not expect any changes since today.",
            "immediate_publisher_support_end",
        ),
        (
            "> This package is deprecated and no longer maintained. "
            "No further updates will be provided for this package.",
            "explicit_terminal_release_notice",
        ),
    ],
)
def test_explicit_retirement_templates_match_package_scope(description, rule):
    result, citations = classify_notice(description, SUBJECT, "2.0", TERMINAL[:10], [INACTIVE])
    assert result == rule
    assert all(description[c["start_offset"] : c["end_offset"]] == c["quote"] for c in citations)


def test_earlier_notice_later_release_and_artifact_mismatch_are_detected(tmp_path):
    payload = terminal_payload()
    payload["releases"]["2.1"] = [distribution(AFTER, "c")]
    result = check_candidate(
        SUBJECT,
        payload,
        {"retrieved_at": RETRIEVED},
        [archive("1.0", FIRST, "a"), archive("2.0", TERMINAL, "d")],
        checked_predecessor(tmp_path, "This package is no longer maintained."),
        {},
    )
    assert result["status"] == "abstained"
    assert set(result["reasons"]) == {
        "possible_earlier_cessation_notice",
        "later_or_simultaneous_distinct_release",
        "terminal_first_artifact_not_corroborated",
    }


def test_final_version_statement_needs_independent_package_corroboration(tmp_path):
    payload = terminal_payload()
    payload["info"]["description"] = (
        "This project is archived on pypi.org too and will not receive any further update. "
        "The final version is `2.0`."
    )
    result = check_candidate(
        SUBJECT,
        payload,
        {"retrieved_at": RETRIEVED},
        [archive("1.0", FIRST, "a"), archive("2.0", TERMINAL, "b")],
        checked_predecessor(tmp_path, "Initial package release."),
        {},
    )
    assert result["rule"] == "registry_final_version"
    assert result["reasons"] == ["independent_package_cessation_corroboration_required"]


def test_dated_terminal_package_changelog_requires_matching_release_date():
    description = (
        "This package is no longer being maintained.\n\n"
        "## 2.0 (2022-01-01)\n\n- This package is no longer being maintained."
    )
    assert paired_notice(description, SUBJECT, "2.0", "2022-01-01", [INACTIVE])[0] == (
        "dated_terminal_package_changelog"
    )
    assert paired_notice(description, SUBJECT, "2.0", "2022-01-02", [INACTIVE])[0] == (
        "ambiguous_terminal_language"
    )


def test_package_retirement_rename_requires_a_distinct_successor():
    description = (
        "The `example` was renamed [`successor`](https://example.org).\n"
        "This package is no longer supported, please **migrate to `successor`**."
    )
    assert paired_notice(description, SUBJECT, "2.0", "2022-01-01", [INACTIVE])[0] == (
        "explicit_old_package_retirement"
    )
    assert (
        paired_notice(
            description.replace("successor", "example"), SUBJECT, "2.0", "2022-01-01", [INACTIVE]
        )[0]
        == "ambiguous_terminal_language"
    )
