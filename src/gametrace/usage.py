"""Validate the token counts used to price a chat completion."""


def billable_tokens(response: dict) -> tuple[int, int]:
    usage = response["usage"]
    sent, received = usage["prompt_tokens"], usage["completion_tokens"]
    if type(sent) is not int or type(received) is not int or min(sent, received) < 0:
        raise ValueError("invalid input or output token count")
    if "total_tokens" in usage:
        total = usage["total_tokens"]
        if type(total) is not int or total != sent + received:
            raise ValueError("total tokens disagree with input and output counts")
    if sent == received == 0:
        for choice in response.get("choices", []):
            if not isinstance(choice, dict) or not isinstance(choice.get("message", {}), dict):
                raise ValueError("cannot verify an empty completion")
            message = choice.get("message", {})
            generated_fields = (
                "content",
                "reasoning_content",
                "tool_calls",
                "function_call",
                "refusal",
            )
            if choice.get("text") or any(message.get(field) for field in generated_fields):
                raise ValueError("generated output contradicts zero token usage")
    return sent, received
