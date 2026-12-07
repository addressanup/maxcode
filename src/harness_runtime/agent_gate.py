"""The tool gate: decide proposals, execute allowed tools, commit outcomes.

Every proposed operation crosses this gate before any effect. Decisions and
results land as canonical records: denials fail with an observable denial
blob, approvals park at awaiting_approval, and allowed tools run through the
operation's legal chain. The repetition control replays recorded proposal
history after each outcome, so a restarted loop reaches the same stop.
"""

import ast
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import termios
import time
import tty
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from harness_agent.plan import validate_plan
from harness_agent.repetition import repetition_decision, repetition_notice
from harness_state import InvalidSnapshot

from . import mcp_client, sandbox, session_inference

# The tools this gate can execute today. Declaring other tools is legal;
# proposals for them are denied honestly.
EXECUTABLE = {"read_file", "write_file", "edit_file", "run_command",
              "list_files", "search_code", "glob_files", "code_outline",
              "start_process", "poll_process", "stop_process",
              "write_process", "update_plan"}
READ_CAP = 65536
WRITE_CAP = 65536
COMMAND_CAP = 65536
INPUT_CAP = 4096
LIST_CAP = 1024
SEARCH_MAX_RESULTS = 500
SEARCH_FILE_CAP = 262144
NOTICE_AFTER = 5
STOP_AFTER_FAILURES = 8
_IGNORED_SEARCH_DIRS = frozenset({".git", ".build", ".swiftpm", "__pycache__", "node_modules", ".venv"})

SEARCH_CODE_TOOL = {
    "name": "search_code",
    "description": "Search workspace files with ripgrep (or regex fallback) and return path:line: text matches.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Regex or literal search pattern."},
            "path": {"type": "string", "description": "Optional relative directory or file path."},
            "glob": {"type": "string", "description": "Optional file glob filter, e.g. '*.py'."},
            "literal": {"type": "boolean", "description": "Match query as a fixed string instead of regex."},
            "case_sensitive": {"type": "boolean", "description": "Whether matching is case-sensitive (default true)."},
            "max_results": {"type": "integer", "description": "Max matching lines to return (default 100, max 500)."},
        },
        "required": ["query"],
    },
}

GLOB_FILES_TOOL = {
    "name": "glob_files",
    "description": "Find files matching a glob pattern (e.g. '**/*.py' or 'Sources/**/*.swift') inside the workspace.",
    "parameters": {
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "Glob pattern such as '**/*.py' or 'test_*.py'."},
            "path": {"type": "string", "description": "Optional relative subdirectory to search inside."},
            "max_results": {"type": "integer", "description": "Max matching paths to return (default 200)."},
        },
        "required": ["pattern"],
    },
}

CODE_OUTLINE_TOOL = {
    "name": "code_outline",
    "description": "Return a line-numbered outline of classes, structs, protocols, and functions in a source file.",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Relative path to the source file."},
        },
        "required": ["path"],
    },
}

CODE_INTELLIGENCE_TOOLS = (SEARCH_CODE_TOOL, GLOB_FILES_TOOL, CODE_OUTLINE_TOOL)


def _descriptor(store, snapshot, ref_key):
    ref = snapshot["metadata"][ref_key]
    if ref["id"] == "none":
        return None
    resource = next((r for r in snapshot["metadata"]["resources"]
                     if r["resource_id"] == ref["id"]), None)
    if resource is None:
        raise InvalidSnapshot("The %s record is missing" % ref_key)
    return json.loads(store.get_artifact(snapshot["session_id"],
                                         resource["descriptor_ref"]))


def _call_id(store, snapshot, operation_id):
    """The model's call ID for a proposal: positional in its message's calls."""
    for message in snapshot["conversation"]["messages"]:
        if operation_id not in message["operation_ids"]:
            continue
        document = json.loads(store.get_artifact(
            snapshot["session_id"], message["content_ref"]))
        calls = [block for block in document["blocks"]
                 if block.get("type") == "tool_call"]
        index = message["operation_ids"].index(operation_id)
        return calls[index]["id"]
    raise InvalidSnapshot("No message proposes this operation")


def _outcome_map(store, snapshot):
    """op_id → denied, for operations whose recorded result is a denial."""
    denials = set()
    for message in snapshot["conversation"]["messages"]:
        if message["role"] != "tool":
            continue
        document = json.loads(store.get_artifact(
            snapshot["session_id"], message["content_ref"]))
        if document.get("outcome") == "denied":
            denials.update(message["operation_ids"])
    return denials


def _history(store, snapshot):
    """Recorded proposals in order, with their decided outcomes."""
    denials = _outcome_map(store, snapshot)
    entries = []
    for op in snapshot["metadata"]["operations"]:
        if op["state"] == "proposed":
            continue  # Being decided now; the loop appends its true outcome.
        if op["state"] == "succeeded":
            outcome = "succeeded"
        elif op["state"] == "failed":
            outcome = "denied" if op["operation_id"] in denials else "failed"
        else:
            outcome = "unknown"
        entries.append({"tool": op["tool_name"],
                        "arguments_sha256": hashlib.sha256(store.get_artifact(
                            snapshot["session_id"], op["arguments_ref"])).hexdigest(),
                        "outcome": outcome})
    return entries


def _update_plan(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the update_plan proposal: (status, text, bytes_consumed).

    The runtime tool writes no workspace bytes: the executor only validates
    the proposed list — the accepted version lands in the result commit so
    the plan record stays bound to its operation.
    """
    try:
        arguments = json.loads(store.get_artifact(
            snapshot["session_id"], operation["arguments_ref"]))
        steps = validate_plan((arguments or {}).get("steps")
                              if type(arguments) is dict else None)
    except (ValueError, TypeError, InvalidSnapshot) as exc:
        return "error", "update_plan rejected the proposal: %s" % exc, 0
    return "ok", ("plan update accepted: %d steps" % len(steps)), 0


def _read_file(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the read_file proposal: (status, text, bytes_consumed).

    A deny is a policy refusal that never touches the filesystem; an error is
    an executed read that failed — only errors count as failures. Consumed
    bytes count anything read from disk, including a failed decode.
    """
    root = policy.get("read_root")
    if root is None:
        return "deny", "read_file requires a declared read_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path = arguments.get("path")
    if type(path) is not str:
        return "deny", "read_file needs a path string", 0
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root", 0
    if _sensitive(target, store.path.parent):
        return "deny", "path matches a sensitive-file rule", 0
    try:
        size = target.stat().st_size
    except OSError as exc:
        return "error", "read failed: %s" % (exc.strerror or exc), 0
    if size > READ_CAP:
        return "error", "file exceeds the %d byte read cap" % READ_CAP, 0
    if byte_budget is not None and size > byte_budget:
        return ("deny", "file of %d bytes exceeds the read budget remainder (%d)"
                % (size, byte_budget), 0)
    try:
        data = target.read_bytes()
    except OSError as exc:
        return "error", "read failed: %s" % (exc.strerror or exc), 0
    try:
        return "ok", data.decode("utf-8"), len(data)
    except UnicodeDecodeError:
        return "error", "file is not valid UTF-8", len(data)


def _write_file(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the write_file proposal: (status, text, bytes_consumed).

    The write lands atomically (same-directory temporary, then rename) so an
    interrupted attempt never leaves a half-written target. Denials never
    touch the filesystem; overwriting an existing file is reported plainly.
    """
    root = policy.get("write_root")
    if root is None:
        return "deny", "write_file requires a declared write_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path, content = arguments.get("path"), arguments.get("content")
    if type(path) is not str or type(content) is not str:
        return "deny", "write_file needs path and content strings", 0
    data = content.encode("utf-8")
    if len(data) > WRITE_CAP:
        return "deny", "content exceeds the %d byte write cap" % WRITE_CAP, 0
    if byte_budget is not None and len(data) > byte_budget:
        return ("deny", "content of %d bytes exceeds the write budget remainder (%d)"
                % (len(data), byte_budget), 0)
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared write_root", 0
    if _sensitive(target, store.path.parent):
        return "deny", "path matches a sensitive-file rule", 0
    if not target.parent.is_dir():
        return "error", "the parent directory does not exist", 0
    if target.is_dir():
        return "error", "the target is a directory", 0
    existed = target.exists()
    temporary = target.with_name(target.name + ".maxcode-tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return "error", "write failed: %s" % (exc.strerror or exc), len(data)
    note = "overwrote" if existed else "wrote"
    return "ok", "%s %d bytes at %s" % (note, len(data), path), len(data)


def _list_files(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the list_files proposal: a sorted listing inside read_root.

    Entries are relative paths, directories marked with a trailing slash,
    capped at LIST_CAP entries and LIST_CAP bytes of text. Sensitive
    entries are filtered out rather than named.
    """
    root = policy.get("read_root")
    if root is None:
        return "deny", "list_files requires a declared read_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path = arguments.get("path", ".")
    if type(path) is not str:
        return "deny", "list_files needs a path string", 0
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root", 0
    if _sensitive(target, store.path.parent):
        return "deny", "path matches a sensitive-file rule", 0
    if not target.is_dir():
        return "error", "the target is not a directory", 0
    state = store.path.parent
    entries = []
    truncated = False
    for directory, dirnames, filenames in os.walk(target):
        dirnames.sort()
        kept = []
        for name in dirnames:
            full = Path(directory) / name
            if _sensitive(full, state):
                continue
            kept.append(name)
            entries.append(str(full.relative_to(base)) + "/")
        dirnames[:] = kept
        for name in sorted(filenames):
            full = Path(directory) / name
            if _sensitive(full, state):
                continue
            entries.append(str(full.relative_to(base)))
        if len(entries) >= LIST_CAP:
            entries = entries[:LIST_CAP]
            truncated = True
            break
    entries.sort()
    text = "\n".join(entries)
    if truncated:
        text += "\n[truncated at %d entries]" % LIST_CAP
    if not text:
        text = "(empty)"
    data = text.encode("utf-8")
    if byte_budget is not None and len(data) > byte_budget:
        return ("deny", "listing of %d bytes exceeds the read budget "
                "remainder (%d)" % (len(data), byte_budget), 0)
    return "ok", text, len(data)


def _glob_matches(rel_posix, pattern):
    """Match a POSIX relative path against a glob pattern, including `**/` prefixes."""
    if fnmatch.fnmatch(rel_posix, pattern):
        return True
    try:
        if PurePosixPath(rel_posix).match(pattern):
            return True
    except ValueError:
        pass
    if pattern.startswith("**/") and fnmatch.fnmatch(rel_posix, pattern[3:]):
        return True
    return False


def _search_code_python(base, target, state, *, query, file_glob, literal, case_sensitive, max_results):
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(re.escape(query) if literal else query, flags)
    except re.error as exc:
        return "error", "invalid search regex: %s" % exc
    matches = []
    truncated = False

    def _scan_file(full_path):
        nonlocal truncated
        if _sensitive(full_path, state):
            return
        rel = full_path.relative_to(base).as_posix()
        if file_glob and not _glob_matches(rel, file_glob) and not fnmatch.fnmatch(full_path.name, file_glob):
            return
        try:
            if full_path.stat().st_size > SEARCH_FILE_CAP:
                return
            raw = full_path.read_bytes()
        except OSError:
            return
        if b"\x00" in raw[:1024]:
            return
        text = raw.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                matches.append("%s:%d: %s" % (rel, lineno, line[:240]))
                if len(matches) >= max_results:
                    truncated = True
                    return

    if target.is_file():
        _scan_file(target)
    else:
        for directory, dirnames, filenames in os.walk(target):
            dirnames.sort()
            kept = []
            for name in dirnames:
                if name in _IGNORED_SEARCH_DIRS:
                    continue
                full = Path(directory) / name
                if _sensitive(full, state):
                    continue
                kept.append(name)
            dirnames[:] = kept
            for name in sorted(filenames):
                _scan_file(Path(directory) / name)
                if truncated:
                    break
            if truncated:
                break
    return "ok", (matches, truncated)


def _search_code(store, snapshot, operation, policy, byte_budget=None):
    """Resolve `search_code`: fast ripgrep search with pure-Python fallback."""
    root = policy.get("read_root")
    if root is None:
        return "deny", "search_code requires a declared read_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    query = arguments.get("query")
    if type(query) is not str or not query:
        return "deny", "search_code needs a non-empty query string", 0
    rel_path = arguments.get("path", ".")
    if type(rel_path) is not str:
        return "deny", "search_code path must be a string", 0
    file_glob = arguments.get("glob")
    if file_glob is not None and (type(file_glob) is not str or not file_glob):
        return "deny", "search_code glob must be a non-empty string", 0
    literal = arguments.get("literal", False)
    case_sensitive = arguments.get("case_sensitive", True)
    max_results = arguments.get("max_results", 100)
    if type(literal) is not bool or type(case_sensitive) is not bool:
        return "deny", "search_code literal and case_sensitive must be booleans", 0
    if type(max_results) is not int or not 1 <= max_results <= SEARCH_MAX_RESULTS:
        return "deny", "search_code max_results must be an integer 1..%d" % SEARCH_MAX_RESULTS, 0

    base = Path(root).resolve()
    target = (base / rel_path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root", 0
    state = store.path.parent
    if _sensitive(target, state):
        return "deny", "path matches a sensitive-file rule", 0
    if not target.exists():
        return "error", "search path does not exist", 0

    matches = None
    truncated = False
    rg = shutil.which("rg")
    if rg:
        argv = [
            rg, "--no-heading", "--line-number", "--with-filename",
            "--color=never", "--max-filesize", "256K",
            "--glob", "!.git/**", "--glob", "!.build/**", "--glob", "!.swiftpm/**",
            "--glob", "!node_modules/**", "--glob", "!__pycache__/**", "--glob", "!.venv/**",
            "--glob", "!.env", "--glob", "!.env.*",
        ]
        if literal:
            argv.append("-F")
        if not case_sensitive:
            argv.append("-i")
        if file_glob:
            argv.extend(["--glob", file_glob])
        argv.extend(["--", query, str(target)])
        try:
            completed = subprocess.run(
                argv, cwd=str(base), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=15, check=False,
            )
            if completed.returncode in (0, 1):
                raw_lines = completed.stdout.decode("utf-8", errors="replace").splitlines()
                filtered = []
                for raw_line in raw_lines:
                    parts = raw_line.split(":", 2)
                    if len(parts) < 3:
                        continue
                    file_part, lineno_part, text_part = parts
                    full_match = (base / file_part).resolve()
                    if base != full_match and base not in full_match.parents:
                        continue
                    if _sensitive(full_match, state):
                        continue
                    rel_match = full_match.relative_to(base).as_posix()
                    filtered.append("%s:%s: %s" % (rel_match, lineno_part, text_part[:240]))
                    if len(filtered) >= max_results:
                        truncated = True
                        break
                matches = filtered
            elif completed.returncode == 2 and not literal:
                err_msg = completed.stderr.decode("utf-8", errors="replace").strip()
                if "regex" in err_msg.lower():
                    return "error", "invalid search regex: %s" % err_msg[:240], 0
        except (OSError, subprocess.TimeoutExpired):
            matches = None

    if matches is None:
        status, payload = _search_code_python(
            base, target, state,
            query=query, file_glob=file_glob, literal=literal,
            case_sensitive=case_sensitive, max_results=max_results,
        )
        if status != "ok":
            return status, payload, 0
        matches, truncated = payload

    text = "\n".join(matches) if matches else "(no matches)"
    if truncated:
        text += "\n[truncated at %d matches]" % max_results
    encoded = text.encode("utf-8")
    if len(encoded) > READ_CAP:
        text = encoded[:READ_CAP].decode("utf-8", errors="replace") + "\n[truncated output]"
        encoded = text.encode("utf-8")
    if byte_budget is not None and len(encoded) > byte_budget:
        return ("deny", "search output of %d bytes exceeds the read budget remainder (%d)"
                % (len(encoded), byte_budget), 0)
    return "ok", text, len(encoded)


def _glob_files(store, snapshot, operation, policy, byte_budget=None):
    """Resolve `glob_files`: sorted workspace paths matching a glob pattern."""
    root = policy.get("read_root")
    if root is None:
        return "deny", "glob_files requires a declared read_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    pattern = arguments.get("pattern")
    if type(pattern) is not str or not pattern:
        return "deny", "glob_files needs a non-empty pattern string", 0
    rel_path = arguments.get("path", ".")
    if type(rel_path) is not str:
        return "deny", "glob_files path must be a string", 0
    max_results = arguments.get("max_results", 200)
    if type(max_results) is not int or not 1 <= max_results <= LIST_CAP:
        return "deny", "glob_files max_results must be an integer 1..%d" % LIST_CAP, 0

    base = Path(root).resolve()
    target = (base / rel_path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root", 0
    state = store.path.parent
    if _sensitive(target, state):
        return "deny", "path matches a sensitive-file rule", 0
    if not target.is_dir():
        return "error", "the target is not a directory", 0

    hits = []
    truncated = False
    for directory, dirnames, filenames in os.walk(target):
        dirnames.sort()
        kept = []
        for name in dirnames:
            if name in _IGNORED_SEARCH_DIRS:
                continue
            full = Path(directory) / name
            if _sensitive(full, state):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in sorted(filenames):
            full = Path(directory) / name
            if _sensitive(full, state):
                continue
            rel_base = full.relative_to(base).as_posix()
            rel_target = full.relative_to(target).as_posix()
            if _glob_matches(rel_target, pattern) or _glob_matches(rel_base, pattern):
                hits.append(rel_base)
                if len(hits) >= max_results:
                    truncated = True
                    break
        if truncated:
            break

    hits.sort()
    text = "\n".join(hits) if hits else "(no matching files)"
    if truncated:
        text += "\n[truncated at %d files]" % max_results
    data = text.encode("utf-8")
    if byte_budget is not None and len(data) > byte_budget:
        return ("deny", "glob output of %d bytes exceeds the read budget remainder (%d)"
                % (len(data), byte_budget), 0)
    return "ok", text, len(data)


_OUTLINE_PATTERNS = (
    # Swift / Rust / Go / TS / JS / Java / Kotlin / C / C++ / Ruby declarations
    re.compile(
        r"^(\s*)(?:(?:public|private|internal|fileprivate|open|final|abstract|export|default|static|async|override|mutating|unsafe|pub(?:\([^)]*\))?)\s+)*"
        r"(class|struct|enum|protocol|extension|actor|interface|trait|impl|type|func|function|fn|def|module)\s+([^\n{;]{1,120})"
    ),
    re.compile(
        r"^(\s*)(?:export\s+)?(?:const|let|var)\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_][A-Za-z0-9_]*)\s*=>"
    ),
)


def _python_outline(source):
    tree = ast.parse(source)
    lines = []

    def _visit(nodes, indent=0):
        pad = "  " * indent
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                end = getattr(node, "end_lineno", node.lineno)
                bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
                suffix = "(%s)" % ", ".join(bases) if bases else ""
                lines.append("%sL%d-L%d: class %s%s" % (pad, node.lineno, end, node.name, suffix))
                _visit(node.body, indent + 1)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                end = getattr(node, "end_lineno", node.lineno)
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                args = [a.arg for a in node.args.args]
                if node.args.vararg:
                    args.append("*" + node.args.vararg.arg)
                if node.args.kwarg:
                    args.append("**" + node.args.kwarg.arg)
                lines.append("%sL%d-L%d: %s %s(%s)" % (pad, node.lineno, end, prefix, node.name, ", ".join(args)))

    _visit(tree.body)
    return lines


def _regex_outline(source):
    lines = []
    for lineno, raw in enumerate(source.splitlines(), 1):
        stripped = raw.rstrip()
        if not stripped or stripped.lstrip().startswith(("//", "#", "/*", "*")):
            continue
        for pat in _OUTLINE_PATTERNS:
            m = pat.match(stripped)
            if m:
                indent = "  " if len(m.group(1)) >= 2 else ""
                lines.append("%sL%d: %s" % (indent, lineno, stripped.strip()[:120]))
                break
    return lines


def _code_outline(store, snapshot, operation, policy, byte_budget=None):
    """Resolve `code_outline`: line-numbered symbol summary of a source file."""
    root = policy.get("read_root")
    if root is None:
        return "deny", "code_outline requires a declared read_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path = arguments.get("path")
    if type(path) is not str or not path:
        return "deny", "code_outline needs a path string", 0
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared read_root", 0
    if _sensitive(target, store.path.parent):
        return "deny", "path matches a sensitive-file rule", 0
    try:
        size = target.stat().st_size
    except OSError as exc:
        return "error", "outline failed: %s" % (exc.strerror or exc), 0
    if size > READ_CAP:
        return "error", "file exceeds the %d byte read cap" % READ_CAP, 0
    if byte_budget is not None and size > byte_budget:
        return ("deny", "file of %d bytes exceeds the read budget remainder (%d)"
                % (size, byte_budget), 0)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        return "error", "outline failed: %s" % (exc.strerror or exc), 0
    try:
        source = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "error", "file is not valid UTF-8", len(raw)

    symbols = None
    if target.suffix.lower() == ".py":
        try:
            symbols = _python_outline(source)
        except SyntaxError:
            symbols = None
    if symbols is None:
        symbols = _regex_outline(source)
    text = "\n".join(symbols) if symbols else "(no symbols found)"
    return "ok", text, len(raw)


def _run_mcp_tool(store, snapshot, operation, policy, mcp_pool=None):
    """Execute a declared `mcp__<server>__<tool>` operation via policy.mcp_servers."""
    servers = policy.get("mcp_servers") or {}
    if not servers:
        return "deny", "MCP tool requires declared policy.mcp_servers", 0
    tool_name = operation["tool_name"]
    tool_map = policy.get("mcp_tools") or {}
    if tool_name in tool_map:
        server_name = tool_map[tool_name]["server"]
        remote_tool = tool_map[tool_name]["tool"]
    else:
        parsed = mcp_client.parse_tool_name(tool_name)
        if parsed is None:
            return "deny", "malformed MCP tool name", 0
        server_name, remote_tool = parsed
    spec = servers.get(server_name)
    if spec is None:
        return "deny", "MCP server %s is not allowed by policy" % server_name, 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    if type(arguments) is not dict:
        return "deny", "MCP tool arguments must be an object", 0
    workspace = Path(policy["read_root"]).resolve() if policy.get("read_root") else None
    try:
        if mcp_pool is not None:
            ok, text = mcp_pool.call(server_name, spec, remote_tool, arguments)
        else:
            client = mcp_client.StdioMcpClient(server_name, spec, workspace=workspace)
            try:
                ok, text = client.call_tool(remote_tool, arguments)
            finally:
                client.close()
    except mcp_client.McpError as exc:
        return "error", str(exc), 0
    return ("ok" if ok else "error"), text, len(text.encode("utf-8"))


def _edit_file(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the edit_file proposal: replace one unique `old` with `new`.

    Same boundaries as write_file — write_root, sensitive rules, atomic
    rename, and the write-byte budget counts the full resulting file,
    since the atomic rewrite writes all of it. An `old` text that is not
    found, or that matches more than one place, is a recorded error the
    model can fix by widening or narrowing the match.
    """
    root = policy.get("write_root")
    if root is None:
        return "deny", "edit_file requires a declared write_root", 0
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    path = arguments.get("path")
    old, new = arguments.get("old"), arguments.get("new")
    if type(path) is not str or type(old) is not str or type(new) is not str:
        return "deny", "edit_file needs path, old and new strings", 0
    if not old:
        return "deny", "edit_file needs a nonempty old string", 0
    base = Path(root).resolve()
    target = (base / path).resolve()
    if base != target and base not in target.parents:
        return "deny", "path resolves outside the declared write_root", 0
    if _sensitive(target, store.path.parent):
        return "deny", "path matches a sensitive-file rule", 0
    if target.is_dir():
        return "error", "the target is a directory", 0
    try:
        data = target.read_bytes()
    except OSError as exc:
        return "error", "read failed: %s" % (exc.strerror or exc), 0
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "error", "file is not valid UTF-8", len(data)
    if text.count(old) != 1:
        count = text.count(old)
        if count == 0:
            return "error", "the old text was not found", 0
        return ("error", "the old text matches %d places; "
                "make it unique" % count, 0)
    encoded = text.replace(old, new, 1).encode("utf-8")
    if len(encoded) > WRITE_CAP:
        return "deny", "the resulting file exceeds the %d byte write cap" % WRITE_CAP, 0
    if byte_budget is not None and len(encoded) > byte_budget:
        return ("deny", "resulting file of %d bytes exceeds the write "
                "budget remainder (%d)" % (len(encoded), byte_budget), 0)
    temporary = target.with_name(target.name + ".maxcode-tmp")
    try:
        temporary.write_bytes(encoded)
        os.replace(temporary, target)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        return "error", "write failed: %s" % (exc.strerror or exc), len(encoded)
    return "ok", "edited %s (%d → %d bytes)" % (path, len(data), len(encoded)), len(encoded)


def _command_setup(store, snapshot, operation, policy, tool):
    """Shared fail-closed prologue for argv tools.

    Returns ("deny"/"error", reason) or ("ok", argv, cwd). argv must
    start with a declared allowed_commands prefix and run inside the
    declared command_root — no shell, ever.
    """
    allowed = policy.get("allowed_commands")
    if not allowed:
        return "deny", "%s needs a declared allowed_commands list" % tool
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    argv = arguments.get("argv")
    if (type(argv) is not list or not argv or len(argv) > 64
            or any(type(part) is not str or not part for part in argv)):
        return "deny", "%s needs a nonempty argv string list" % tool
    if not any(argv[:len(prefix)] == list(prefix) for prefix in allowed):
        return "deny", "command is outside allowed_commands"
    root = policy.get("command_root")
    if root is None:
        return "deny", "%s needs a declared command_root" % tool
    cwd = Path(root).resolve()
    if not cwd.is_dir():
        return "error", "the command_root directory does not exist"
    return "ok", argv, cwd


def _sandbox_command(store, policy, run_tmp, argv):
    """Wrap argv in the OS sandbox or return a denial reason."""
    writable = ([Path(policy["write_root"]).resolve()]
                if policy.get("write_root") else [])
    sandbox_policy = sandbox.policy_for(writable, run_tmp, store.path.parent)
    sandbox_policy = replace(sandbox_policy,
                             network=bool(policy.get("network")))
    return sandbox.wrap(argv, sandbox_policy,
                        {"PATH": os.defpath, "LANG": "C.UTF-8"})


def _run_command(store, snapshot, operation, policy, byte_budget=None):
    """Resolve the run_command proposal inside the OS sandbox.

    Commands never run unsandboxed: argv must start with a declared
    allowed_commands prefix, executes without a shell under a minimal
    environment, writes only inside write_root/run_tmp, hides state,
    credential and common secret paths, and gets no network unless the
    pinned policy says so. Output is captured bounded; a timeout kills
    the wrapped session.
    """
    setup = _command_setup(store, snapshot, operation, policy, "run_command")
    if setup[0] != "ok":
        return setup[0], setup[1], 0
    _, argv, cwd = setup
    timeout = policy.get("command_timeout_seconds", 30)
    run_tmp = Path(tempfile.mkdtemp(prefix="maxcode-command-"))
    try:
        try:
            command, environment = _sandbox_command(
                store, policy, run_tmp, argv)
        except (sandbox.SandboxUnavailable, RuntimeError) as exc:
            return "deny", "no working sandbox for this command: %s" % exc, 0
        try:
            completed = subprocess.run(
                command, cwd=str(cwd), env=environment,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return "error", "command timed out after %d seconds" % timeout, 0
        data = completed.stdout
        text = data[:COMMAND_CAP].decode("utf-8", errors="replace")
        if len(data) > COMMAND_CAP:
            text += "\n[truncated %d bytes]" % (len(data) - COMMAND_CAP)
        output = "exit %d\n%s" % (completed.returncode, text)
        return ("ok" if completed.returncode == 0 else "error",
                output, len(data))
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)


def _close_input(entry):
    """Close the child's input side once; safe on an already-dead child."""
    if entry.get("input_closed"):
        return
    entry["input_closed"] = True
    try:
        if entry.get("master") is not None:
            os.close(entry["master"])
            entry["master"] = None
        else:
            stdin = entry.get("stdin")
            if stdin is not None:
                stdin.close()
    except OSError:
        pass


def _drain_master(entry):
    """Pull pending PTY bytes into the append-only log; EIO means the
    slave side is gone (child exited or hung up) — a clean EOF."""
    master = entry.get("master")
    if master is None:
        return
    while True:
        try:
            data = os.read(master, COMMAND_CAP)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno == errno.EIO:
                return
            raise
        if not data:
            return
        with entry["file"].open("ab") as stream:
            stream.write(data)


def _kill_entry(entry):
    """SIGTERM, then SIGKILL after a short grace, then reap."""
    proc = entry["popen"]
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
    _drain_master(entry)
    _close_input(entry)


def reap_processes(processes):
    """Kill and reap every live child — the driver's exit duty."""
    for entry in processes["by_handle"].values():
        _kill_entry(entry)
    processes["by_handle"].clear()


def _process_entry(processes, arguments):
    handle = arguments.get("handle")
    if handle is None:
        live = list(processes["by_handle"].items())
        if len(live) != 1:
            return None, ("error" if live else "deny"), (
                "handle required — %d live processes" % len(live)
                if live else "no live processes")
        return live[0][1], None, None
    if type(handle) is not str or not handle:
        return None, "deny", "needs a process handle string"
    entry = processes["by_handle"].get(handle)
    if entry is None:
        return None, "error", ("no live process %s — it exited, was "
                               "stopped, or the attempt that owned it "
                               "ended" % handle)
    return entry, None, None


def _read_output(entry):
    """Unread bytes since the last poll, capped; the file is append-only."""
    try:
        data = entry["file"].read_bytes()[entry["offset"]:]
    except OSError:
        return ""
    entry["offset"] += len(data)
    text = data[:COMMAND_CAP].decode("utf-8", errors="replace")
    if len(data) > COMMAND_CAP:
        text += "\n[truncated %d bytes]" % (len(data) - COMMAND_CAP)
    return text


def _open_slave():
    """A raw-mode PTY slave with interrupt enabled — the same termios
    profile the diagnostic terminal broker pins: ISIG on (VINTR=^C),
    VQUIT/VSUSP disabled, 24x80, inherited by all three standard fds."""
    master, slave = os.openpty()
    tty.setraw(slave, termios.TCSANOW)
    attributes = termios.tcgetattr(slave)
    attributes[3] |= termios.ISIG
    attributes[6][termios.VINTR] = b"\x03"
    disabled = bytes([os.fpathconf(slave, "PC_VDISABLE")])
    attributes[6][termios.VQUIT] = disabled
    attributes[6][termios.VSUSP] = disabled
    termios.tcsetattr(slave, termios.TCSANOW, attributes)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    os.set_blocking(master, False)
    return master, slave


def _start_process(store, snapshot, operation, policy, processes):
    """Spawn a sandboxed child that outlives its own operation.

    The registry belongs to the run attempt: the driver kills whatever
    remains on any exit, a lost attempt takes its children honestly,
    and command_timeout_seconds caps each child's lifetime so nothing
    runs forever. stdin is a writable pipe — or, with `"pty": true`,
    a raw-mode pseudo-terminal — so write_process can feed input.
    """
    setup = _command_setup(store, snapshot, operation, policy, "start_process")
    if setup[0] != "ok":
        return setup[0], setup[1], 0
    _, argv, cwd = setup
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    use_pty = arguments.get("pty", False)
    if type(use_pty) is not bool:
        return "deny", "start_process pty must be a boolean", 0
    handle = "proc-" + operation["operation_id"]
    lifetime = policy.get("command_timeout_seconds", 300)
    output_path = processes["dir"] / (handle + ".log")
    try:
        command, environment = _sandbox_command(
            store, policy, processes["dir"], argv)
    except (sandbox.SandboxUnavailable, RuntimeError) as exc:
        return "deny", "no working sandbox for this process: %s" % exc, 0
    master = None
    popen = None
    try:
        if use_pty:
            master, slave = _open_slave()
            popen = subprocess.Popen(
                command, cwd=str(cwd), env=environment,
                stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True, close_fds=True)
            os.close(slave)
            output_path.touch()
        else:
            stream = output_path.open("wb")
            popen = subprocess.Popen(command, cwd=str(cwd), env=environment,
                                     stdin=subprocess.PIPE, stdout=stream,
                                     stderr=subprocess.STDOUT)
            stream.close()
            if popen.stdin is not None:
                os.set_blocking(popen.stdin.fileno(), False)
    except OSError as exc:
        if master is not None:
            os.close(master)
        if popen is not None:
            popen.kill()
        return "error", "process launch failed: %s" % exc, 0
    processes["by_handle"][handle] = {
        "popen": popen, "file": output_path, "offset": 0, "handle": handle,
        "argv": list(argv), "deadline": time.monotonic() + lifetime,
        "master": master, "stdin": popen.stdin, "input_closed": False}
    return ("ok", "started %s (pid %d, %slifetime %ds)"
            % (handle, popen.pid, "pty, " if use_pty else "", lifetime), 0)


def _poll_process(store, snapshot, operation, policy, processes):
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    entry, kind, reason = _process_entry(processes, arguments)
    if entry is None:
        return kind, reason, 0
    code = entry["popen"].poll()
    stopped = ""
    if code is None and time.monotonic() >= entry["deadline"]:
        _kill_entry(entry)
        code = entry["popen"].poll()
        stopped = "lifetime exceeded; killed\n"
    _drain_master(entry)
    output = _read_output(entry)
    if code is None:
        return "ok", "running (pid %d)\n%s" % (
            entry["popen"].pid, output or "(no new output)"), 0
    _close_input(entry)
    return ("ok" if code == 0 else "error",
            "%sexit %d\n%s" % (stopped, code, output or "(no output)"), 0)


def _stop_process(store, snapshot, operation, policy, processes):
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    entry, kind, reason = _process_entry(processes, arguments)
    if entry is None:
        return kind, reason, 0
    if entry["popen"].poll() is None:
        _kill_entry(entry)
    else:
        _drain_master(entry)
        _close_input(entry)
    code = entry["popen"].poll()
    output = _read_output(entry)
    return "ok", "stopped %s (exit %s)\n%s" % (
        entry["handle"], code, output or "(no output)"), 0


def _write_process(store, snapshot, operation, policy, processes):
    """Feed bounded input to a live child.

    `data` is UTF-8 text, capped at INPUT_CAP bytes per call; `eof`
    closes a pipe child's stdin (a pty has no half-close, so eof on a
    pty child is denied — the program's own end-of-input bytes apply).
    Writes are nonblocking: a full buffer is a recorded error, never a
    hung gate. Input to a dead child is a recorded error, not a retry.
    """
    arguments = json.loads(store.get_artifact(
        snapshot["session_id"], operation["arguments_ref"]))
    data = arguments.get("data", "")
    if type(data) is not str:
        return "deny", "write_process data must be a string", 0
    payload = data.encode("utf-8")
    if len(payload) > INPUT_CAP:
        return "deny", ("input exceeds the %d byte call cap"
                        % INPUT_CAP), 0
    eof = arguments.get("eof", False)
    if type(eof) is not bool:
        return "deny", "write_process eof must be a boolean", 0
    entry, kind, reason = _process_entry(processes, arguments)
    if entry is None:
        return kind, reason, 0
    if entry["input_closed"]:
        return "error", "input is already closed", 0
    if entry["popen"].poll() is not None:
        return "error", "process exited", 0
    if entry.get("master") is not None and eof:
        return "deny", ("a pty has no half-close; send the program's "
                        "own end-of-input bytes"), 0
    fd = entry.get("master")
    if fd is None:
        stdin = entry.get("stdin")
        if stdin is None:
            return "error", "process input was never piped", 0
        fd = stdin.fileno()
    written = 0
    if payload:
        try:
            written = os.write(fd, payload)
        except BlockingIOError:
            return "error", "input buffer is full; try again later", 0
        except OSError as exc:
            return "error", "input write failed: %s" % exc, 0
    if eof:
        _close_input(entry)
    _drain_master(entry)
    return "ok", "wrote %d bytes%s" % (
        written, "; input closed" if eof else ""), len(payload)


_PROCESS_TOOLS = {"start_process": _start_process,
                  "poll_process": _poll_process,
                  "stop_process": _stop_process,
                  "write_process": _write_process}


# Names and suffixes file tools never touch, wherever a root points: common
# credential files, private keys and env files stay denied even inside a
# broad declared root. The state and config directories are refused too.
_SENSITIVE_NAMES = frozenset((
    ".netrc", ".pgpass", ".git-credentials", ".npmrc", ".pypirc",
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _sensitive(path, state_directory):
    name = path.name
    if name in _SENSITIVE_NAMES or name == ".env" or name.startswith(".env."):
        return True
    if name.endswith(_SENSITIVE_SUFFIXES):
        return True
    for root in (state_directory, _config_root()):
        if root is not None:
            try:
                path.relative_to(root)
            except ValueError:
                continue
            # Owned worktrees live under <state>/workspaces by design: the
            # rule protects state records, not the declared work area.
            if root == state_directory:
                try:
                    path.relative_to(root / "workspaces")
                    continue
                except ValueError:
                    pass
            return True
    return False


def _config_root():
    try:
        return Path(os.path.realpath(sandbox.config_directory()))
    except (RuntimeError, OSError):
        return None


_BYTE_BUDGETS = {"read_file": "max_read_bytes", "list_files": "max_read_bytes",
                 "search_code": "max_read_bytes", "glob_files": "max_read_bytes",
                 "code_outline": "max_read_bytes",
                 "write_file": "max_write_bytes",
                 "edit_file": "max_write_bytes"}


def _tree_bytes(root):
    """Allocated bytes under `root`, du-style: st_blocks for every entry."""
    total = 0
    for directory, dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                total += os.lstat(Path(directory) / name).st_blocks * 512
            except OSError:
                continue
        for name in dirnames:
            try:
                total += os.lstat(Path(directory) / name).st_blocks * 512
            except OSError:
                continue
    return total


def _disk_roots(policy):
    """The persistent writable roots a max_disk_bytes budget measures."""
    root = policy.get("write_root")
    return [Path(root).resolve()] if type(root) is str else []


def disk_exceeded(store, session_id):
    """Whether the session's max_disk_bytes bound is breached right now.

    The bound measures real usage of the declared write_root — command and
    process writes are covered, not just file-tool accounting. It is a
    reactive bound checked between dispatches and at turn boundaries: a
    write can overshoot until the next check.
    """
    snapshot = store.get(session_id)
    budget = _descriptor(store, snapshot, "budget_ref") or {}
    cap = budget.get("max_disk_bytes")
    if cap is None:
        return False
    policy = _descriptor(store, snapshot, "policy_ref") or {}
    return sum(_tree_bytes(root) for root in _disk_roots(policy)) > cap


def _remainder(store, snapshot, budget, tool_name):
    """Unconsumed bytes for a tool's budget, derived from committed results."""
    ceiling = budget.get(_BYTE_BUDGETS[tool_name])
    if ceiling is None:
        return None
    used = 0
    for op in snapshot["metadata"]["operations"]:
        if op["tool_name"] != tool_name or op["result_ref"] is None:
            continue
        used += json.loads(store.get_artifact(
            snapshot["session_id"], op["result_ref"])).get("bytes", 0)
    return max(0, ceiling - used)


def _budget_denial(store, snapshot, operation, budget):
    """Durable budget check: only committed dispatches and results consume."""
    if not budget:
        return None
    maximum = budget.get("max_operations")
    if maximum is not None:
        used = sum(1 for op in snapshot["metadata"]["operations"]
                   if op["dispatch_record_ref"] is not None)
        if used >= maximum:
            return "operation budget exhausted (%d of %d used)" % (used, maximum)
    if operation["tool_name"] in _BYTE_BUDGETS:
        if _remainder(store, snapshot, budget, operation["tool_name"]) == 0:
            return "%s budget exhausted" % operation["tool_name"].split("_")[0]
    return None


def _await_approval(store, snapshot, operation):
    """Park a proposal at awaiting_approval with its approval record."""
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    approval_id = "approval-" + operation["operation_id"]
    metadata["approval_refs"] = snapshot["metadata"]["approval_refs"] + [
        {"id": approval_id, "version": 1}]
    metadata["operations"] = [
        dict(op, state="awaiting_approval", approval_ref=approval_id)
        if op["operation_id"] == operation["operation_id"] else op
        for op in snapshot["metadata"]["operations"]]
    document["metadata"] = metadata
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key="approve-%s" % operation["operation_id"])
    return receipt.snapshot


def _authorize(store, snapshot, operation):
    """Record a granted approval: awaiting_approval → authorized."""
    document = dict(snapshot)
    document["state_version"] = snapshot["state_version"] + 1
    metadata = dict(snapshot["metadata"])
    metadata["operations"] = [
        dict(op, state="authorized")
        if op["operation_id"] == operation["operation_id"] else op
        for op in snapshot["metadata"]["operations"]]
    document["metadata"] = metadata
    receipt = store.commit(document, expected_version=snapshot["state_version"],
                           expected_epoch=snapshot["model_epoch"],
                           idempotency_key="grant-%s" % operation["operation_id"])
    return receipt.snapshot


def _resolve(store, snapshot, operation, declared, requires_approval, policy,
             budget, *, approved=False, processes=None, mcp_pool=None):
    """Decide one proposal before any commit.

    Returns ("awaiting",), ("denied", reason), or ("dispatched", succeeded,
    text, bytes) — the read happens here so the repetition decision sees the
    true outcome before the result is recorded. `approved` skips the approval
    check: a granted decision was already the policy check. Every refusal
    resolves before authorization, so a denied op is never left authorized.
    """
    name = operation["tool_name"]
    if name not in declared:
        return "denied", "undeclared tool"
    is_mcp = name.startswith("mcp__")
    if not is_mcp and name not in EXECUTABLE:
        return "denied", "no executor for this tool"
    denial = _budget_denial(store, snapshot, operation, budget)
    if denial is not None:
        return "denied", denial
    if not approved and name in requires_approval:
        return "awaiting",
    remainder = (_remainder(store, snapshot, budget, name)
                 if name in _BYTE_BUDGETS else None)
    if is_mcp:
        status, text, nbytes = _run_mcp_tool(
            store, snapshot, operation, policy, mcp_pool=mcp_pool)
    elif name in _PROCESS_TOOLS:
        if processes is None:
            return "denied", "process tools need a run-owned registry"
        status, text, nbytes = _PROCESS_TOOLS[name](
            store, snapshot, operation, policy, processes)
    else:
        execute = {"read_file": _read_file, "write_file": _write_file,
                   "edit_file": _edit_file, "run_command": _run_command,
                   "list_files": _list_files, "search_code": _search_code,
                   "glob_files": _glob_files, "code_outline": _code_outline,
                   "update_plan": _update_plan}[name]
        status, text, nbytes = execute(store, snapshot, operation, policy,
                                       byte_budget=remainder)
    if status == "deny":
        return "denied", text
    return "dispatched", status == "ok", text, nbytes


def _expired(policy, source, now):
    """True when a granted decision is older than approval_expiry_seconds.

    Fail closed: with an expiry configured, a decision whose timestamp is
    missing or unparseable cannot prove freshness and counts as expired.
    """
    expiry = policy.get("approval_expiry_seconds")
    if expiry is None:
        return False
    decided_at = source.get("decided_at")
    if type(decided_at) is not str:
        return True
    try:
        decided = datetime.strptime(decided_at, "%Y-%m-%dT%H:%M:%S.%fZ")
        decided = decided.replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    return now - decided > timedelta(seconds=expiry)


def gate_and_dispatch(store, session_id, *, run_id, decisions=None,
                      cancelled=None, notice_after=NOTICE_AFTER,
                      stop_after_failures=STOP_AFTER_FAILURES, now=None,
                      processes=None, mcp_pool=None):
    """Decide every proposed operation and execute the authorized ones.

    `decisions` maps approval_id → {"decision", "reason"} or is a callable
    returning that map — a granted proposal re-reads it right before
    authorizing so a revoke that lands first wins. Granted proposals
    authorize and dispatch; denied/revoked ones fail as recorded denials.
    A grant is only fresh authority: with `approval_expiry_seconds` in
    policy, a decision older than the bound (or whose timestamp cannot
    be verified) fails closed as an "approval expired" denial.
    `cancelled` is re-read between queue commits: a stop that lands
    mid-batch leaves untouched proposals proposed and reports
    `cancelled`, so no work continues after the durable stop.
    Returns {"executed": [ids], "pending_approval": [ids],
             "stopped": reason|None, "cancelled": bool}.
    """

    def fetch():
        return decisions() if callable(decisions) else (decisions or {})

    snapshot = store.get(session_id)
    decided = fetch()
    queue = [(op, None) for op in snapshot["metadata"]["operations"]
             if op["state"] == "proposed"]
    queue += [(op, decided[op["approval_ref"]])
              for op in snapshot["metadata"]["operations"]
              if op["state"] == "awaiting_approval" and op["approval_ref"] in decided]
    if not queue:
        return {"executed": [],
                "pending_approval": [op["operation_id"]
                                     for op in snapshot["metadata"]["operations"]
                                     if op["state"] == "awaiting_approval"],
                "stopped": None, "cancelled": False}
    policy = _descriptor(store, snapshot, "policy_ref") or {}
    budget = _descriptor(store, snapshot, "budget_ref") or {}
    declared = _descriptor(store, snapshot, "tool_registry_ref") or []
    declared_names = {tool["name"] for tool in declared}
    requires_approval = set(policy.get("requires_approval") or ())
    disk_cap = budget.get("max_disk_bytes")
    disk_roots = _disk_roots(policy) if disk_cap is not None else []
    history = _history(store, snapshot)
    executed, stopped, cancel_hit = [], None, False
    for operation, source in queue:
        if cancelled is not None and cancelled():
            cancel_hit = True
            break
        if disk_roots and sum(_tree_bytes(root) for root in disk_roots) > disk_cap:
            # A measured capacity bound: any earlier dispatch (a command's
            # subprocess writes included) can have crossed it.
            stopped = "disk_limit_exceeded"
            break
        call_id = _call_id(store, snapshot, operation["operation_id"])
        if source is None:
            resolved = _resolve(store, snapshot, operation, declared_names,
                                requires_approval, policy, budget,
                                processes=processes, mcp_pool=mcp_pool)
        elif source["decision"] in ("denied", "revoked"):
            label = "approval denied" if source["decision"] == "denied" else "approval revoked"
            reason = source.get("reason")
            resolved = ("denied", label + (": " + reason if reason else ""))
        else:
            # Re-read right before authorizing: a revocation that lands
            # first wins; one after dispatch cannot promise reversal.
            latest = fetch().get(operation["approval_ref"]) or source
            if latest["decision"] == "revoked":
                reason = latest.get("reason")
                resolved = ("denied", "approval revoked" + (": " + reason if reason else ""))
            elif _expired(policy, latest, now or datetime.now(timezone.utc)):
                resolved = ("denied", "approval expired")
            else:
                # Resolve before authorizing so a refusal never orphans an
                # authorized op; the grant decision already predates the read.
                resolved = _resolve(store, snapshot, operation, declared_names,
                                    requires_approval, policy, budget,
                                    approved=True, processes=processes,
                                    mcp_pool=mcp_pool)
                if resolved[0] == "dispatched":
                    snapshot = _authorize(store, snapshot, operation)
        decision_kind, *detail = resolved
        if decision_kind == "denied":
            outcome = "denied"
        elif decision_kind == "awaiting":
            outcome = "unknown"
        else:
            outcome = "succeeded" if detail[0] else "failed"
        history.append({"tool": operation["tool_name"],
                        "arguments_sha256": hashlib.sha256(store.get_artifact(
                            session_id, operation["arguments_ref"])).hexdigest(),
                        "outcome": outcome})
        decision = repetition_decision(history, notice_after, stop_after_failures)
        notice = (repetition_notice(operation["tool_name"], decision)
                  if decision["action"] == "notice" else None)
        if decision_kind == "awaiting":
            snapshot = _await_approval(store, snapshot, operation)
            continue
        if decision_kind == "denied":
            session_inference.record_denial(
                store, session_id, operation["operation_id"], call_id=call_id,
                reason=detail[0], notice=notice, decision_ref="policy-gate")
        else:
            blocks = ([{"type": "text", "text": notice}] if notice else []) + [
                {"type": "text", "text": detail[1]}]
            session_inference.record_tool_result(
                store, session_id, operation["operation_id"],
                succeeded=detail[0], blocks=blocks, call_id=call_id,
                dispatch_record_ref="dispatch-" + run_id,
                extra={"bytes": detail[2]})
            if detail[0]:
                executed.append(operation["operation_id"])
        if decision["action"] == "stop":
            stopped = decision["reason"]
            break
        snapshot = store.get(session_id)
    snapshot = store.get(session_id)
    return {"executed": executed,
            "pending_approval": [op["operation_id"]
                                 for op in snapshot["metadata"]["operations"]
                                 if op["state"] == "awaiting_approval"],
            "stopped": stopped, "cancelled": cancel_hit}
