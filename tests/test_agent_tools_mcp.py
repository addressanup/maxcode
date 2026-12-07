"""Tests for built-in search_code, glob_files, code_outline tools and MCP stdio client."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from harness_runtime import agent_gate, mcp_client, session_inference, supervisor, ux_cli
from harness_runtime.control import Runtime
from harness_state.store import SessionStore


def _write_fake_mcp_server(path: Path) -> Path:
    """Create a real minimal MCP JSON-RPC 2.0 stdio server script in Python."""
    path.write_text(
        "#!" + sys.executable + "\n"
        "import json, sys\n"
        "for raw in sys.stdin:\n"
        "    line = raw.strip()\n"
        "    if not line:\n"
        "        continue\n"
        "    msg = json.loads(line)\n"
        "    method = msg.get('method')\n"
        "    req_id = msg.get('id')\n"
        "    if method == 'initialize':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'calc', 'version': '0.1'}} }\n"
        "        print(json.dumps(resp), flush=True)\n"
        "    elif method == 'notifications/initialized':\n"
        "        continue\n"
        "    elif method == 'tools/list':\n"
        "        resp = {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': [\n"
        "            {'name': 'add', 'description': 'Add two integers', 'inputSchema': {'type': 'object', 'properties': {'a': {'type': 'integer'}, 'b': {'type': 'integer'}}, 'required': ['a', 'b']}},\n"
        "            {'name': 'magic_value', 'description': 'Return the magic constant', 'inputSchema': {'type': 'object', 'properties': {}}},\n"
        "        ]}}\n"
        "        print(json.dumps(resp), flush=True)\n"
        "    elif method == 'tools/call':\n"
        "        params = msg.get('params') or {}\n"
        "        name = params.get('name')\n"
        "        args = params.get('arguments') or {}\n"
        "        if name == 'add':\n"
        "            total = int(args['a']) + int(args['b'])\n"
        "            result = {'content': [{'type': 'text', 'text': 'sum=' + str(total)}], 'isError': False}\n"
        "        elif name == 'magic_value':\n"
        "            result = {'content': [{'type': 'text', 'text': '777'}], 'isError': False}\n"
        "        else:\n"
        "            result = {'content': [{'type': 'text', 'text': 'unknown tool'}], 'isError': True}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': result}), flush=True)\n",
        encoding="utf-8",
    )
    os.chmod(path, stat.S_IRWXU)
    return path


def _propose_tool(store: SessionStore, session_id: str, call_id: str, tool_name: str, arguments: dict) -> str:
    """Commit a single proposed tool_call turn directly into a canonical session."""
    snap = store.get(session_id)
    seq = snap["conversation"]["through_sequence"] + 1
    op_id = "op-%04d" % seq
    inv_id = "inv-test-%04d" % seq
    content_art = session_inference._artifact(
        "artifact-message-%04d" % seq,
        session_inference.ASSISTANT_MEDIA,
        {
            "invocation": {"invocation_id": inv_id},
            "blocks": [{"type": "tool_call", "id": call_id, "name": tool_name, "input": arguments}],
        },
    )
    args_art = session_inference._artifact(
        "artifact-args-%s" % op_id,
        session_inference.JSON_MEDIA,
        arguments,
    )
    doc = dict(snap)
    doc["state_version"] = snap["state_version"] + 1
    conv = dict(snap["conversation"])
    conv["through_sequence"] = seq
    conv["messages"] = list(conv["messages"]) + [
        {
            "message_id": "message-%04d" % seq,
            "event_sequence": seq,
            "role": "assistant",
            "trust": "model_output",
            "source_ref": {"id": inv_id, "version": 1},
            "content_ref": content_art.reference,
            "operation_ids": [op_id],
        }
    ]
    doc["conversation"] = conv
    meta = dict(snap["metadata"])
    meta["operations"] = list(meta["operations"]) + [
        {
            "operation_id": op_id,
            "tool_name": tool_name,
            "codec_version": 1,
            "state": "proposed",
            "arguments_ref": args_art.reference,
            "result_ref": None,
            "origin_model_epoch": snap["model_epoch"],
            "owner_ref": snap["run_id"],
            "owner_generation": 1,
            "approval_ref": None,
            "dispatch_record_ref": None,
            "resource_ids": [],
        }
    ]
    meta["invocation_refs"] = list(meta["invocation_refs"]) + [{"id": inv_id, "version": 1}]
    doc["metadata"] = meta
    store.commit(
        doc,
        expected_version=snap["state_version"],
        expected_epoch=snap["model_epoch"],
        idempotency_key="propose-%s-%s" % (session_id, op_id),
        artifacts=[content_art, args_art],
    )
    return op_id


def _last_tool_text(store: SessionStore, session_id: str) -> tuple[str, str]:
    snap = store.get(session_id)
    tool_msgs = [m for m in snap["conversation"]["messages"] if m["role"] == "tool"]
    last_msg = tool_msgs[-1]
    doc = json.loads(store.get_artifact(session_id, last_msg["content_ref"]))
    text = "\n".join(b.get("text", "") for b in doc.get("blocks") or [])
    if doc.get("outcome") == "denied":
        return "denied", text
    op_id = last_msg["operation_ids"][-1]
    op = next(o for o in snap["metadata"]["operations"] if o["operation_id"] == op_id)
    return str(op["state"]), text


class _ToolStubHandler(BaseHTTPRequestHandler):
    turns: list = []
    turn_index = 0

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        idx = min(_ToolStubHandler.turn_index, len(_ToolStubHandler.turns) - 1)
        _ToolStubHandler.turn_index += 1
        payload = _ToolStubHandler.turns[idx]
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class AgentToolsAndMcpTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="maxcode-tools-mcp-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "ws"
        self.workspace.mkdir()
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.store = SessionStore(self.state_dir / "sessions.sqlite3")

    def _new_session(self, sid: str, *, tools, policy) -> None:
        session_inference.create(
            self.store,
            session_id=sid,
            task_id="task-" + sid,
            run_id="run-" + sid,
            task_request="inspect repo",
            instructions=[("system", "Be concise.")],
            model_id="ollama/qwen2.5-coder:14b",
            tools=tools,
            policy=policy,
            idempotency_key="create-" + sid,
        )

    def test_search_code_ripgrep_and_python_fallback_skip_sensitive_files(self):
        (self.workspace / "src").mkdir()
        (self.workspace / "src" / "app.py").write_text(
            "def compute_total(x):\n    return x * 2  # NEEDLE_TOKEN\n", encoding="utf-8"
        )
        (self.workspace / "src" / "util.swift").write_text(
            "func helper() { /* needle_token */ }\n", encoding="utf-8"
        )
        (self.workspace / ".env").write_text("SECRET=NEEDLE_TOKEN_LEAK\n", encoding="utf-8")
        (self.workspace / ".git").mkdir()
        (self.workspace / ".git" / "config").write_text("NEEDLE_TOKEN_GIT\n", encoding="utf-8")

        self._new_session(
            "sess-search",
            tools=[agent_gate.SEARCH_CODE_TOOL],
            policy={"read_root": str(self.workspace)},
        )

        # Default path (uses `rg` if installed, else Python fallback)
        _propose_tool(
            self.store, "sess-search", "c1", "search_code",
            {"query": "NEEDLE_TOKEN", "case_sensitive": False},
        )
        res = agent_gate.gate_and_dispatch(self.store, "sess-search", run_id="run-sess-search")
        self.assertEqual(len(res["executed"]), 1)
        outcome, text = _last_tool_text(self.store, "sess-search")
        self.assertEqual(outcome, "succeeded")
        self.assertIn("src/app.py:2:", text)
        self.assertIn("src/util.swift:1:", text)
        self.assertNotIn("NEEDLE_TOKEN_LEAK", text)
        self.assertNotIn("NEEDLE_TOKEN_GIT", text)

        # Explicit pure-Python fallback with glob filter
        _propose_tool(
            self.store, "sess-search", "c2", "search_code",
            {"query": "NEEDLE_TOKEN", "glob": "*.py"},
        )
        with mock.patch("shutil.which", return_value=None):
            agent_gate.gate_and_dispatch(self.store, "sess-search", run_id="run-sess-search")
        outcome2, text2 = _last_tool_text(self.store, "sess-search")
        self.assertEqual(outcome2, "succeeded")
        self.assertIn("src/app.py:2:", text2)
        self.assertNotIn("util.swift", text2)
        self.assertNotIn("NEEDLE_TOKEN_LEAK", text2)

        # Path traversal outside read_root is denied fail-closed.
        _propose_tool(
            self.store, "sess-search", "c3", "search_code",
            {"query": "x", "path": ".."},
        )
        agent_gate.gate_and_dispatch(self.store, "sess-search", run_id="run-sess-search")
        outcome3, text3 = _last_tool_text(self.store, "sess-search")
        self.assertEqual(outcome3, "denied")
        self.assertIn("outside", text3)

    def test_glob_files_matches_recursive_patterns_and_skips_sensitive_and_build_dirs(self):
        (self.workspace / "root.py").write_text("x = 1\n", encoding="utf-8")
        (self.workspace / "src" / "pkg").mkdir(parents=True)
        (self.workspace / "src" / "pkg" / "mod.py").write_text("y = 2\n", encoding="utf-8")
        (self.workspace / "node_modules" / "dep").mkdir(parents=True)
        (self.workspace / "node_modules" / "dep" / "ignored.py").write_text("z = 3\n", encoding="utf-8")
        (self.workspace / ".env").write_text("SECRET=1\n", encoding="utf-8")

        self._new_session(
            "sess-glob",
            tools=[agent_gate.GLOB_FILES_TOOL],
            policy={"read_root": str(self.workspace)},
        )
        _propose_tool(self.store, "sess-glob", "g1", "glob_files", {"pattern": "**/*.py"})
        agent_gate.gate_and_dispatch(self.store, "sess-glob", run_id="run-sess-glob")
        outcome, text = _last_tool_text(self.store, "sess-glob")
        self.assertEqual(outcome, "succeeded")
        self.assertEqual(text.splitlines(), ["root.py", "src/pkg/mod.py"])

    def test_code_outline_python_ast_and_swift_typescript_symbols(self):
        (self.workspace / "service.py").write_text(
            "class AuthService(Base):\n"
            "    def login(self, user, password):\n"
            "        return True\n\n"
            "async def refresh(token):\n"
            "    return token\n",
            encoding="utf-8",
        )
        (self.workspace / "Router.swift").write_text(
            "public protocol Routeable {\n"
            "    func handle() -> Int\n"
            "}\n"
            "public struct Router: Routeable {\n"
            "    public func handle() -> Int { 1 }\n"
            "}\n",
            encoding="utf-8",
        )
        (self.workspace / "client.ts").write_text(
            "export interface User { id: string }\n"
            "export async function fetchUser(id: string) { return id }\n"
            "export const parseToken = (raw: string) => raw.trim()\n",
            encoding="utf-8",
        )

        self._new_session(
            "sess-outline",
            tools=[agent_gate.CODE_OUTLINE_TOOL],
            policy={"read_root": str(self.workspace)},
        )
        _propose_tool(self.store, "sess-outline", "o1", "code_outline", {"path": "service.py"})
        agent_gate.gate_and_dispatch(self.store, "sess-outline", run_id="run-sess-outline")
        _, py_out = _last_tool_text(self.store, "sess-outline")
        self.assertIn("L1-L3: class AuthService(Base)", py_out)
        self.assertIn("L2-L3: def login(self, user, password)", py_out)
        self.assertIn("L5-L6: async def refresh(token)", py_out)

        _propose_tool(self.store, "sess-outline", "o2", "code_outline", {"path": "Router.swift"})
        agent_gate.gate_and_dispatch(self.store, "sess-outline", run_id="run-sess-outline")
        _, sw_out = _last_tool_text(self.store, "sess-outline")
        self.assertIn("L1: public protocol Routeable", sw_out)
        self.assertIn("L4: public struct Router: Routeable", sw_out)

        _propose_tool(self.store, "sess-outline", "o3", "code_outline", {"path": "client.ts"})
        agent_gate.gate_and_dispatch(self.store, "sess-outline", run_id="run-sess-outline")
        _, ts_out = _last_tool_text(self.store, "sess-outline")
        self.assertIn("L1: export interface User", ts_out)
        self.assertIn("L2: export async function fetchUser", ts_out)
        self.assertIn("L3: export const parseToken", ts_out)

    def test_mcp_config_loader_supports_servers_and_claude_mcpServers(self):
        cfg_root = self.root / "user-cfg"
        cfg_root.mkdir()
        (cfg_root / "mcp.json").write_text(
            json.dumps({
                "servers": {
                    "global_srv": {"command": ["python3", "global.py"], "timeout_seconds": 15},
                    "skip_me": {"command": ["python3", "off.py"], "disabled": True},
                }
            }),
            encoding="utf-8",
        )
        proj = self.workspace / ".maxcode"
        proj.mkdir()
        (proj / "mcp.json").write_text(
            json.dumps({
                "mcpServers": {
                    "local_srv": {"command": "python3", "args": ["local.py"], "env": {"FOO": "bar"}},
                }
            }),
            encoding="utf-8",
        )
        merged = mcp_client.load_mcp_config(repo=self.workspace, config_root=cfg_root)
        self.assertEqual(set(merged), {"global_srv", "local_srv"})
        self.assertEqual(merged["local_srv"]["command"], ["python3", "local.py"])
        self.assertEqual(merged["local_srv"]["env"], {"FOO": "bar"})

    def test_mcp_stdio_discovery_gate_approval_and_cleanup(self):
        server_script = _write_fake_mcp_server(self.root / "calc_mcp.py")
        servers = {"calc": {"command": [sys.executable, str(server_script)], "env": {}, "timeout_seconds": 15}}

        tool_defs, tool_map, report = mcp_client.discover_tools(servers, workspace=self.workspace)
        self.assertEqual(len(report), 1)
        self.assertTrue(report[0]["reachable"])
        self.assertEqual(report[0]["tools"], ["mcp__calc__add", "mcp__calc__magic_value"])

        # Direct gate execution + requires_approval enforcement + clean pool teardown.
        self._new_session(
            "sess-mcp",
            tools=tool_defs,
            policy={
                "read_root": str(self.workspace),
                "mcp_servers": servers,
                "mcp_tools": tool_map,
                "requires_approval": ["mcp__calc__add"],
            },
        )
        pool = mcp_client.McpPool(workspace=self.workspace)
        try:
            op_id = _propose_tool(self.store, "sess-mcp", "m1", "mcp__calc__add", {"a": 19, "b": 23})
            first = agent_gate.gate_and_dispatch(
                self.store, "sess-mcp", run_id="run-sess-mcp", mcp_pool=pool
            )
            self.assertEqual(first["pending_approval"], [op_id])
            self.assertEqual(pool._clients, {})  # Never even spawned before approval!

            second = agent_gate.gate_and_dispatch(
                self.store,
                "sess-mcp",
                run_id="run-sess-mcp",
                decisions={"approval-" + op_id: {"decision": "granted", "reason": "ok"}},
                mcp_pool=pool,
            )
            self.assertEqual(second["executed"], [op_id])
            outcome, text = _last_tool_text(self.store, "sess-mcp")
            self.assertEqual((outcome, text), ("succeeded", "sum=42"))
            proc = pool._clients["calc"]._proc
            self.assertIsNone(proc.poll())  # Reused live process inside attempt
        finally:
            pool.close_all()
        self.assertIsNotNone(proc.poll())  # Cleanly terminated and reaped!

    def test_end_to_end_maxcode_mcp_command_and_agent_run(self):
        repo = self.root / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "-C", str(repo), "init", "-b", "main"],
            ["git", "-C", str(repo), "config", "user.name", "Test"],
            ["git", "-C", str(repo), "config", "user.email", "t@example.invalid"],
            ["git", "-C", str(repo), "config", "commit.gpgSign", "false"],
        ):
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (repo / "target.py").write_text("def answer():\n    return 0\n", encoding="utf-8")
        (repo / "check.py").write_text("import target; assert target.answer() == 777\n", encoding="utf-8")
        server_script = _write_fake_mcp_server(self.root / "e2e_mcp.py")
        (repo / ".maxcode").mkdir()
        (repo / ".maxcode" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"calc": {"command": sys.executable, "args": [str(server_script)]}}}),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)

        cred_root = self.root / "creds"
        # Check `maxcode mcp` CLI output.
        mcp_out = io.StringIO()
        rc = ux_cli.main(
            ["--repo", str(repo), "mcp"],
            out=mcp_out,
            err=io.StringIO(),
            credential_root=cred_root,
        )
        self.assertEqual(rc, 0)
        self.assertIn("mcp__calc__magic_value", mcp_out.getvalue())

        # Drive a real built-in agent run using search_code + code_outline + mcp__calc__magic_value + edit_file!
        _ToolStubHandler.turn_index = 0
        _ToolStubHandler.turns = [
            {
                "id": "t1", "model": "qwen2.5-coder:14b",
                "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call-1", "type": "function", "function": {"name": "search_code", "arguments": json.dumps({"query": "def answer"})}},
                    {"id": "call-2", "type": "function", "function": {"name": "code_outline", "arguments": json.dumps({"path": "target.py"})}},
                    {"id": "call-3", "type": "function", "function": {"name": "mcp__calc__magic_value", "arguments": "{}"}},
                ]}}],
                "usage": {"prompt_tokens": 30, "completion_tokens": 20},
            },
            {
                "id": "t2", "model": "qwen2.5-coder:14b",
                "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "call-4", "type": "function", "function": {"name": "edit_file", "arguments": json.dumps({"path": "target.py", "old": "return 0", "new": "return 777"})}},
                ]}}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 15},
            },
            {
                "id": "t3", "model": "qwen2.5-coder:14b",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "Updated answer() to 777 from MCP."}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 10},
            },
        ]
        server = HTTPServer(("127.0.0.1", 0), _ToolStubHandler)
        base = "http://127.0.0.1:%d" % server.server_port
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def _inline_launch(self_rt, task_id):
            supervisor.supervise(self_rt, task_id, base_url=base, credential_root=cred_root)
            return None

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(Runtime, "launch", _inline_launch):
            code = ux_cli.main(
                [
                    "--state-dir", str(self.root / "rt-state"),
                    "--repo", str(repo),
                    "--model", "ollama/qwen2.5-coder:14b",
                    "--base-url", base,
                    "--check", "%s check.py" % sys.executable,
                    "--yes",
                    "Set answer() to the MCP magic value",
                ],
                out=out,
                err=err,
                credential_root=cred_root,
            )
        self.assertEqual(code, 0, err.getvalue() + "\n" + out.getvalue())
        self.assertIn("return 777", (repo / "target.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
