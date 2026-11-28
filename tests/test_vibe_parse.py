"""Formats captured from vibe 3.1.5: `--output streaming` entries and `--output-dir` export.json."""

import json

from orchestra.commandcode import parse_headless_output, parse_vibe_export, summarize_frame


def entry(**kw):
    return json.dumps({"id": "x", "sessionId": "s1", "generationStatus": "completed", **kw})


def message(role, text, **kw):
    return entry(type="message", role=role, content=[{"type": "text", "text": text}], **kw)


def effect(kind, shown, **kw):
    return entry(type="effect", title="file_system." + kind,
                 detail={"toolName": "file_system." + kind, "kind": kind, "display": {"message": shown}}, **kw)


STREAM = "\n".join([
    message("user", "do it"),
    entry(type="reasoning", text="The user wants a file."),
    effect("shell", "pwd && ls -la"),
    effect("file_write", "b.txt"),
    message("assistant", "Done, b.txt is written."),
])


def test_final_text_is_the_last_assistant_message():
    res = parse_headless_output(STREAM + "\n" + message("assistant", "Final answer."))
    assert res.found_result and res.final_text == "Final answer." and res.session_id == "s1"
    assert not res.is_error and res.subtype in ("", "success")


def test_user_message_alone_is_not_a_result():
    assert not parse_headless_output(message("user", "do it")).found_result


def test_cmd_result_line_still_wins():
    res = parse_headless_output(json.dumps({"type": "result", "subtype": "success", "finalText": "ok", "usage": {}}))
    assert res.final_text == "ok" and res.subtype == "success"


def test_live_steps():
    steps = [summarize_frame(line) for line in STREAM.splitlines()]
    assert steps[0] is None  # the prompt itself is noise
    assert steps[1][0] == "think" and "wants a file" in steps[1][1]
    assert steps[2] == ("tool", "shell: pwd && ls -la")
    assert steps[3] == ("tool", "file_write: b.txt")
    assert steps[4] == ("text", "Done, b.txt is written.")


def test_unfinished_entries_are_skipped():
    line = effect("shell", "ls").replace('"completed"', '"streaming"')
    assert summarize_frame(line) is None


def test_export_usage_and_cost():
    export = json.dumps({"outcome": "finished", "cost_usd": 0.25, "usage": {
        "input_tokens": 46433, "output_tokens": 206, "cached_input_tokens": 36864, "total_tokens": 46639}})
    usage, cost = parse_vibe_export(export)
    assert usage == {"tokens_in": 46433, "tokens_out": 206, "cache_read": 36864, "cache_write": 0}
    assert cost == 0.25


def test_broken_export_is_empty():
    for text in ("", "not json", "[]", '{"usage": null}'):
        assert parse_vibe_export(text) == ({}, 0.0)
