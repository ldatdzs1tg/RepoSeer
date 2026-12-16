"""Check the MVP HTTP flow against live PyPI and GitHub without a model."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

import httpx

from reposeer.analysis.application import ApplicationOrchestrator
from reposeer.analysis.collection_backend import CollectionAnalysisBackend
from reposeer.analysis.official_status import ReviewedOutcomeStatusProvider
from reposeer.collection.persistence import write_json_atomic
from reposeer.contracts.identity import package_id
from reposeer.demo.api import AnalysisJobs, make_server
from reposeer.services.repository_service import parse_repository_target

ORIGIN = "http://localhost:5173"
RELEASE_FEATURES = {
    "package_age_days", "releases_total", "days_since_latest_release",
    "release_count_3m", "release_count_6m", "release_count_12m",
}


def probe_upstream(client, url):
    try:
        with client.stream("GET", url) as response:
            return {"http_status": response.status_code}
    except (httpx.RequestError, ImportError) as error:
        return {"error_type": type(error).__name__}


def poll_analysis(client, subject, timeout):
    response = client.post("/api/analyses", json={"source": "orchestrator", "request": {
        "identifier": subject, "purpose": "current_inference",
    }})
    response.raise_for_status()
    job_id = response.json()["id"]
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        response = client.get(f"/api/analyses/{job_id}")
        response.raise_for_status()
        job = response.json()
        if job["status"] in {"complete", "failed"}:
            return job
        sleep(0.25)
    return {"status": "timeout"}


def check_analysis(job, subject, scenario):
    report = job.get("report", {})
    overview = job.get("package") or {}
    releases = sorted(RELEASE_FEATURES.intersection(job.get("features") or {}))
    result = {
        "package_id": subject,
        "job_status": job["status"],
        "result_status": report.get("result_status"),
        "reason_code": report.get("reason_code"),
        "has_mapping": report.get("mapping") is not None,
        "has_package_overview": overview.get("package_id") == subject,
        "release_features": releases,
        "has_official_evidence": any(item.get("use") == "official_status" and item.get("citations")
                                     for item in report.get("evidence", ())),
    }
    if scenario == "mapped":
        expected = (result["result_status"] == "insufficient_evidence"
                    and result["reason_code"] == "model_not_configured" and result["has_mapping"]
                    and result["has_package_overview"] and len(releases) == len(RELEASE_FEATURES))
    elif scenario == "unmapped":
        expected = (result["result_status"] == "mapping_unresolved"
                    and result["reason_code"] == "package_repository_mapping_unresolved"
                    and not result["has_mapping"] and result["has_package_overview"])
    else:
        expected = result["result_status"] == "already_abandoned" and result["has_official_evidence"]
    result["pass"] = bool(expected and job["status"] == "complete" and report.get("package_id") == subject
                          and report.get("prediction") is None)
    return result


def check_api(orchestrator, scenarios, timeout):
    jobs = AnalysisJobs(orchestrator)
    try:
        with make_server(jobs, 0, ORIGIN) as server:
            server_thread = Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            try:
                base_url = f"http://127.0.0.1:{server.server_port}"
                with httpx.Client(base_url=base_url, headers={"Origin": ORIGIN}, timeout=10,
                                  trust_env=False) as client:
                    health = client.get("/api/health")
                    health.raise_for_status()
                    preflight = client.options("/api/analyses", headers={
                        "Access-Control-Request-Method": "POST",
                        "Access-Control-Request-Headers": "content-type",
                    })
                    cors = preflight.status_code == 204 and preflight.headers.get("access-control-allow-origin") == ORIGIN
                    results = {name: check_analysis(poll_analysis(client, subject, timeout), subject, name)
                               for name, subject in scenarios.items()}
                    return {"api_version": health.json()["api_version"], "browser_preflight": cors,
                            "scenarios": results, "pass": cors and all(r["pass"] for r in results.values())}
            finally:
                server.shutdown()
                server_thread.join()
    finally:
        jobs.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mapped-package", default="requests")
    parser.add_argument("--github-repo", default="psf/requests", help="Repository for the mapped-package reachability probe.")
    parser.add_argument("--unmapped-package", required=True)
    parser.add_argument("--known-package", default="rocketchat-async")
    parser.add_argument("--official-outcomes", type=Path, action="append", required=True)
    parser.add_argument("--data-dir", type=Path, help="Fresh directory for retained analysis artifacts.")
    parser.add_argument("--job-timeout", type=float, default=120)
    args = parser.parse_args()
    scenarios = {"known": package_id(args.known_package), "mapped": package_id(args.mapped_package),
                 "unmapped": package_id(args.unmapped_package)}
    if len(set(scenarios.values())) != len(scenarios) or args.job_timeout <= 0:
        parser.error("provide three distinct packages and a positive job timeout")
    mapped_name = scenarios["mapped"].removeprefix("pypi:")
    github_repo = parse_repository_target(args.github_repo)
    official = ReviewedOutcomeStatusProvider(args.official_outcomes)

    def run(data_dir):
        orchestrator = ApplicationOrchestrator(CollectionAnalysisBackend(data_dir), official_status_provider=official,
                                               reports_dir=data_dir / "reports" / "analysis", data_dir=data_dir)
        with httpx.Client(timeout=8) as client:
            upstream = {
                "pypi": probe_upstream(client, f"https://pypi.org/pypi/{mapped_name}/json"),
                "github": probe_upstream(client, f"https://api.github.com/repos/{github_repo}"),
            }
        return {"mode": "live", "upstream": upstream, **check_api(orchestrator, scenarios, args.job_timeout)}

    if args.data_dir is None:
        with TemporaryDirectory(prefix="rs-") as directory:
            result = run(Path(directory))
    else:
        args.data_dir.mkdir(parents=True, exist_ok=False)
        result = run(args.data_dir)
        write_json_atomic(args.data_dir / "summary.json", result)
    print(json.dumps(result, indent=2))
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
