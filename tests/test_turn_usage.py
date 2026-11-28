import json

from orchestra.commandcode import fresh_tokens, turn_usage


def frame(kind, usage):
    return json.dumps({"type": "event", "event": {"type": kind, "usage": usage}})


def test_turn_end_usage_is_normalized():
    line = frame("turn_end", {"inputTokens": 14050, "outputTokens": 119, "cacheReadTokens": 13824, "cacheWriteTokens": 0})
    assert turn_usage(line) == {"tokens_in": 14050, "tokens_out": 119, "cache_read": 13824, "cache_write": 0}


def test_other_lines_give_none():
    assert turn_usage(frame("model_request_end", {"inputTokens": 1})) is None  # would count every turn twice
    assert turn_usage('{"type":"result","usage":{"inputTokens":1}}') is None
    assert turn_usage('the text "turn_end" in prose') is None
    assert turn_usage('{"type":"event","event":"turn_end"}') is None


def test_fresh_tokens_exclude_cache_reads():
    # tokens_in already includes cache_read
    assert fresh_tokens({"tokens_in": 1000, "cache_read": 900, "tokens_out": 50}) == 150
    assert fresh_tokens({"tokens_in": 10, "cache_read": 90}) == 0
    assert fresh_tokens({}) == 0
