import json

import pytest

from gametrace.parser import LogValidationError, parse_jsonl
from tests.conftest import jsonl, make_event


def test_parser_sorts_out_of_order_events():
    events = parse_jsonl(
        jsonl(make_event(2), make_event(1)), max_upload_bytes=100_000, max_events=10
    )
    assert [event.event_id for event in events] == ["evt-1", "evt-2"]


def test_parser_rejects_duplicate_event_id():
    event = make_event(1)
    with pytest.raises(LogValidationError) as error:
        parse_jsonl(jsonl(event, event), max_upload_bytes=100_000, max_events=10)
    assert error.value.issues[0].code == "duplicate_event_id"


@pytest.mark.parametrize(
    "payload,code",
    [
        (b"{bad json\n", "invalid_json"),
        (b"\n", "empty_file"),
        (json.dumps({"event_id": "only"}).encode(), "schema_error"),
    ],
)
def test_parser_reports_invalid_input(payload, code):
    with pytest.raises(LogValidationError) as error:
        parse_jsonl(payload, max_upload_bytes=100_000, max_events=10)
    assert error.value.issues[0].code == code
