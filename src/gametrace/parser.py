import json

from pydantic import ValidationError

from gametrace.schemas import GameEvent, ValidationIssue


class LogValidationError(ValueError):
    def __init__(self, issues: list[ValidationIssue]):
        super().__init__("log validation failed")
        self.issues = issues


def parse_jsonl(content: bytes, *, max_upload_bytes: int, max_events: int) -> list[GameEvent]:
    if len(content) > max_upload_bytes:
        raise LogValidationError(
            [
                ValidationIssue(
                    line=0,
                    code="file_too_large",
                    message=f"upload exceeds {max_upload_bytes} bytes",
                )
            ]
        )

    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LogValidationError(
            [ValidationIssue(line=0, code="invalid_encoding", message="file must be UTF-8")]
        ) from exc

    events: list[GameEvent] = []
    issues: list[ValidationIssue] = []
    seen_ids: dict[str, int] = {}

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        if len(events) >= max_events:
            issues.append(
                ValidationIssue(
                    line=line_number,
                    code="too_many_events",
                    message=f"run exceeds {max_events} events",
                )
            )
            break
        try:
            value = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            issues.append(
                ValidationIssue(
                    line=line_number,
                    code="invalid_json",
                    message=f"invalid JSON: {exc.msg}",
                )
            )
            continue
        if not isinstance(value, dict):
            issues.append(
                ValidationIssue(
                    line=line_number,
                    code="invalid_event",
                    message="each JSONL line must be an object",
                )
            )
            continue
        try:
            event = GameEvent.model_validate(value)
        except ValidationError as exc:
            message = "; ".join(
                f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
                for error in exc.errors()
            )
            issues.append(ValidationIssue(line=line_number, code="schema_error", message=message))
            continue
        if event.event_id in seen_ids:
            issues.append(
                ValidationIssue(
                    line=line_number,
                    code="duplicate_event_id",
                    message=(
                        f"event_id {event.event_id!r} duplicates line {seen_ids[event.event_id]}"
                    ),
                )
            )
            continue
        seen_ids[event.event_id] = line_number
        events.append(event)

    if not events and not issues:
        issues.append(ValidationIssue(line=0, code="empty_file", message="no events found"))
    if issues:
        raise LogValidationError(issues)
    return sorted(events, key=lambda event: (event.timestamp, event.event_id))
