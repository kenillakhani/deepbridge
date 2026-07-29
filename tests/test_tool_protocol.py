"""Unit tests for the prompt-based tool-calling protocol — pure logic, no network."""
import sys
import os
import json

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.proxy.tool_protocol import (
    build_tool_system_prompt,
    parse_tool_calls,
    to_openai_tool_call,
    format_tool_result,
    strip_thinking,
)

TOOLS = [
    {"type": "function", "function": {
        "name": "Read",
        "description": "Read a file.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Path to read"},
                "offset": {"type": "integer", "description": "Start line"},
            },
            "required": ["file_path"],
        },
    }},
    {"type": "function", "function": {
        "name": "Write",
        "description": "Write a file.",
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["file_path", "content"],
        },
    }},
    {"type": "function", "function": {
        "name": "Bash",
        "description": "Run a command.",
        "parameters": {
            "type": "object",
            "properties": {"command": {"type": "string"}},
            "required": ["command"],
        },
    }},
]


def test_system_prompt_contains_tools_and_rules():
    p = build_tool_system_prompt(TOOLS)
    assert "## Read" in p and "## Write" in p and "## Bash" in p
    assert "file_path" in p and "content" in p
    assert "one tool per message" in p.lower()
    assert "<thinking>" in p
    assert "Usage: <Read>" in p


def test_empty_tools_yields_empty_prompt():
    assert build_tool_system_prompt([]) == ""


def test_parse_simple_call():
    text = "<Read><file_path>src/app.py</file_path></Read>"
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "Read"
    assert calls[0].arguments == {"file_path": "src/app.py"}


def test_parse_through_prose_and_fences():
    text = (
        "Sure, I'll read that file now.\n"
        "```xml\n"
        "<Read><file_path>a/b.txt</file_path></Read>\n"
        "```\n"
        "That should do it."
    )
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].arguments["file_path"] == "a/b.txt"


def test_thinking_block_stripped_and_ignored():
    text = (
        "<thinking>I should read then write. I'll start with read.</thinking>\n"
        "<Read><file_path>x.py</file_path></Read>"
    )
    assert "<Read>" in strip_thinking(text)
    assert "thinking" not in strip_thinking(text).lower()
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1 and calls[0].name == "Read"


def test_content_with_embedded_xml_survives():
    """A write whose content itself contains tags must not truncate at the inner tag."""
    content = "<html>\n<body>hi</body>\n</html>"
    text = f"<Write><file_path>index.html</file_path><content>{content}</content></Write>"
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].arguments["file_path"] == "index.html"
    assert calls[0].arguments["content"] == content, repr(calls[0].arguments["content"])


def test_integer_param_coerced():
    text = "<Read><file_path>f</file_path><offset>10</offset></Read>"
    calls = parse_tool_calls(text, TOOLS)
    assert calls[0].arguments["offset"] == 10
    assert isinstance(calls[0].arguments["offset"], int)


def test_json_object_param_coerced():
    tools = [{"type": "function", "function": {
        "name": "cfg", "parameters": {"type": "object",
        "properties": {"opts": {"type": "object"}}}}}]
    text = '<cfg><opts>{"recursive": true, "n": 3}</opts></cfg>'
    calls = parse_tool_calls(text, tools)
    assert calls[0].arguments["opts"] == {"recursive": True, "n": 3}


def test_case_and_whitespace_tolerant():
    text = "<  read >< file_path >y.py</ file_path ></ read >"
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].arguments["file_path"] == "y.py"


def test_unknown_tag_not_parsed_as_call():
    text = "I love the <blink> tag and <notatool>stuff</notatool>."
    calls = parse_tool_calls(text, TOOLS)
    assert calls == []


def test_two_calls_in_order():
    text = "<Read><file_path>a</file_path></Read> then <Bash><command>ls</command></Bash>"
    calls = parse_tool_calls(text, TOOLS)
    assert [c.name for c in calls] == ["Read", "Bash"]


def test_json_call_fallback_read():
    """DeepSeek sometimes emits native `Read({...})` instead of XML — parse it anyway."""
    text = 'Read({"file_path": "/etc/hostname"})'
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1
    assert calls[0].name == "Read"  # canonicalized to the declared name
    assert calls[0].arguments == {"file_path": "/etc/hostname"}


def test_json_call_fallback_bash_with_prose():
    text = 'I will list files. bash({"command": "ls -la"})'
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1 and calls[0].name == "Bash"
    assert calls[0].arguments == {"command": "ls -la"}


def test_xml_preferred_over_json_when_both_present():
    text = '<Read><file_path>a.py</file_path></Read>'
    calls = parse_tool_calls(text, TOOLS)
    assert len(calls) == 1 and calls[0].arguments == {"file_path": "a.py"}


def test_json_call_unknown_name_ignored():
    text = 'someRandomFunc({"x": 1})'
    assert parse_tool_calls(text, TOOLS) == []


def test_to_openai_shape():
    from src.proxy.tool_protocol import ToolCall
    tc = ToolCall(name="Bash", arguments={"command": "ls -la"})
    oai = to_openai_tool_call(tc, "call_123")
    assert oai["id"] == "call_123"
    assert oai["type"] == "function"
    assert oai["function"]["name"] == "Bash"
    assert json.loads(oai["function"]["arguments"]) == {"command": "ls -la"}


def test_format_tool_result():
    out = format_tool_result("Read", "src/app.py", "1 | print('hi')")
    assert out.startswith("[Read for 'src/app.py'] Result:")
    assert "print('hi')" in out


if __name__ == "__main__":
    import traceback
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    passed = 0
    for t in tests:
        try:
            t(); print(f"  PASS  {t.__name__}"); passed += 1
        except Exception:
            print(f"  FAIL  {t.__name__}"); traceback.print_exc()
    print(f"\n{passed}/{len(tests)} passed")
    sys.exit(0 if passed == len(tests) else 1)


# ---------------------------------------------------------------------------
# Regressions: block scanning, schema-aware coercion, streaming helpers
# ---------------------------------------------------------------------------

SCHEMA_TOOLS = [
    {"type": "function", "function": {
        "name": "Read", "description": "Read a file.",
        "parameters": {"type": "object",
                       "properties": {"file_path": {"type": "string"}},
                       "required": ["file_path"]}}},
    {"type": "function", "function": {
        "name": "Edit", "description": "Edit a file.",
        "parameters": {"type": "object", "properties": {
            "file_path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"}},
            "required": ["file_path", "old_string", "new_string"]}}},
    {"type": "function", "function": {
        "name": "TodoWrite", "description": "Update the todo list.",
        "parameters": {"type": "object",
                       "properties": {"todos": {"type": "array"}},
                       "required": ["todos"]}}},
    {"type": "function", "function": {
        "name": "Bash", "description": "Run a command.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string"}, "timeout": {"type": "number"}},
            "required": ["command"]}}},
]


def test_two_calls_same_tool_not_merged():
    """Regression: the old 'last close tag' scan merged two same-tool calls into garbage."""
    text = ("<Read><file_path>a.py</file_path></Read>\n"
            "and then\n"
            "<Read><file_path>b.py</file_path></Read>")
    calls = parse_tool_calls(text, SCHEMA_TOOLS)
    assert len(calls) == 2
    assert calls[0].arguments == {"file_path": "a.py"}
    assert calls[1].arguments == {"file_path": "b.py"}


def test_value_containing_own_close_tag_survives():
    """A param value may legitimately contain the tool's own close tag."""
    text = ("<Edit><file_path>p.py</file_path>"
            "<old_string>s = '</Edit>'</old_string>"
            "<new_string>s = 'x'</new_string></Edit>")
    calls = parse_tool_calls(text, SCHEMA_TOOLS)
    assert len(calls) == 1
    assert "</Edit>" in calls[0].arguments["old_string"]
    assert calls[0].arguments["new_string"] == "s = 'x'"


def test_string_param_never_coerced():
    """Schema says string -> digits/bools/brackets stay verbatim text (exact-match Edit)."""
    text = ("<Edit><file_path>x.py</file_path><old_string>123</old_string>"
            "<new_string>true</new_string></Edit>")
    calls = parse_tool_calls(text, SCHEMA_TOOLS)
    args = calls[0].arguments
    assert args["old_string"] == "123" and isinstance(args["old_string"], str)
    assert args["new_string"] == "true" and isinstance(args["new_string"], str)


def test_string_param_preserves_exact_whitespace():
    text = ("<Edit><file_path>x.py</file_path>"
            "<old_string>    if a:\n        pass\n</old_string>"
            "<new_string>\tdone</new_string></Edit>")
    args = parse_tool_calls(text, SCHEMA_TOOLS)[0].arguments
    assert args["old_string"] == "    if a:\n        pass\n"
    assert args["new_string"] == "\tdone"


def test_array_param_coerced_to_list():
    text = '<TodoWrite><todos>[{"content":"a","status":"pending"}]</todos></TodoWrite>'
    todos = parse_tool_calls(text, SCHEMA_TOOLS)[0].arguments["todos"]
    assert isinstance(todos, list) and todos[0]["content"] == "a"


def test_array_param_tolerates_fence_and_python_literal():
    text = ("<TodoWrite><todos>```json\n[{'content': 'b', 'status': 'pending'}]\n```"
            "</todos></TodoWrite>")
    todos = parse_tool_calls(text, SCHEMA_TOOLS)[0].arguments["todos"]
    assert isinstance(todos, list) and todos[0]["content"] == "b"


def test_number_and_boolean_coerced_by_schema():
    args = parse_tool_calls("<Bash><command>ls</command><timeout>5000</timeout></Bash>",
                            SCHEMA_TOOLS)[0].arguments
    assert args["timeout"] == 5000.0
    args2 = parse_tool_calls("<Edit><file_path>a</file_path><old_string>x</old_string>"
                             "<new_string>y</new_string><replace_all>true</replace_all></Edit>",
                             SCHEMA_TOOLS)[0].arguments
    assert args2["replace_all"] is True


def test_unterminated_call_is_not_parsed():
    """Mid-stream partial output must not yield a call."""
    assert parse_tool_calls("<Read><file_path>partial", SCHEMA_TOOLS) == []


def test_safe_emit_len_holds_back_tool_calls_and_partials():
    from src.proxy.tool_protocol import safe_emit_len
    # Everything before the call is safe; the call itself is not.
    assert safe_emit_len("Let me look. <Read><file_path>a", SCHEMA_TOOLS) == 13
    # A trailing partial tag is held until it resolves.
    assert safe_emit_len("Checking <Re", SCHEMA_TOOLS) == 9
    # Plain prose is fully emittable.
    assert safe_emit_len("The answer is 42.", SCHEMA_TOOLS) == 17
    # An unclosed <thinking> block is internal.
    assert safe_emit_len("visible <thinking>hidden", SCHEMA_TOOLS) == 8
    # No tools declared -> nothing to hold back.
    assert safe_emit_len("anything <Read>", []) == 15


def test_tiered_prompt_keeps_every_tool_callable():
    """Core tools get full entries; peripheral ones stay listed and callable."""
    peripheral = {"type": "function", "function": {
        "name": "CronCreate", "description": "Create a scheduled job. " + "x" * 400,
        "parameters": {"type": "object", "properties": {"schedule": {"type": "string"}},
                       "required": ["schedule"]}}}
    p = build_tool_system_prompt(SCHEMA_TOOLS + [peripheral])
    # Primary tools get a full section with a usage skeleton.
    assert "## Read" in p and "Usage: <Read>" in p
    assert "## Edit" in p and "## TodoWrite" in p and "## Bash" in p
    # Peripheral tool is present as a one-liner, not a full section.
    assert "## CronCreate" not in p
    assert "<CronCreate>" in p
    # And it is still parseable when called.
    calls = parse_tool_calls("<CronCreate><schedule>0 9 * * *</schedule></CronCreate>",
                             SCHEMA_TOOLS + [peripheral])
    assert len(calls) == 1 and calls[0].arguments == {"schedule": "0 9 * * *"}


def test_prompt_examples_round_trip_through_parser():
    """The examples we teach must be exactly what the parser accepts."""
    p = build_tool_system_prompt(SCHEMA_TOOLS)
    import re as _re
    for m in _re.finditer(r"<(Edit|TodoWrite|Bash)>.*?</\1>", p, _re.DOTALL):
        calls = parse_tool_calls(m.group(0), SCHEMA_TOOLS)
        assert len(calls) == 1, f"example did not parse: {m.group(0)[:80]}"


def test_mcp_tools_listed_separately():
    mcp = {"type": "function", "function": {
        "name": "mcp__claude_ai_Gmail__authenticate", "description": "Auth Gmail.",
        "parameters": {"type": "object", "properties": {}}}}
    p = build_tool_system_prompt(SCHEMA_TOOLS + [mcp])
    assert "Connected integration tools (MCP)" in p
    assert "mcp__claude_ai_Gmail__authenticate" in p
