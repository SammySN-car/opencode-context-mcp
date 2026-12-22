"""OCCE Model Context Protocol (MCP) JSON-RPC 2.0 stdio server.

Provides the 6 context optimization tools over standard input/output (stdio),
enforcing strict protocol framing, stderr logging isolation, and session state tracking.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import sys
import urllib.parse
from typing import Any, Callable, Dict, List, Optional

from occe.protocol import PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION, TOOL_DEFINITIONS
from occe.parsers.ast_skeleton import generate_python_skeleton, extract_symbol
from occe.parsers.file_slice import slice_file_lines
from occe.parsers.noise_gate import execute_shell_command
from occe.parsers.test_reducers import run_test_suite
from occe.parsers.diff_engine import generate_compact_diff
from occe.state.ledger import TokenLedger, AttentionZone, estimate_tokens
from occe.state.tombstone import TombstoneTracker

# Logging strictly to stderr to keep stdout clean for JSON-RPC messages
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [OCCE-MCP] %(levelname)s: %(message)s"
)
logger = logging.getLogger("occe.server")


def _list_available_symbols(source_code: str) -> List[str]:
    """Helper to list top-level symbols in a Python file for agent self-healing."""
    try:
        tree = ast.parse(source_code)
        symbols: List[str] = []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                symbols.append(node.name)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                symbols.append(node.target.id)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        symbols.append(t.id)
        return symbols[:15]
    except Exception:
        return []


def configure_stdio_utf8() -> None:
    """MCP frames are UTF-8; Windows pipes default to the ANSI code page (cp1252),
    which turned a path like 'café.py' into 'cafÃ©.py' before any tool saw it."""
    for stream in (sys.stdin, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def dispatch_line(
    handler: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
    line: str,
) -> Optional[Dict[str, Any]]:
    """Turn one stdio line into at most one JSON-RPC response.

    A request that cannot be handled still gets an error response with its id, so the
    client is never left waiting and the loop keeps serving later requests.
    """
    try:
        request = json.loads(line)
    except json.JSONDecodeError as e:
        logger.error("JSON decode error: %s", e)
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error: Invalid JSON"},
        }
    if not isinstance(request, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected a JSON object"},
        }
    try:
        return handler(request)
    except Exception as e:
        logger.exception("Error handling %s: %s", request.get("method"), e)
        msg_id = request.get("id")
        if msg_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32603, "message": f"Internal error: {e}"},
        }


def _int_arg(arguments: Dict[str, Any], key: str, default: Optional[int], minimum: int = 1) -> Optional[int]:
    """Read an integer argument; LLM clients often send numbers as strings ("40")."""
    value = arguments.get(key, default)
    if value is None or value == "":
        return default
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


def _bool_arg(arguments: Dict[str, Any], key: str, default: bool) -> bool:
    """Read a boolean argument; bool("false") is True, so strings are parsed."""
    value = arguments.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


class MCPServer:
    """Zero-dependency Model Context Protocol server communicating via stdio."""

    def __init__(self):
        self.ledger = TokenLedger()
        self.tombstones = TombstoneTracker()
        self.workspace_root: Optional[str] = None
        self.running = True
        self.suppress_zone_notices = False

    def _resolve_path(self, raw_path: str) -> Optional[str]:
        """Resiliently resolve relative or absolute file paths across OS and workspace roots."""
        cleaned = str(raw_path).strip().strip("'\"")
        if not cleaned:
            return None
        if os.path.exists(cleaned):
            return os.path.abspath(cleaned)
        if self.workspace_root:
            cand = os.path.join(self.workspace_root, cleaned)
            if os.path.exists(cand):
                return os.path.abspath(cand)
        norm = os.path.normpath(cleaned)
        if os.path.exists(norm):
            return os.path.abspath(norm)
        return None

    def _format_tool_response(self, text: str, is_error: bool = False) -> Dict[str, Any]:
        """Wrap output in standard MCP tools/call content structure."""
        zone = self.ledger.current_zone
        final_text = text

        # Non-intrusive budget guidance appended when context crosses thresholds
        if not self.suppress_zone_notices:
            if zone == AttentionZone.YELLOW:
                final_text += (
                    f"\n\n[OCCE Notice: Session context in YELLOW ZONE "
                    f"(~{self.ledger.total_context_tokens:,} tokens). "
                    f"Attention fading. Prefer code_skeleton & test_compress over raw reads.]"
                )
            elif zone == AttentionZone.RED:
                final_text += (
                    f"\n\n[OCCE ALERT: Session context in RED ZONE "
                    f"(~{self.ledger.total_context_tokens:,} tokens). "
                    "High risk of Zen rate limit lockout & hallucinated edits! "
                    "Run /compact or restart session.]"
                )

        return {
            "content": [
                {
                    "type": "text",
                    "text": final_text
                }
            ],
            "isError": is_error
        }

    def _error(self, text: str) -> Dict[str, Any]:
        return self._format_tool_response(text, is_error=True)

    def execute_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute one of the registered OCCE tools."""
        try:
            if name == "code_skeleton":
                raw_path = str(arguments.get("path", "")).strip().strip("'\"")
                if not raw_path:
                    return self._error("[OCCE Error: Parameter 'path' is required]")

                resolved_path = self._resolve_path(raw_path)
                if not resolved_path:
                    abs_p = os.path.abspath(raw_path)
                    return self._error(f"[OCCE Error: File '{raw_path}' not found at '{abs_p}']")

                with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()

                depth = _int_arg(arguments, "depth", 3)
                skeleton = generate_python_skeleton(content, max_depth=depth)

                raw_tok = estimate_tokens(content)
                opt_tok = estimate_tokens(skeleton)
                self.ledger.record_savings("code_skeleton", raw_tok, opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)
                self.tombstones.record_read(
                    turn=self.ledger.turn_count, filepath=resolved_path, token_count=opt_tok
                )

                reduction = ((raw_tok - opt_tok) / raw_tok) * 100 if raw_tok > 0 else 0
                header = (
                    f"# [OCCE AST Skeleton: {os.path.basename(resolved_path)} | "
                    f"~{raw_tok} -> ~{opt_tok} tokens ({reduction:.1f}% saved)]\n"
                )
                return self._format_tool_response(header + skeleton)

            elif name == "symbol_slice":
                raw_path = str(arguments.get("path", "")).strip().strip("'\"")
                symbol = str(arguments.get("symbol", "")).strip()

                if not raw_path:
                    return self._error("[OCCE Error: Parameter 'path' is required]")
                if not symbol:
                    return self._error("[OCCE Error: Parameter 'symbol' is required]")

                resolved_path = self._resolve_path(raw_path)
                if not resolved_path:
                    abs_p = os.path.abspath(raw_path)
                    return self._error(f"[OCCE Error: File '{raw_path}' not found at '{abs_p}']")

                with open(resolved_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()

                slice_code = extract_symbol(content, symbol)
                if slice_code is None:
                    avail = _list_available_symbols(content)
                    avail_str = f" Available symbols: {', '.join(avail)}" if avail else ""
                    return self._format_tool_response(
                        f"[OCCE Error: Symbol '{symbol}' not found in '{raw_path}'.{avail_str}]",
                        is_error=True
                    )

                raw_tok = estimate_tokens(content)
                opt_tok = estimate_tokens(slice_code)
                self.ledger.record_savings("symbol_slice", raw_tok, opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)

                header = (
                    f"# [OCCE Symbol Slice: '{symbol}' in {os.path.basename(raw_path)} | ~{opt_tok} tokens]\n"
                )
                return self._format_tool_response(header + slice_code)

            elif name == "smart_exec":
                command = arguments.get("command")
                if not command:
                    return self._error("[OCCE Error: Parameter 'command' is required]")

                max_lines = _int_arg(arguments, "max_lines", 60)
                output, is_error = execute_shell_command(
                    command, max_lines=max_lines, cwd=self.workspace_root
                )

                raw_tok = estimate_tokens(command) * 2 + 100
                opt_tok = estimate_tokens(output)
                self.ledger.record_savings("smart_exec", raw_tok, opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)

                return self._format_tool_response(output, is_error=is_error)

            elif name == "test_compress":
                command = arguments.get("command")
                if not command:
                    return self._error("[OCCE Error: Parameter 'command' is required]")

                report, is_error = run_test_suite(command, cwd=self.workspace_root)
                opt_tok = estimate_tokens(report)
                self.ledger.record_savings("test_compress", raw_tokens=opt_tok * 4, optimized_tokens=opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)

                return self._format_tool_response(report, is_error=is_error)

            elif name == "diff_compact":
                filepath = arguments.get("filepath")
                staged = _bool_arg(arguments, "staged", False)
                exclude_generated = _bool_arg(arguments, "exclude_generated", True)
                diff_text, is_error = generate_compact_diff(
                    filepath=filepath,
                    staged=staged,
                    cwd=self.workspace_root,
                    exclude_generated=exclude_generated,
                )

                opt_tok = estimate_tokens(diff_text)
                self.ledger.record_savings("diff_compact", raw_tokens=opt_tok * 3, optimized_tokens=opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)

                return self._format_tool_response(diff_text, is_error=is_error)

            elif name == "file_slice":
                raw_path = str(arguments.get("path", "")).strip().strip("'\"")
                if not raw_path:
                    return self._error("[OCCE Error: Parameter 'path' is required]")

                resolved_path = self._resolve_path(raw_path)
                if not resolved_path:
                    abs_p = os.path.abspath(raw_path)
                    return self._error(f"[OCCE Error: File '{raw_path}' not found at '{abs_p}']")

                start_line = _int_arg(arguments, "start_line", 1)
                end_line = _int_arg(arguments, "end_line", None)
                max_lines = _int_arg(arguments, "max_lines", 60)

                slice_text, is_error = slice_file_lines(
                    filepath=resolved_path,
                    start_line=start_line,
                    end_line=end_line,
                    max_lines=max_lines
                )

                opt_tok = estimate_tokens(slice_text)
                self.ledger.record_savings("file_slice", raw_tokens=opt_tok * 5, optimized_tokens=opt_tok)
                self.ledger.record_turn(input_tokens=opt_tok)
                return self._format_tool_response(slice_text, is_error=is_error)

            elif name == "token_ledger":
                report = self.ledger.format_status_report()
                return self._format_tool_response(report)

            else:
                return self._error(f"[OCCE Error: Tool '{name}' not found]")

        except Exception as e:
            logger.exception("Error executing tool %s: %s", name, e)
            return self._error(f"[OCCE Unexpected Error: {str(e)}]")

    def handle_message(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Process a single incoming JSON-RPC request or notification."""
        method = request.get("method", "")
        msg_id = request.get("id")

        logger.debug("Received method: %s, id: %s", method, msg_id)

        if method == "initialize":
            params = request.get("params") or {}
            root_path = params.get("rootPath")
            root_uri = params.get("rootUri")
            if root_path and os.path.isdir(str(root_path)):
                self.workspace_root = os.path.abspath(str(root_path))
            elif root_uri and str(root_uri).startswith("file://"):
                parsed = urllib.parse.unquote(str(root_uri)[7:])
                is_drive_path = len(parsed) > 2 and parsed.startswith("/") and parsed[2] == ":"
                if sys.platform == "win32" and is_drive_path:
                    parsed = parsed[1:]
                if os.path.isdir(parsed):
                    self.workspace_root = os.path.abspath(parsed)

            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False}
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": SERVER_VERSION
                    }
                }
            }

        # Notifications must never get a response.
        elif method.startswith("notifications/"):
            logger.debug("Handled client notification: %s", method)
            return None

        elif method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "tools": TOOL_DEFINITIONS
                }
            }

        elif method == "tools/call":
            params = request.get("params") or {}
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            result = self.execute_tool(tool_name, arguments)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": result
            }

        elif method == "ping":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {}
            }

        else:
            if msg_id is not None:
                return {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {
                        "code": -32601,
                        "message": f"Method '{method}' not found"
                    }
                }
            return None

    def run_stdio_loop(self) -> None:
        """Run standard I/O (stdio) event loop reading and writing JSON-RPC messages."""
        logger.info("%s v%s running on stdio transport", SERVER_NAME, SERVER_VERSION)
        configure_stdio_utf8()
        while self.running:
            try:
                line = sys.stdin.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                response = dispatch_line(self.handle_message, line)
                if response is not None:
                    sys.stdout.write(json.dumps(response) + "\n")
                    sys.stdout.flush()
            except Exception as e:
                logger.exception("Unexpected error in stdio loop: %s", e)

def main():
    """Main entrypoint for the OCCE MCP server CLI."""
    if "--codemode" in sys.argv[1:]:
        from occe.codemode_server import main as codemode_main

        codemode_main()
        return
    server = MCPServer()
    server.run_stdio_loop()


if __name__ == "__main__":
    main()
