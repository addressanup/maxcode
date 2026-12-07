"""Zero-dependency Model Context Protocol (MCP) stdio client and config loader.

Speaks JSON-RPC 2.0 over newline-delimited stdio (`initialize`,
`notifications/initialized`, `tools/list`, `tools/call`) so Maxcode's built-in
agent can discover and invoke any standard MCP server while preserving
Maxcode's policy gate, approval workflow, budgets, and attempt-owned cleanup.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import VERSION
from .sandbox import config_directory

MCP_PROTOCOL_VERSION = "2024-11-05"
MAX_MCP_OUTPUT_BYTES = 65536
DEFAULT_MCP_TIMEOUT = 30
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_SAFE_SEGMENT_RE = re.compile(r"[^A-Za-z0-9_-]+")


class McpError(Exception):
    """Raised when an MCP server fails to start, handshake, or execute."""


def sanitize_segment(name: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", name.strip()).strip("_")
    return cleaned[:48] or "tool"


def make_tool_name(server: str, remote_tool: str) -> str:
    """Build a canonical namespaced tool identifier: `mcp__<server>__<tool>`."""
    return "mcp__%s__%s" % (sanitize_segment(server), sanitize_segment(remote_tool))


def parse_tool_name(name: str) -> Optional[Tuple[str, str]]:
    """Split `mcp__<server>__<tool>` into `(server, tool)` or return None."""
    if not name.startswith("mcp__"):
        return None
    rest = name[5:]
    if "__" not in rest:
        return None
    server, tool = rest.split("__", 1)
    if not server or not tool:
        return None
    return server, tool


def normalize_server_spec(name: str, raw: Any) -> Dict[str, Any]:
    """Normalize a server entry from either `servers` or Claude/Cursor `mcpServers`."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise McpError("Invalid MCP server name %r (use letters, digits, _, -)" % (name,))
    if not isinstance(raw, dict):
        raise McpError("MCP server %r must be a JSON object" % name)
    cmd = raw.get("command")
    args = raw.get("args")
    if isinstance(cmd, str) and cmd.strip():
        argv: List[str] = [cmd.strip()]
        if args is not None:
            if not isinstance(args, list) or any(not isinstance(a, str) for a in args):
                raise McpError("MCP server %r args must be a list of strings" % name)
            argv.extend(args)
    elif isinstance(cmd, list) and cmd and all(isinstance(p, str) and p for p in cmd):
        argv = list(cmd)
    else:
        raise McpError("MCP server %r needs a non-empty command" % name)

    env_raw = raw.get("env")
    env: Dict[str, str] = {}
    if env_raw is not None:
        if not isinstance(env_raw, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in env_raw.items()
        ):
            raise McpError("MCP server %r env must map strings to strings" % name)
        env = dict(env_raw)

    timeout = raw.get("timeout_seconds", DEFAULT_MCP_TIMEOUT)
    if type(timeout) is not int or not 1 <= timeout <= 300:
        raise McpError("MCP server %r timeout_seconds must be an integer 1..300" % name)

    spec: Dict[str, Any] = {
        "command": argv,
        "env": env,
        "timeout_seconds": timeout,
    }
    cwd = raw.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not cwd:
            raise McpError("MCP server %r cwd must be a non-empty string" % name)
        spec["cwd"] = cwd
    return spec


def _load_one_file(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError("Could not read MCP config %s: %s" % (path, exc)) from exc
    if not isinstance(doc, dict):
        raise McpError("MCP config %s must be a JSON object" % path)
    section = doc.get("servers")
    if section is None:
        section = doc.get("mcpServers")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise McpError("MCP config %s servers section must be an object" % path)
    parsed: Dict[str, Dict[str, Any]] = {}
    for name, raw in section.items():
        if isinstance(raw, dict) and raw.get("disabled") is True:
            continue
        parsed[name] = normalize_server_spec(name, raw)
    return parsed


def load_mcp_config(
    repo: Optional[Path] = None,
    *,
    config_root: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load merged MCP server config from user config dir and `<repo>/.maxcode/mcp.json`."""
    servers: Dict[str, Dict[str, Any]] = {}
    try:
        base_cfg = Path(config_root) if config_root is not None else config_directory()
    except RuntimeError:
        base_cfg = None
    if base_cfg is not None:
        servers.update(_load_one_file(base_cfg / "mcp.json"))
    if repo is not None:
        servers.update(_load_one_file(Path(repo) / ".maxcode" / "mcp.json"))
    return servers


def _format_tool_result(result: Any) -> Tuple[bool, str]:
    if not isinstance(result, dict):
        text = json.dumps(result, sort_keys=True)
        return True, text[:MAX_MCP_OUTPUT_BYTES]
    is_error = bool(result.get("isError"))
    parts: List[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                parts.append(str(block))
                continue
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif kind == "resource" and isinstance(block.get("resource"), dict):
                res = block["resource"]
                if isinstance(res.get("text"), str):
                    parts.append(res["text"])
                else:
                    parts.append(json.dumps(res, sort_keys=True))
            else:
                parts.append(json.dumps(block, sort_keys=True))
    elif content is not None:
        parts.append(str(content))
    else:
        parts.append(json.dumps(result, sort_keys=True))
    text = "\n".join(parts)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_MCP_OUTPUT_BYTES:
        text = encoded[:MAX_MCP_OUTPUT_BYTES].decode("utf-8", errors="replace")
        text += "\n[truncated %d bytes]" % (len(encoded) - MAX_MCP_OUTPUT_BYTES)
    return (not is_error), text


class StdioMcpClient:
    """Single stdio JSON-RPC 2.0 MCP server process."""

    def __init__(
        self,
        name: str,
        spec: Dict[str, Any],
        *,
        workspace: Optional[Path] = None,
    ):
        self.name = name
        self.spec = spec
        self.timeout = int(spec.get("timeout_seconds", DEFAULT_MCP_TIMEOUT))
        self._next_id = 1
        self._queue: queue.Queue[Optional[Dict[str, Any]]] = queue.Queue()
        self._closed = False
        self._initialized = False

        cwd: Optional[str] = None
        if spec.get("cwd"):
            raw_cwd = Path(spec["cwd"])
            if not raw_cwd.is_absolute() and workspace is not None:
                cwd = str((workspace / raw_cwd).resolve())
            else:
                cwd = str(raw_cwd.resolve())
        elif workspace is not None:
            cwd = str(workspace.resolve())

        env = dict(os.environ)
        env.update(spec.get("env") or {})

        try:
            self._proc = subprocess.Popen(
                list(spec["command"]),
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError as exc:
            raise McpError("Could not start MCP server %s: %s" % (name, exc)) from exc

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        stdout = self._proc.stdout
        if stdout is None:
            self._queue.put(None)
            return
        try:
            while True:
                raw = stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    self._queue.put(msg)
        finally:
            self._queue.put(None)

    def _send(self, payload: Dict[str, Any]) -> None:
        if self._closed or self._proc.stdin is None:
            raise McpError("MCP server %s is closed" % self.name)
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self._proc.stdin.write(data)
            self._proc.stdin.flush()
        except OSError as exc:
            raise McpError("Failed writing to MCP server %s: %s" % (self.name, exc)) from exc

    def _request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        req_id = self._next_id
        self._next_id += 1
        message: Dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("MCP server %s timed out on %s" % (self.name, method))
            try:
                incoming = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise McpError("MCP server %s timed out on %s" % (self.name, method))
            if incoming is None:
                raise McpError("MCP server %s exited unexpectedly during %s" % (self.name, method))
            if incoming.get("id") != req_id:
                # Ignore server notifications or unrelated messages.
                continue
            if "error" in incoming and incoming["error"] is not None:
                err = incoming["error"]
                detail = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise McpError("MCP %s error (%s): %s" % (self.name, method, detail))
            return incoming.get("result")

    def initialize(self) -> Dict[str, Any]:
        if self._initialized:
            return {}
        result = self._request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "maxcode", "version": VERSION},
            },
        )
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True
        return result if isinstance(result, dict) else {}

    def list_tools(self) -> List[Dict[str, Any]]:
        self.initialize()
        result = self._request("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            return []
        return [t for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str) and t["name"]]

    def call_tool(self, remote_name: str, arguments: Dict[str, Any]) -> Tuple[bool, str]:
        self.initialize()
        result = self._request("tools/call", {"name": remote_name, "arguments": arguments})
        return _format_tool_result(result)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except OSError:
            pass
        if self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
        try:
            if self._proc.stdout is not None:
                self._proc.stdout.close()
        except OSError:
            pass


class McpPool:
    """Attempt-owned pool of live MCP stdio clients; closed deterministically on exit."""

    def __init__(self, *, workspace: Optional[Path] = None):
        self.workspace = workspace
        self._clients: Dict[str, StdioMcpClient] = {}

    def call(
        self,
        server_name: str,
        spec: Dict[str, Any],
        remote_tool: str,
        arguments: Dict[str, Any],
    ) -> Tuple[bool, str]:
        client = self._clients.get(server_name)
        if client is None or client._proc.poll() is not None:
            if client is not None:
                client.close()
            client = StdioMcpClient(server_name, spec, workspace=self.workspace)
            self._clients[server_name] = client
        try:
            return client.call_tool(remote_tool, arguments)
        except McpError:
            client.close()
            self._clients.pop(server_name, None)
            raise

    def close_all(self) -> None:
        for client in list(self._clients.values()):
            client.close()
        self._clients.clear()


def discover_tools(
    servers: Dict[str, Dict[str, Any]],
    *,
    workspace: Optional[Path] = None,
    max_tools: int = 48,
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, str]], List[Dict[str, Any]]]:
    """Query configured MCP servers and build canonical Maxcode tool definitions."""
    tool_defs: List[Dict[str, Any]] = []
    tool_map: Dict[str, Dict[str, str]] = {}
    report: List[Dict[str, Any]] = []

    for server_name in sorted(servers):
        spec = servers[server_name]
        client: Optional[StdioMcpClient] = None
        try:
            client = StdioMcpClient(server_name, spec, workspace=workspace)
            remote_tools = client.list_tools()
            names: List[str] = []
            for entry in remote_tools:
                if len(tool_defs) >= max_tools:
                    break
                remote_name = str(entry["name"])
                canonical = make_tool_name(server_name, remote_name)
                if canonical in tool_map:
                    continue
                schema = entry.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                desc = str(entry.get("description") or ("MCP tool %s on %s" % (remote_name, server_name)))
                tool_defs.append(
                    {
                        "name": canonical,
                        "description": "[MCP:%s] %s" % (server_name, desc),
                        "parameters": schema,
                    }
                )
                tool_map[canonical] = {"server": server_name, "tool": remote_name}
                names.append(canonical)
            report.append({"server": server_name, "reachable": True, "tools": names, "error": None})
        except McpError as exc:
            report.append({"server": server_name, "reachable": False, "tools": [], "error": str(exc)})
        finally:
            if client is not None:
                client.close()

    return tool_defs, tool_map, report
