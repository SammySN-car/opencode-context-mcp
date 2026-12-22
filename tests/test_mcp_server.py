"""Unit and integration tests for the OCCE MCP Server and JSON-RPC 2.0 protocol."""

import json
import pytest
from occe.server import MCPServer
from occe.protocol import PROTOCOL_VERSION, SERVER_NAME


@pytest.fixture
def server():
    return MCPServer()


def test_mcp_initialize(server):
    req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "opencode-test", "version": "1.0.0"}
        }
    }
    resp = server.handle_message(req)
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == 1
    assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION
    assert resp["result"]["serverInfo"]["name"] == SERVER_NAME
    assert "tools" in resp["result"]["capabilities"]


def test_mcp_notifications_initialized(server):
    req = {
        "jsonrpc": "2.0",
        "method": "notifications/initialized"
    }
    resp = server.handle_message(req)
    assert resp is None


def test_mcp_tools_list(server):
    req = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/list",
        "params": {}
    }
    resp = server.handle_message(req)
    assert resp["id"] == 2
    tools = resp["result"]["tools"]
    tool_names = [t["name"] for t in tools]
    assert "code_skeleton" in tool_names
    assert "symbol_slice" in tool_names
    assert "smart_exec" in tool_names
    assert "test_compress" in tool_names
    assert "diff_compact" in tool_names
    assert "file_slice" in tool_names
    assert "token_ledger" in tool_names

    # Verify M8ven / OpenAI directory required tool hint annotations
    hint_keys = ["readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"]
    for t in tools:
        for k in hint_keys:
            assert k in t, f"Missing hint '{k}' in root of tool '{t['name']}'"
            assert isinstance(t[k], bool), f"Hint '{k}' in tool '{t['name']}' must be boolean"
            assert "annotations" in t, f"Missing annotations dict in tool '{t['name']}'"
            assert k in t["annotations"], f"Missing hint '{k}' in annotations of tool '{t['name']}'"
            assert isinstance(t["annotations"][k], bool), f"Annotation '{k}' in tool '{t['name']}' must be boolean"


def test_mcp_call_code_skeleton(server, tmp_path):
    py_file = tmp_path / "sample.py"
    py_file.write_text(
        "def compute_hash(val: str) -> str:\n"
        "    # 50 lines of complex hashing\n"
        "    return 'hashed_' + val\n",
        encoding="utf-8"
    )

    req = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "code_skeleton",
            "arguments": {"path": str(py_file)}
        }
    }
    resp = server.handle_message(req)
    assert resp["id"] == 3
    assert not resp["result"]["isError"]
    content_text = resp["result"]["content"][0]["text"]
    assert "def compute_hash(val: str) -> str:" in content_text
    assert "..." in content_text
    assert "50 lines of complex hashing" not in content_text


def test_mcp_call_symbol_slice(server, tmp_path):
    py_file = tmp_path / "sample.py"
    py_file.write_text(
        "class OrderService:\n"
        "    def create_order(self, item_id: str) -> str:\n"
        "        return 'order_123'\n"
        "    def cancel_order(self, order_id: str) -> bool:\n"
        "        return True\n",
        encoding="utf-8"
    )

    req = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "symbol_slice",
            "arguments": {"path": str(py_file), "symbol": "create_order"}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    content_text = resp["result"]["content"][0]["text"]
    assert "create_order" in content_text
    assert "cancel_order" not in content_text


def test_mcp_call_smart_exec(server):
    req = {
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {
            "name": "smart_exec",
            "arguments": {"command": "python -c \"print('Hello from MCP smart_exec')\""}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    assert "Hello from MCP smart_exec" in resp["result"]["content"][0]["text"]


def test_mcp_call_file_slice(server, tmp_path):
    f = tmp_path / "notes.txt"
    f.write_text("Alpha\nBeta\nGamma\nDelta\nEpsilon\n", encoding="utf-8")
    req = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "file_slice",
            "arguments": {"path": str(f), "start_line": 2, "end_line": 4}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    text = resp["result"]["content"][0]["text"]
    assert "Beta" in text
    assert "Gamma" in text
    assert "Delta" in text
    assert "Alpha" not in text


def test_mcp_call_token_ledger(server):
    req = {
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {
            "name": "token_ledger",
            "arguments": {}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    text = resp["result"]["content"][0]["text"]
    assert "OCCE Token Ledger" in text
    assert "Attention Health" in text


def test_mcp_call_symbol_slice_missing_symbol_shows_available(server, tmp_path):
    py_file = tmp_path / "sample.py"
    py_file.write_text(
        "class OrderService:\n"
        "    pass\n"
        "def create_order(): pass\n"
        "def cancel_order(): pass\n",
        encoding="utf-8"
    )

    req = {
        "jsonrpc": "2.0",
        "id": 10,
        "method": "tools/call",
        "params": {
            "name": "symbol_slice",
            "arguments": {"path": str(py_file), "symbol": "non_existent_fn"}
        }
    }
    resp = server.handle_message(req)
    assert resp["result"]["isError"]
    err_text = resp["result"]["content"][0]["text"]
    assert "Symbol 'non_existent_fn' not found" in err_text
    assert "Available symbols:" in err_text
    assert "OrderService" in err_text
    assert "create_order" in err_text


def test_mcp_client_notifications_ignored_cleanly(server):
    req_cancelled = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": 42}
    }
    assert server.handle_message(req_cancelled) is None

    req_progress = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progress": 50}
    }
    assert server.handle_message(req_progress) is None


def test_mcp_call_test_compress(server):
    req = {
        "jsonrpc": "2.0",
        "id": 11,
        "method": "tools/call",
        "params": {
            "name": "test_compress",
            "arguments": {"command": "python -c \"print('================ 5 passed in 0.20s ================')\""}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    assert "ALL 5 TESTS PASSED" in resp["result"]["content"][0]["text"]


def test_mcp_call_diff_compact(server):
    req = {
        "jsonrpc": "2.0",
        "id": 12,
        "method": "tools/call",
        "params": {
            "name": "diff_compact",
            "arguments": {"staged": False}
        }
    }
    resp = server.handle_message(req)
    assert not resp["result"]["isError"]
    text = resp["result"]["content"][0]["text"]
    assert "diff --git" in text or "OCCE" in text


def test_mcp_call_error_validation_branches(server):
    # Missing path in code_skeleton
    resp = server.handle_message({"jsonrpc": "2.0", "id": 13, "method": "tools/call", "params": {"name": "code_skeleton", "arguments": {}}})
    assert resp["result"]["isError"]

    # Nonexistent path
    resp = server.handle_message({"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "code_skeleton", "arguments": {"path": "invalid_p.py"}}})
    assert resp["result"]["isError"]

    # Missing command in smart_exec
    resp = server.handle_message({"jsonrpc": "2.0", "id": 15, "method": "tools/call", "params": {"name": "smart_exec", "arguments": {}}})
    assert resp["result"]["isError"]

    # Missing command in test_compress
    resp = server.handle_message({"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "test_compress", "arguments": {}}})
    assert resp["result"]["isError"]


def test_mcp_yellow_and_red_zone_alerts(server):
    # Simulate yellow zone
    server.ledger.session_tokens_sent = 30_000
    resp_yellow = server.execute_tool("token_ledger", {})
    assert "YELLOW ZONE" in resp_yellow["content"][0]["text"]

    # Simulate red zone
    server.ledger.session_tokens_sent = 50_000
    resp_red = server.execute_tool("token_ledger", {})
    assert "RED ZONE" in resp_red["content"][0]["text"]


def test_mcp_stdio_loop_execution(server, monkeypatch):
    import io
    import sys

    # Feed initialize followed by EOF
    mock_input = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 99, "method": "ping"}) + "\n"
    )
    mock_output = io.StringIO()

    monkeypatch.setattr(sys, "stdin", mock_input)
    monkeypatch.setattr(sys, "stdout", mock_output)

    server.run_stdio_loop()

    out = mock_output.getvalue().strip()
    resp = json.loads(out)
    assert resp["id"] == 99
    assert resp["result"] == {}


def test_mcp_unknown_method(server):
    req = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "non_existent_method"
    }
    resp = server.handle_message(req)
    assert resp["error"]["code"] == -32601


def test_mcp_ping(server):
    req = {
        "jsonrpc": "2.0",
        "id": 8,
        "method": "ping"
    }
    resp = server.handle_message(req)
    assert resp["result"] == {}


def _run_stdio(module: str, frames: list, timeout: float = 60.0) -> list:
    """Drive a server module over real stdio pipes (raw UTF-8 bytes, like MCP clients send)."""
    import os
    import subprocess
    import sys

    payload = "".join(f if isinstance(f, str) else json.dumps(f, ensure_ascii=False) for f in frames)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    proc = subprocess.run(
        [sys.executable, "-m", module],
        input=payload.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        env=env,
    )
    return [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]


def test_stdio_decodes_utf8_paths(tmp_path):
    src = tmp_path / "café_模块.py"
    src.write_text("def f():\n    return 1\n", encoding="utf-8")
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "code_skeleton", "arguments": {"path": str(src)}}}
    (resp,) = _run_stdio("occe.server", [json.dumps(req, ensure_ascii=False) + "\n"])
    assert resp["result"]["isError"] is False, resp
    assert "café_模块.py" in resp["result"]["content"][0]["text"]


def test_stdio_answers_every_request_even_malformed_ones():
    frames = [
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":null}\n',
        "[1, 2]\n",
        "not json\n",
        '{"jsonrpc":"2.0","id":2,"method":"ping"}\n',
    ]
    responses = _run_stdio("occe.server", frames)
    by_id = {r.get("id"): r for r in responses}
    assert by_id[1]["result"]["isError"] is True          # handled, not dropped
    assert by_id[2]["result"] == {}                        # loop still alive afterwards
    codes = sorted(r["error"]["code"] for r in responses if "error" in r)
    assert codes == [-32700, -32600]


def test_codemode_survives_bad_arguments():
    import shutil
    if not shutil.which("node"):
        pytest.skip("node not installed")
    frames = [
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"execute_occe_ts",'
        '"arguments":{"code":"return 1","timeout_ms":"fast"}}}\n',
        '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"execute_occe_ts",'
        '"arguments":null}}\n',
        '{"jsonrpc":"2.0","id":3,"method":"ping"}\n',
    ]
    by_id = {r.get("id"): r for r in _run_stdio("occe.codemode_server", frames)}
    assert json.loads(by_id[1]["result"]["content"][0]["text"])["result"] == 1
    assert by_id[2]["result"]["isError"] is True
    assert by_id[3]["result"] == {}


def test_numeric_and_boolean_arguments_sent_as_strings(server, tmp_path, monkeypatch):
    f = tmp_path / "notes.md"
    f.write_text("\n".join(f"line {i}" for i in range(1, 21)), encoding="utf-8")
    res = server.execute_tool("file_slice", {"path": str(f), "start_line": "5", "max_lines": "2"})
    assert res["isError"] is False
    text = res["content"][0]["text"]
    assert "L5-L6" in text and "line 5" in text and "line 7" not in text

    res = server.execute_tool("smart_exec", {"command": "echo hi", "max_lines": "5"})
    assert res["isError"] is False and "hi" in res["content"][0]["text"]

    seen = {}

    def fake_diff(**kwargs):
        seen.update(kwargs)
        return "[OCCE: Working directory clean (no changes)]", False

    monkeypatch.setattr("occe.server.generate_compact_diff", fake_diff)
    server.execute_tool("diff_compact", {"staged": "false", "exclude_generated": "false"})
    assert seen["staged"] is False and seen["exclude_generated"] is False


def test_commands_run_in_the_initialized_workspace_root(server, tmp_path):
    (tmp_path / "marker_for_occe.txt").write_text("x", encoding="utf-8")
    server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"rootPath": str(tmp_path)}})
    import os
    listing = "Get-ChildItem -Name" if os.name == "nt" else "ls"
    for tool in ("smart_exec", "test_compress"):
        res = server.execute_tool(tool, {"command": listing})
        assert "marker_for_occe.txt" in res["content"][0]["text"], tool
