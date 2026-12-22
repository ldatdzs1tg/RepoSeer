"""Bounded, credential-free demo diagnostics kept off the API health path."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Lock
from time import monotonic, sleep, time

import httpx

from reposeer.contracts.identity import format_utc_timestamp
from reposeer.exceptions import RateLimitExceededError

PUBLIC_ENDPOINTS = {
    "pypi": "https://pypi.org/pypi/pip/json",
    "github": "https://api.github.com/",
}
PROBE_TTL_SECONDS = 30


def demo_network_wait(seconds: float) -> None:
    """Keep an interactive request from waiting through a long API cooldown."""
    if seconds > 15:
        raise RateLimitExceededError('Interactive collection cooldown exceeds 15 seconds', time() + seconds)
    sleep(seconds)


def check_public_endpoint(url: str) -> str:
    try:
        with httpx.stream("GET", url, timeout=2.0, follow_redirects=False) as response:
            if response.status_code == 200:
                return "reachable"
            if response.status_code == 429 or response.headers.get("x-ratelimit-remaining") == "0":
                return "rate_limited"
            return "unavailable"
    except httpx.HTTPError:
        return "unreachable"


class DependencyStatus:
    def __init__(self, *, live_collection: bool, specialist_status: str):
        self.live_collection = live_collection
        self.specialist = {"status": specialist_status}
        self.public = {name: {"status": "not_enabled"} for name in PUBLIC_ENDPOINTS}
        self.expires_at = 0.0
        self.lock = Lock()
        self.probe_lock = Lock()

    def observe_specialists(self, result: dict) -> None:
        """Only actual live research can update the paid provider's status."""
        calls = result.get("provider_diagnostics", [])
        if calls:
            successes = sum(call["success"] for call in calls)
            status = (
                "available"
                if successes == len(calls)
                else "partial"
                if successes
                else "unavailable"
            )
        elif result.get("reason") == "agent_provider_unavailable":
            status = "unavailable"
        else:
            return
        with self.lock:
            self.specialist = {
                "status": status,
                "checked_at": format_utc_timestamp(datetime.now(UTC)),
            }

    def report(self) -> dict:
        if self.live_collection:
            with self.probe_lock:
                if monotonic() >= self.expires_at:
                    with ThreadPoolExecutor(max_workers=len(PUBLIC_ENDPOINTS)) as pool:
                        statuses = list(pool.map(check_public_endpoint, PUBLIC_ENDPOINTS.values()))
                    checked = format_utc_timestamp(datetime.now(UTC))
                    self.public = {
                        name: {"status": status, "checked_at": checked}
                        for name, status in zip(PUBLIC_ENDPOINTS, statuses, strict=True)
                    }
                    self.expires_at = monotonic() + PROBE_TTL_SECONDS
        with self.lock:
            return {
                "collection_mode": "live" if self.live_collection else "stored",
                **self.public,
                "specialist_provider": self.specialist,
            }
