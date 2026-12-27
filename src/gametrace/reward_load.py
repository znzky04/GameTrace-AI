"""Bounded Locust bursts, invoked only in an isolated Python subprocess.

Read one JSON object from stdin, with the fixture URL and a list of jobs.
The coordinator provisions fresh players and checks committed SQL state.
"""

import json
import math
import re
import sys
from time import perf_counter
from uuid import uuid4


def _validate(spec: dict) -> tuple[str, list[dict]]:
    url, jobs = spec["url"], spec["jobs"]
    address = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/?", url)
    if not address or not 1 <= int(address[1]) <= 65535:
        raise ValueError("Expected a loopback HTTP reward service with an explicit port")
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 16:
        raise ValueError("Expected 1–16 jobs")
    for job in jobs:
        count, mode, players = job["users"], job["mode"], job["players"]
        if (
            type(count) is not int
            or not 1 <= count <= 100
            or mode not in ("individual", "hot")
            or job["build"] not in ("bad", "fixed")
            or not isinstance(players, list)
            or len(players) != (count if mode == "individual" else 1)
            or any(not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", p) for p in players)
            or len(set(players)) != len(players)
        ):
            raise ValueError("Invalid burst size, build, mode or player list")
    return url.rstrip("/"), jobs


def _run(url: str, job: dict) -> dict:
    # The SDK applies gevent patching at import. Keep it out of the API process.
    import gevent
    from locust import HttpUser
    from locust.env import Environment

    class RewardUser(HttpUser):
        host = url

        def exercise(self, player):
            self.client.trust_env = False
            try:
                for _ in range(2):
                    self.client.post(
                        "/rewards/claim",
                        json={
                            "player_id": player,
                            "request_id": uuid4().hex,
                            "at": "2026-12-22T09:00:00+08:00",
                            "build": job["build"],
                        },
                        timeout=(5, 10),
                        allow_redirects=False,
                    )
            finally:
                self.client.close()

    env = Environment(user_classes=[RewardUser])
    latencies = []
    http_failures = response_failures = 0

    @env.events.request.add_listener
    def record(response_time, response, exception, **kwargs):
        nonlocal http_failures, response_failures
        latencies.append(response_time)
        if exception or response is None or not 200 <= response.status_code < 300:
            http_failures += 1
            return
        try:
            body = response.json()
            if (
                not body["entry_id"]
                or (body["status"], body["amount"])
                not in (("granted", 100), ("already_granted", 0))
                or not isinstance(body["balance"], int)
            ):
                response_failures += 1
        except (KeyError, TypeError, ValueError):
            response_failures += 1

    players = job["players"] if job["mode"] == "individual" else job["players"] * job["users"]
    users = [RewardUser(env) for _ in players]
    start = perf_counter()
    processes = [
        gevent.spawn(user.exercise, player) for user, player in zip(users, players, strict=True)
    ]
    gevent.joinall(processes, timeout=30, raise_error=True)
    elapsed = perf_counter() - start
    if not all(task.ready() for task in processes) or len(latencies) != len(users) * 2:
        raise RuntimeError("Incomplete Locust burst")
    latencies.sort()

    def percentile(q: float):
        return round(latencies[math.ceil(q * len(latencies)) - 1], 3)

    return {
        "build": job["build"],
        "users": len(users),
        "mode": job["mode"],
        "requests": len(latencies),
        "rps": round(len(latencies) / elapsed, 2),
        "duration_s": round(elapsed, 6),
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "mean_ms": round(sum(latencies) / len(latencies), 3),
        "http_failures": http_failures,
        "response_failures": response_failures,
    }


def main():
    url, jobs = _validate(json.loads(sys.stdin.buffer.read(256 * 1024)))
    print(json.dumps([_run(url, job) for job in jobs], allow_nan=False))


if __name__ == "__main__":
    main()
