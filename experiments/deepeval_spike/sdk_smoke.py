"""Exercise the actual pinned SDK with a local substitute and networking disabled."""

import json
import socket

from experiments.deepeval_spike.offline import build_packet
from experiments.deepeval_spike.sdk import make_metrics, measure_record
from experiments.deepeval_spike.workflow import score_records


def main():
    def forbidden(*args, **kwargs):
        raise AssertionError("SDK smoke attempted network access")

    original = socket.socket.connect
    socket.socket.connect = forbidden
    calls = []
    try:

        def generate(prompt, schema):
            calls.append(len(prompt.encode()))
            return {"score": 2, "reason": "MOCK SDK pipeline check; no model quality claim"}

        metrics = make_metrics(generate)
        records, _ = build_packet()
        results = score_records(
            records,
            lambda row: measure_record(row, metrics),
            [row["answer_id"] for row in records[:5]],
            "mock",
        )
        assert all(row["status"] == "succeeded" for row in results), results
        assert len(calls) == 40
        print(
            json.dumps(
                {
                    "sdk_version": "4.3.1",
                    "run_mode": "mock",
                    "answer_evaluations": len(results),
                    "local_generate_callbacks": len(calls),
                    "network_requests": 0,
                    "judge_prompt_utf8_bytes_total": sum(calls),
                    "judge_prompt_utf8_bytes_max": max(calls),
                    "incurred_cost_cny": 0,
                    "is_publishable": False,
                },
                indent=2,
            )
        )
    finally:
        socket.socket.connect = original


if __name__ == "__main__":
    main()
