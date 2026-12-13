"""Current mapping must be supported by both provider identities, never just a URL."""

import pytest

from reposeer.collectors.package.repository_mapping import PackageRepositoryResolver
from reposeer.schemas.package.package_repository import PackageRepositoryMapping


def resolve(urls, **repository):
    return PackageRepositoryResolver().resolve_current(
        "Demo_Package", {"info": {"name": "demo.package", "project_urls": urls}},
        {"id": 900000001, "full_name": "Owner/MonoRepo", **repository},
    )


def test_exact_mapping_normalizes_identity_without_inventing_scope_or_history():
    result = resolve({"Source": "https://github.com/OWNER/monorepo/"})
    assert result.status == "verified_current"
    assert result.package_id == "pypi:demo-package"
    assert result.repo_id == "github:repository:900000001"
    assert result.repository_url == "https://github.com/owner/monorepo"
    assert result.scope_quality == "repo_only"
    assert result.historical_validity == "unverified"


@pytest.mark.parametrize("urls,status", [
    ({"Source": "https://github.com/owner/monorepo", "Code": "https://github.com/other/repo"}, "ambiguous"),
    ({"Repository": "https://github.com/other/repo"}, "unresolved"),
    ({"Home": "https://github.com/owner/monorepo"}, "unresolved"),
    ({"Source": "owner/monorepo"}, "unresolved"),
    ({"Source": "https://user:password@github.com/owner/monorepo"}, "unresolved"),
    ({"Source": "https://github.com/owner/monorepo/tree/main"}, "unresolved"),
    ({"Source": "https://github.com/owner/monorepo/issues"}, "unresolved"),
])
def test_unproven_mapping_is_not_verified(urls, status):
    result = resolve(urls)
    assert result.status == status and result.repo_id is None
    assert result.historical_validity == "unverified"


@pytest.mark.parametrize("identifier", [None, "900000001", True, 0])
def test_native_repository_requires_numeric_provider_id(identifier):
    assert resolve({"Source": "https://github.com/owner/monorepo"}, id=identifier).status == "unresolved"


def test_package_identity_and_legacy_url_only_calls_fail_closed():
    resolver = PackageRepositoryResolver()
    result = resolver.resolve_current("other", {"info": {"name": "demo", "project_urls": {}}},
                                      {"id": 1, "full_name": "owner/repo"})
    assert result.status == "unresolved"
    with pytest.raises(ValueError, match="unverified_mapping_requires_source_evidence"):
        resolver.map_package("pypi", "demo", "https://github.com/owner/repo")
    legacy = PackageRepositoryMapping(ecosystem="pypi", package_name="demo",
                                     repo_full_name="owner/repo", repository_url="https://github.com/owner/repo")
    assert legacy.confidence is None and legacy.matched_by == "unverified"


@pytest.mark.parametrize("label", ["Homepage", " homePAGE ", "Home Page", "Home-page"])
def test_root_github_homepage_still_requires_a_matching_native_identity(label):
    urls = {label: "https://github.com/OWNER/monorepo/",
            "Changelog": "https://github.com/owner/monorepo/blob/main/CHANGELOG.md"}
    candidate = PackageRepositoryResolver().candidate(
        "demo-package", {"info": {"name": "demo_package", "project_urls": urls}})
    assert candidate.status == "candidate"
    assert candidate.repository_url == "https://github.com/owner/monorepo"
    matched = resolve(urls)
    assert matched.status == "verified_current"
    assert matched.scope_quality == "repo_only" and matched.historical_validity == "unverified"
    assert matched.source_evidence_url == "https://pypi.org/pypi/demo-package/json"
    assert resolve(urls, id=None).reason == "unverified_identity"
    assert resolve(urls, full_name="other/repo").reason == "repository_mismatch"


def test_legacy_home_page_is_a_fallback_when_project_urls_are_unavailable():
    resolver = PackageRepositoryResolver()
    result = resolver.resolve_current(
        "demo-package", {"info": {"name": "demo-package", "project_urls": None,
                                   "home_page": "https://github.com/owner/monorepo"}},
        {"id": 900000001, "full_name": "owner/monorepo"},
    )
    assert result.status == "verified_current"
    conflict = resolver.candidate(
        "demo-package", {"info": {"name": "demo-package",
            "project_urls": {"Homepage": "https://github.com/owner/monorepo"},
            "home_page": "https://github.com/other/repo"}})
    assert conflict.status == "ambiguous" and conflict.reason == "conflicting_source_urls"


@pytest.mark.parametrize("source", [None, "https://gitlab.com/owner/repo", "not a URL"])
def test_invalid_explicit_source_never_uses_homepage_as_a_replacement(source):
    result = resolve({"Source": source, "Homepage": "https://github.com/owner/monorepo"})
    assert result.status == "unresolved" and result.reason == "invalid_source_url"


def test_explicit_source_precedence_and_conflicts_are_preserved():
    assert resolve({"Source": "https://github.com/owner/monorepo",
                    "Homepage": "https://github.com/other/repo"}).status == "verified_current"
    conflict = resolve({"Source": "https://github.com/owner/monorepo",
                        "Code": "https://github.com/other/repo",
                        "Homepage": "https://github.com/owner/monorepo"})
    assert conflict.status == "ambiguous" and conflict.repo_id is None


@pytest.mark.parametrize("homepage", [
    "https://example.com/owner/monorepo", "https://github.com.evil.example/owner/monorepo",
    "https://github.com/owner/monorepo/tree/main", "https://github.com/owner/monorepo.git",
    "https://github.com/owner/monorepo/issues", "http://github.com/owner/monorepo",
    "https://user:password@github.com/owner/monorepo", "https://github.com/owner/monorepo?x=1",
    "https://github.com/owner/monorepo#readme", "https://github.com:443/owner/monorepo",
    None,
])
def test_homepage_does_not_relax_repository_url_validation(homepage):
    result = resolve({"Homepage": homepage})
    assert result.status == "unresolved" and result.repo_id is None
