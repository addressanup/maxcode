"""Durable diagnostic runs and task-control events in the session database.

The fixture slice permits one run per task. An optional service dispatches its
durable queue; supervisor claims enforce configured run capacity atomically.
Only the supervisor holding the corresponding OS lock may use owner methods.
"""

import base64
import getpass
import hashlib
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from harness_state import (Artifact, Conflict, IdempotencyConflict, IncompatibleStore, IntegrityError,
                           InvalidSnapshot, NotFound, SessionStore)
from harness_state.store import APPLICATION_ID, DATABASE_VERSION
from harness_state.validation import canonical_json
from .git_workspace import _path_within, workspace_request as normalize_workspace_request
from .resource_limits import ResourceLimitUnavailable, require_limits
from .sandbox import require_sandbox
from .session_projection import project_checkpoint, validate_checkpoint_event
from .terminal_state import Terminals, new_terminal, settle_terminal, terminal_config

ACTIVE = frozenset(("starting", "running", "stopping"))
TERMINAL = frozenset(("finished", "failed", "cancelled", "interrupted"))
PROCESS_FINAL = frozenset(("exited", "not_started", "unknown"))
RUNTIME_FORMAT = 14
SESSION_COLUMN = "session_id TEXT REFERENCES sessions(session_id) DEFERRABLE INITIALLY DEFERRED"
SESSION_DDL = (
    "CREATE UNIQUE INDEX runtime_session_identity ON runtime_tasks (session_id)",
    """CREATE TABLE runtime_session_events (
        task_id TEXT NOT NULL, sequence INTEGER NOT NULL,
        session_id TEXT NOT NULL, state_version INTEGER NOT NULL,
        PRIMARY KEY (task_id, sequence),
        UNIQUE (session_id, state_version),
        FOREIGN KEY (task_id, sequence) REFERENCES runtime_events(task_id, sequence),
        FOREIGN KEY (session_id, state_version) REFERENCES snapshots(session_id, state_version)
    )""",
)
QUEUE_DDL = (
    """CREATE TABLE runtime_queue (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        max_active INTEGER CHECK (max_active BETWEEN 1 AND 32),
        config_version INTEGER NOT NULL
    )""",
    "INSERT INTO runtime_queue VALUES (1, NULL, 0)",
    "CREATE INDEX runtime_queue_order ON runtime_tasks (state, created_at, task_id)",
)
DDL = (
    "CREATE TABLE runtime_format (version INTEGER NOT NULL)",
    "INSERT INTO runtime_format VALUES (14)",
    """CREATE TABLE runtime_tasks (
        task_id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE,
        launch_id TEXT NOT NULL UNIQUE, config TEXT NOT NULL,
        state TEXT NOT NULL, version INTEGER NOT NULL, sequence INTEGER NOT NULL,
        owner TEXT, supervisor_pid INTEGER, process_pid INTEGER, exit_code INTEGER,
        reason TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        output BLOB NOT NULL DEFAULT X'', output_total INTEGER NOT NULL DEFAULT 0,
        workspace TEXT, owner_generation INTEGER NOT NULL DEFAULT 0,
        process_tracking TEXT NOT NULL DEFAULT 'direct_children',
        process_resources TEXT NOT NULL DEFAULT '[]',
        execution_scope TEXT NOT NULL DEFAULT '{"mode":"direct_child","state":"untracked","reason_code":null}',
        %s, terminal TEXT, resource_limits TEXT, sandbox TEXT,
        candidate TEXT, acceptance TEXT, purged TEXT
    )""" % SESSION_COLUMN,
    """CREATE TABLE runtime_events (
        task_id TEXT NOT NULL REFERENCES runtime_tasks(task_id),
        sequence INTEGER NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY (task_id, sequence)
    )""",
    """CREATE TABLE runtime_requests (
        key TEXT PRIMARY KEY, digest TEXT NOT NULL, receipt TEXT NOT NULL
    )""",
) + QUEUE_DDL + SESSION_DDL


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _id(prefix):
    return prefix + "-" + uuid.uuid4().hex


def _integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise InvalidSnapshot("%s must be an integer from %s to %s" % (label, low, high))


def fixture_config(steps=10, interval_ms=100, output_limit=65536):
    _integer(steps, 1, 1000, "Steps")
    _integer(interval_ms, 1, 1000, "Interval milliseconds")
    _integer(output_limit, 1, 1048576, "Output limit bytes")
    if steps * interval_ms > 60000:
        raise InvalidSnapshot("The diagnostic fixture is limited to 60 seconds")
    return {"fixture": "counter", "steps": steps, "interval_ms": interval_ms,
            "output_limit": output_limit}


def xcode_config(output_limit=65536):
    """The Xcode toolchain check has no tunables beyond bounded output."""
    _integer(output_limit, 1, 1048576, "Output limit bytes")
    return {"fixture": "xcode", "output_limit": output_limit}


CLAUDE_KEYS = {"fixture", "task", "binary", "timeout_seconds",
               "output_limit", "contract"}
EXTERNAL_OPTIONAL_KEYS = {"model", "task_description"}
MAX_TASK_CHARS = 16384


def _validate_task_description(config):
    if "task_description" in config:
        description = config["task_description"]
        if type(description) is not str or not 1 <= len(description) <= MAX_TASK_CHARS:
            raise InvalidSnapshot("Task descriptions are 1–16384 characters")


def _contract(contract):
    """Validate a completion contract (declared check argv lists)."""
    if contract is None:
        return None
    if type(contract) is not dict or set(contract) != {"checks"}:
        raise InvalidSnapshot("A contract declares a checks list")
    checks = contract["checks"]
    if type(checks) is not list or not 1 <= len(checks) <= 16:
        # Q1: an empty check set must not yield a passed result.
        raise InvalidSnapshot("contract.checks declares 1-16 checks")
    for index, check in enumerate(checks):
        if (type(check) is not dict
                or not {"id", "argv"} <= set(check) <= {"id", "argv", "timeout_seconds"}
                or type(check["id"]) is not str or not 1 <= len(check["id"]) <= 64
                or type(check["argv"]) is not list or not 1 <= len(check["argv"]) <= 32
                or any(type(part) is not str or not part for part in check["argv"])):
            raise InvalidSnapshot("contract.checks[%d] needs an id and an argv list" % index)
        if "timeout_seconds" in check:
            _integer(check["timeout_seconds"], 1, 3600,
                     "contract.checks[%d].timeout_seconds" % index)
    if len({check["id"] for check in checks}) != len(checks):
        raise InvalidSnapshot("contract.checks ids must be unique")
    return contract


def _external_config(config, fixture):
    """Validate an external CLI adapter run request.

    The launch mode and structured result wire are pinned by each adapter; the
    task carries only the prompt text, an optional explicit binary path,
    a lifetime cap, an output bound and an optional completion contract
    a workspace-bound run verifies against.
    """
    if (type(config) is not dict
            or not CLAUDE_KEYS <= set(config) <= (
                CLAUDE_KEYS | EXTERNAL_OPTIONAL_KEYS | ({"stream"} if fixture == "claude" else set()))
            or config["fixture"] != fixture):
        raise InvalidSnapshot("Expected a %s fixture configuration" % fixture)
    if (type(config["task"]) is not str or not 1 <= len(config["task"]) <= MAX_TASK_CHARS
            or "\0" in config["task"]):
        raise InvalidSnapshot("External-agent tasks are 1–16384 characters without NUL bytes")
    _validate_task_description(config)
    if config["binary"] is not None and (type(config["binary"]) is not str or "\0" in config["binary"]):
        raise InvalidSnapshot("The external-agent binary path must be a string without NUL bytes")
    if "model" in config and config["model"] is not None:
        if (type(config["model"]) is not str
                or not 1 <= len(config["model"]) <= 128
                or any(ch.isspace() or ch == "\0" for ch in config["model"])):
            raise InvalidSnapshot("External-agent model must be a non-empty string without whitespace or NUL bytes")
    if "stream" in config and type(config["stream"]) is not bool:
        raise InvalidSnapshot("External-agent stream option must be a boolean")
    _integer(config["timeout_seconds"], 1, 3600, "Timeout seconds")
    _integer(config["output_limit"], 1, 1048576, "Output limit bytes")
    return dict(config, contract=_contract(config["contract"]))


def claude_config(config):
    return _external_config(config, "claude")


def codex_config(config):
    return _external_config(config, "codex")


AGENT_KEYS = {"fixture", "model", "credential", "task", "instructions",
              "contract", "tools", "policy", "max_steps", "output_limit",
              "guidance", "context"}


def agent_config(config, workspace=False):
    """Validate an agent run request; the supervisor drives it with no child process.

    A workspace-bound run owns a prepared worktree: declared policy roots
    must be relative paths resolved inside it (an absolute root cannot
    name a path decided at preparation time), with no `..` escapes.
    """
    if (type(config) is not dict
            or not AGENT_KEYS <= set(config) <= (AGENT_KEYS | {"task_description", "conversation_context"})
            or config["fixture"] != "agent"):
        raise InvalidSnapshot("Expected an agent fixture configuration")
    from .providers import profile as model_profile
    try:
        model_profile(config["model"])
    except NotFound:
        raise InvalidSnapshot("Agent runs pin an evaluated model profile")
    if (type(config["credential"]) is not str
            or not config["credential"].startswith("cred-")):
        raise InvalidSnapshot("Agent runs need a cred-… credential profile")
    if type(config["task"]) is not str or not 1 <= len(config["task"]) <= MAX_TASK_CHARS:
        raise InvalidSnapshot("Agent tasks are 1–16384 characters")
    _validate_task_description(config)
    if "conversation_context" in config and (
        type(config["conversation_context"]) is not str
        or not 1 <= len(config["conversation_context"]) <= 4096
    ):
        raise InvalidSnapshot("Conversation context is 1–4096 characters")
    instructions = config["instructions"]
    if type(instructions) is not list or not 1 <= len(instructions) <= 32:
        raise InvalidSnapshot("Agent sessions need 1–32 instruction records")
    for index, record in enumerate(instructions):
        if (type(record) is not dict or set(record) != {"authority", "text"}
                or record["authority"] not in ("system", "developer")
                or type(record["text"]) is not str
                or not 1 <= len(record["text"]) <= 65536):
            raise InvalidSnapshot("Instruction %d needs system/developer authority and text" % (index + 1))
    tools = config["tools"]
    if tools is not None:
        if type(tools) is not list or len(tools) > 64:
            raise InvalidSnapshot("Agent sessions declare at most 64 tools")
        for index, tool in enumerate(tools):
            if (type(tool) is not dict or set(tool) != {"name", "description", "parameters"}
                    or type(tool["name"]) is not str or not tool["name"]
                    or type(tool["description"]) is not str
                    or type(tool["parameters"]) is not dict):
                raise InvalidSnapshot("Tool %d needs name, description and a parameters object" % (index + 1))
    policy = config["policy"]
    if type(policy) is not dict or set(policy) - {
            "read_root", "write_root", "command_root", "requires_approval",
            "budget", "allowed_commands", "command_timeout_seconds", "network",
            "approval_expiry_seconds", "mcp_servers", "mcp_tools"}:
        raise InvalidSnapshot(
            "Agent policy may set roots, requires_approval, budget, command and MCP rules")
    for key in ("read_root", "write_root", "command_root"):
        if key in policy:
            root = policy[key]
            if workspace:
                parts = PurePosixPath(root).parts if type(root) is str else ()
                if (type(root) is not str or not parts or root.startswith("/")
                        or len(root) > 4096 or ".." in parts):
                    raise InvalidSnapshot(
                        "policy.%s must be a relative path inside the workspace" % key)
            elif (type(root) is not str or not root.startswith("/")
                  or len(root) > 4096):
                raise InvalidSnapshot("policy.%s must be an absolute path" % key)
    if "requires_approval" in policy:
        approvals = policy["requires_approval"]
        if (type(approvals) is not list or len(approvals) > 64
                or any(type(name) is not str or not name for name in approvals)):
            raise InvalidSnapshot("policy.requires_approval lists tool names")
    if "budget" in policy:
        budget = policy["budget"]
        if type(budget) is not dict or set(budget) - {"max_operations", "max_read_bytes",
                                                     "max_write_bytes", "max_tokens",
                                                     "max_seconds", "max_disk_bytes"}:
            raise InvalidSnapshot("policy.budget may set max_operations, "
                                  "max_read_bytes, max_write_bytes, max_tokens, "
                                  "max_seconds and max_disk_bytes")
        if "max_operations" in budget:
            _integer(budget["max_operations"], 1, 2**15, "policy.budget.max_operations")
        if "max_seconds" in budget:
            _integer(budget["max_seconds"], 1, 86400, "policy.budget.max_seconds")
        for key in ("max_read_bytes", "max_write_bytes", "max_tokens", "max_disk_bytes"):
            if key in budget:
                _integer(budget[key], 1, 2**53, "policy.budget." + key)
        if "max_disk_bytes" in budget and not workspace and "write_root" not in policy:
            # A measured disk bound needs a writable surface to bound; a bound
            # workspace supplies one even without a declared write_root.
            raise InvalidSnapshot(
                "policy.budget.max_disk_bytes needs a declared write_root")
    if "allowed_commands" in policy:
        commands = policy["allowed_commands"]
        if (type(commands) is not list or len(commands) > 64 or
                any(type(prefix) is not list or not 1 <= len(prefix) <= 32 or
                    any(type(part) is not str or not part for part in prefix)
                    for prefix in commands)):
            raise InvalidSnapshot("policy.allowed_commands lists argv prefixes")
    if "command_timeout_seconds" in policy:
        _integer(policy["command_timeout_seconds"], 1, 300,
                 "policy.command_timeout_seconds")
    if "network" in policy and type(policy["network"]) is not bool:
        raise InvalidSnapshot("policy.network is a boolean")
    if "approval_expiry_seconds" in policy:
        _integer(policy["approval_expiry_seconds"], 1, 86400,
                 "policy.approval_expiry_seconds")
    if "mcp_servers" in policy:
        servers = policy["mcp_servers"]
        if type(servers) is not dict or len(servers) > 16:
            raise InvalidSnapshot("policy.mcp_servers maps at most 16 server configs")
        for srv_name, spec in servers.items():
            if (type(srv_name) is not str or not srv_name or len(srv_name) > 48
                    or type(spec) is not dict
                    or set(spec) - {"command", "env", "cwd", "timeout_seconds"}):
                raise InvalidSnapshot("policy.mcp_servers.%s is invalid" % srv_name)
            cmd = spec.get("command")
            if (type(cmd) is not list or not 1 <= len(cmd) <= 32
                    or any(type(p) is not str or not p for p in cmd)):
                raise InvalidSnapshot("policy.mcp_servers.%s needs a command argv list" % srv_name)
            if "env" in spec:
                env_map = spec["env"]
                if (type(env_map) is not dict
                        or any(type(k) is not str or type(v) is not str for k, v in env_map.items())):
                    raise InvalidSnapshot("policy.mcp_servers.%s.env must map strings to strings" % srv_name)
            if "timeout_seconds" in spec:
                _integer(spec["timeout_seconds"], 1, 300, "policy.mcp_servers.%s.timeout_seconds" % srv_name)
            if "cwd" in spec and (type(spec["cwd"]) is not str or not spec["cwd"]):
                raise InvalidSnapshot("policy.mcp_servers.%s.cwd must be a non-empty string" % srv_name)
    if "mcp_tools" in policy:
        tool_map = policy["mcp_tools"]
        if type(tool_map) is not dict or len(tool_map) > 64:
            raise InvalidSnapshot("policy.mcp_tools maps at most 64 tool entries")
        for tname, target in tool_map.items():
            if (type(tname) is not str or not tname.startswith("mcp__")
                    or type(target) is not dict or set(target) != {"server", "tool"}
                    or type(target["server"]) is not str or not target["server"]
                    or type(target["tool"]) is not str or not target["tool"]):
                raise InvalidSnapshot("policy.mcp_tools.%s must specify server and tool" % tname)
    guidance = config["guidance"]
    if type(guidance) is not list or len(guidance) > 32:
        raise InvalidSnapshot("guidance lists at most 32 adopted records")
    for index, record in enumerate(guidance):
        if (type(record) is not dict
                or set(record) != {"path", "resolved", "sha256", "bytes",
                                   "adopted_by", "adopted_at", "scope", "text"}
                or type(record["path"]) is not str
                or type(record["resolved"]) is not str
                or (type(record["sha256"]) is not str
                    or len(record["sha256"]) != 64
                    or any(c not in "0123456789abcdef" for c in record["sha256"]))
                or type(record["bytes"]) is not int or record["bytes"] < 0
                or type(record["adopted_by"]) is not str
                or type(record["adopted_at"]) is not str
                or record["scope"] != "project"
                or (type(record["text"]) is not str
                    or len(record["text"].encode("utf-8")) > 1048576)):
            raise InvalidSnapshot(
                "guidance record %d is not a digest-bound adoption" % (index + 1))
    context = config["context"]
    if type(context) is not list or len(context) > 32:
        raise InvalidSnapshot("context lists at most 32 selected files")
    for index, record in enumerate(context):
        if (type(record) is not dict
                or set(record) != {"path", "resolved", "sha256", "bytes", "text"}
                or type(record["path"]) is not str
                or type(record["resolved"]) is not str
                or (type(record["sha256"]) is not str
                    or len(record["sha256"]) != 64
                    or any(c not in "0123456789abcdef" for c in record["sha256"]))
                or type(record["bytes"]) is not int or record["bytes"] < 0
                or (type(record["text"]) is not str
                    or len(record["text"].encode("utf-8")) > 1048576)):
            raise InvalidSnapshot(
                "context record %d is not a digest-bound file selection" % (index + 1))
    contract = _contract(config["contract"])
    _integer(config["max_steps"], 1, 64, "Maximum steps")
    _integer(config["output_limit"], 1, 1048576, "Output limit bytes")
    return {"fixture": "agent", "model": config["model"],
            "credential": config["credential"], "task": config["task"],
            "instructions": instructions, "tools": tools, "policy": policy,
            "contract": contract,
            "max_steps": config["max_steps"], "output_limit": config["output_limit"],
            "guidance": guidance, "context": context,
            **{key: config[key] for key in ("task_description", "conversation_context") if key in config}}


def validate_max_active(value):
    _integer(value, 1, 32, "Maximum active runs")


def _pre_migration_backup(path):
    """Copy the state file before any format upgrade runs (D1 rollback).

    Migrations commit atomically, but they only go forward — the copy is the
    recovery artifact a rollback restores. The SQLite backup API reads a
    consistent committed image, WAL included. One backup per source format is
    kept; an existing file is never overwritten. Returns the backup path.
    """
    path = path.absolute()
    try:
        source_uri = path.as_uri() + "?mode=ro"
        probe = sqlite3.connect(source_uri, uri=True)
    except (sqlite3.Error, ValueError):
        return None
    try:
        try:
            application = probe.execute("PRAGMA application_id").fetchone()[0]
            session_version = probe.execute("PRAGMA user_version").fetchone()[0]
            row = probe.execute(
                "SELECT name FROM sqlite_master WHERE name = 'runtime_format'").fetchone()
            format_version = (probe.execute("SELECT version FROM runtime_format").fetchone()[0]
                              if row else None)
        except sqlite3.Error:
            return None
    finally:
        probe.close()
    if type(format_version) is int and format_version < RUNTIME_FORMAT:
        tag = "format-%d" % format_version
    elif (format_version is None and application == APPLICATION_ID
          and type(session_version) is int and 0 < session_version < DATABASE_VERSION):
        tag = "version-%d" % session_version
    else:
        return None
    backup = path.with_name("%s.pre-%s%s" % (path.stem, tag, path.suffix))
    temporary = path.with_name("%s.pre-%s.%d.tmp" % (path.stem, tag, os.getpid()))
    source = sqlite3.connect(source_uri, uri=True)
    try:
        destination = sqlite3.connect(str(temporary))
        try:
            source.backup(destination)
        finally:
            destination.close()
    except sqlite3.Error:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        source.close()
    os.chmod(temporary, 0o600)
    try:
        os.link(temporary, backup)
    except FileExistsError:
        pass
    finally:
        temporary.unlink(missing_ok=True)
    return backup


def _newer_format_error(path, observed):
    """Format fencing plus the rollback file the upgrade left behind."""
    path = Path(path)
    backups = sorted(candidate.name for candidate in
                     path.parent.glob(path.stem + ".pre-*" + path.suffix))
    hint = (" Stop every harness process and copy %s over %s to roll back."
            % (backups[0], path.name) if backups else "")
    return IncompatibleStore(
        "Stored runtime format %r is newer than this binary supports (%d).%s"
        % (observed, RUNTIME_FORMAT, hint))


class TaskStore:
    def __init__(self, path, *, read_only=False):
        if not read_only:
            _pre_migration_backup(Path(path))
        # Same logical database and transaction implementation as canonical state.
        self.database = SessionStore(path, read_only=read_only)
        self.terminals = Terminals(self)
        if read_only:
            with self.database._transaction() as db:
                if db.execute("SELECT name FROM sqlite_master WHERE name = 'runtime_format'").fetchone() is None:
                    raise IncompatibleStore("Read-only access requires the current diagnostic runtime format")
                versions = [r[0] for r in db.execute("SELECT version FROM runtime_format")]
                if versions != [RUNTIME_FORMAT]:
                    if len(versions) == 1 and type(versions[0]) is int and versions[0] > RUNTIME_FORMAT:
                        raise _newer_format_error(path, versions[0])
                    raise IncompatibleStore("Read-only access requires the current diagnostic runtime format")
            return
        with self.database._transaction(write=True) as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "runtime_format" not in names:
                if any(name.startswith("runtime_") for name in names):
                    raise IncompatibleStore("Incomplete runtime schema; no migration attempted")
                for statement in DDL:
                    db.execute(statement)
            else:
                versions = [r[0] for r in db.execute("SELECT version FROM runtime_format")]
                if versions == [1]:
                    # Additive migration, serialized with all other runtime writes.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN workspace TEXT")
                    versions = [2]
                if versions == [2]:
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN owner_generation INTEGER NOT NULL DEFAULT 0")
                    db.execute("UPDATE runtime_tasks SET owner_generation = 1 WHERE owner IS NOT NULL")
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN process_tracking TEXT NOT NULL DEFAULT 'legacy_untracked'")
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN process_resources TEXT NOT NULL DEFAULT '[]'")
                    versions = [3]
                if versions == [3]:
                    db.execute("""ALTER TABLE runtime_tasks ADD COLUMN execution_scope TEXT NOT NULL
                        DEFAULT '{"mode":"direct_child","state":"untracked","reason_code":null}'""")
                    versions = [4]
                if versions == [4]:
                    for statement in QUEUE_DDL:
                        db.execute(statement)
                    versions = [5]
                if versions == [5]:
                    # Keep legacy runs unbound; never manufacture old snapshots.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN " + SESSION_COLUMN)
                    for statement in SESSION_DDL:
                        db.execute(statement)
                    versions = [6]
                if versions == [6]:
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN terminal TEXT")
                    versions = [7]
                if versions == [7]:
                    # Semantic version fence: old code must not ignore durable
                    # cleanup intent/outcomes in the workspace JSON.
                    db.execute("UPDATE runtime_format SET version = 8")
                    versions = [8]
                if versions == [8]:
                    # Old code would launch a limited run without its limits.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN resource_limits TEXT")
                    db.execute("UPDATE runtime_format SET version = 9")
                    versions = [9]
                if versions == [9]:
                    # Format-9 code would run a stored CPU budget without enforcing it.
                    db.execute("UPDATE runtime_format SET version = 10")
                    versions = [10]
                if versions == [10]:
                    # Format-10 code would run a stored sandbox requirement
                    # without fencing the process in.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN sandbox TEXT")
                    db.execute("UPDATE runtime_format SET version = 11")
                    versions = [11]
                if versions == [11]:
                    # Format-11 code would verify a workspace without
                    # recording the candidate it checked.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN candidate TEXT")
                    db.execute("UPDATE runtime_format SET version = 12")
                    versions = [12]
                if versions == [12]:
                    # Format-12 code would accept a candidate with no durable
                    # record of what was accepted or why it lapsed.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN acceptance TEXT")
                    db.execute("UPDATE runtime_format SET version = 13")
                    versions = [13]
                if versions == [13]:
                    # Format-13 code would keep serving a purged task's
                    # tombstone as live retained state.
                    db.execute("ALTER TABLE runtime_tasks ADD COLUMN purged TEXT")
                    db.execute("UPDATE runtime_format SET version = 14")
                    versions = [14]
                elif versions != [RUNTIME_FORMAT]:
                    if len(versions) == 1 and type(versions[0]) is int and versions[0] > RUNTIME_FORMAT:
                        raise _newer_format_error(path, versions[0])
                    raise IncompatibleStore("Unsupported diagnostic runtime format")

    @staticmethod
    def _row(db, task_id):
        row = db.execute("SELECT * FROM runtime_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound("Unknown diagnostic task")
        return row

    @staticmethod
    def _snapshot(row):
        state = row["state"]
        task_state = {"starting": "running", "stopping": "running",
                      "finished": "needs_verification", "interrupted": "recovering"}.get(state, state)
        candidate = json.loads(row["candidate"]) if row["candidate"] else None
        verification = candidate["verification_state"] if candidate else "unchecked"
        acceptance = json.loads(row["acceptance"]) if row["acceptance"] else None
        acceptance_state = acceptance["state"] if acceptance else "unaccepted"
        if state == "finished":
            task_state = {"passed": "ready_for_review",
                          "failed": "failed"}.get(verification, "needs_verification")
            if verification == "passed" and acceptance_state == "accepted":
                task_state = "completed"
        if row["purged"] is not None:
            task_state = "purged"
        actions = ["status", "attach"]
        if state in ACTIVE or state == "queued":
            actions.append("cancel")
        snapshot = {
            "task_id": row["task_id"], "run_id": row["run_id"], "launch_id": row["launch_id"],
            "session": ({"session_id": row["session_id"], "state_version": row["version"]}
                        if row["session_id"] is not None else None),
            "kind": "diagnostic", "execution_profile": (
                "trusted_terminal_fixture" if row["terminal"] else
                "session_inference" if json.loads(row["config"]).get("fixture") == "agent"
                else "external_agent" if json.loads(row["config"]).get("fixture") in ("claude", "codex")
                else "trusted_xcode_fixture"
                if json.loads(row["config"]).get("fixture") == "xcode"
                else "trusted_counter_fixture"),
            "task_state": task_state, "run_state": state,
            "verification_state": verification, "acceptance_state": acceptance_state,
            "purged": row["purged"] is not None,
            "state_version": row["version"], "config": json.loads(row["config"]),
            "workspace": json.loads(row["workspace"]) if row["workspace"] else None,
            "owner_token": row["owner"], "supervisor_pid": row["supervisor_pid"],
            "owner_generation": row["owner_generation"], "process_tracking": row["process_tracking"],
            "process_resources": json.loads(row["process_resources"]),
            "execution_scope": json.loads(row["execution_scope"]),
            "process_pid": row["process_pid"], "exit_code": row["exit_code"],
            "reason_code": row["reason"], "next_actions": actions,
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "cursor": {"stream": "task_control", "task_id": row["task_id"],
                       "sequence": row["sequence"]},
            "output": {"retained_bytes": len(row["output"]), "observed_bytes": row["output_total"],
                       "truncated": row["output_total"] > len(row["output"])},
        }
        if row["terminal"] is not None:
            snapshot["terminal"] = json.loads(row["terminal"])
        if row["resource_limits"] is not None:
            snapshot["resource_limits"] = json.loads(row["resource_limits"])
        if row["sandbox"] is not None:
            snapshot["sandbox"] = json.loads(row["sandbox"])
        if candidate is not None:
            snapshot["candidate"] = candidate
        if acceptance is not None:
            snapshot["acceptance"] = acceptance
        return snapshot

    def _event(self, db, task_id, kind, resource_id=None, *, terminal_id=None, input_id=None,
               extra=None):
        row = self._row(db, task_id)
        sequence = row["sequence"] + 1
        timestamp = _now()
        db.execute("UPDATE runtime_tasks SET sequence = ?, updated_at = ? WHERE task_id = ?",
                   (sequence, timestamp, task_id))
        event = {"schema_version": 1, "stream": "task_control", "event_id": _id("event"),
                 "task_id": task_id, "run_id": row["run_id"], "sequence": sequence,
                 "timestamp": timestamp, "type": kind,
                 "payload": {"state_version": row["version"], "run_state": row["state"],
                             "reason_code": row["reason"]}}
        if resource_id is not None:
            event["payload"]["resource_id"] = resource_id
        if terminal_id is not None:
            event["payload"]["terminal_id"] = terminal_id
        if input_id is not None:
            event["payload"]["input_id"] = input_id
        if extra:
            event["payload"].update(extra)
        if row["session_id"] is not None:
            event["payload"]["session"] = {"session_id": row["session_id"], "state_version": row["version"]}
        db.execute("INSERT INTO runtime_events VALUES (?, ?, ?)",
                   (task_id, sequence, canonical_json(event)))
        # Agent sessions are schema-v1 documents owned by session_inference
        # commits; task control never writes diagnostic checkpoints into them.
        if row["session_id"] is not None and json.loads(row["config"]).get("fixture") != "agent":
            state = self._snapshot(self._row(db, task_id))
            artifact = Artifact("state-" + event["event_id"], "application/json",
                                canonical_json(state).encode("utf-8"))
            document = {
                "schema_version": 2, "session_id": row["session_id"], "task_id": task_id,
                "run_id": row["run_id"], "state_version": row["version"], "model_epoch": 0,
                "instructions": [], "conversation": {"through_sequence": 0, "messages": [], "summary": None},
                "metadata": {"kind": "diagnostic", "model_profile_ref": None,
                             "runtime_state_ref": artifact.reference,
                             "task_control_cursor": state["cursor"], "task_event_id": event["event_id"]},
            }
            self.database._save_diagnostic_checkpoint(
                db, document, artifact, legacy_binding=kind == "task.session_bound")
            db.execute("INSERT INTO runtime_session_events VALUES (?, ?, ?, ?)",
                       (task_id, sequence, row["session_id"], row["version"]))

    def _transition(self, db, task_id, state, reason, kind, **fields):
        # Column names originate only from this module, never a request.
        row = self._row(db, task_id)
        if row["terminal"] is not None and state in TERMINAL | {"stopping"}:
            fields["terminal"] = settle_terminal(json.loads(fields.get("terminal", row["terminal"])), state, reason)
        fields.update(state=state, reason=reason)
        db.execute("UPDATE runtime_tasks SET version = version + 1, " +
                   ", ".join(name + " = ?" for name in fields) + " WHERE task_id = ?",
                   tuple(fields.values()) + (task_id,))
        self._event(db, task_id, kind)
        return self._snapshot(self._row(db, task_id))

    @staticmethod
    def _request(db, key, request):
        if type(key) is not str or not 1 <= len(key) <= 256:
            raise InvalidSnapshot("An idempotency key of 1–256 characters is required")
        digest = hashlib.sha256(canonical_json(request).encode("utf-8")).hexdigest()
        old = db.execute("SELECT * FROM runtime_requests WHERE key = ?", (key,)).fetchone()
        if old is not None and old["digest"] != digest:
            raise IdempotencyConflict("Idempotency key was used for another request")
        return digest, json.loads(old["receipt"]) if old else None

    @staticmethod
    def _receipt(db, key, digest, snapshot):
        receipt = {"operation_id": _id("control"), "snapshot": snapshot}
        db.execute("INSERT INTO runtime_requests VALUES (?, ?, ?)",
                   (key, digest, canonical_json(receipt)))
        return receipt

    def submit(self, config, *, idempotency_key, workspace_request=None, process_scope="direct_child",
               required_limits=None, sandbox_required=False):
        # Never resolve an unrestricted receipt as success for a newly required
        # control. Reject before workspace normalization or a write transaction.
        limits = require_limits(required_limits, fixture=config.get("fixture") if type(config) is dict else None)
        if limits and "disk_bytes" in limits and workspace_request is not None:
            # The cap covers only sandbox-bound scratch; workspace storage
            # enforcement arrives with agent execution.
            raise ResourceLimitUnavailable("disk_bytes cannot bound a requested workspace")
        if type(config) is dict and config.get("fixture") == "xcode" and sandbox_required:
            # The toolchain check needs access (developer services, compiler
            # caches) the command sandbox cannot express — refuse rather than
            # admit a run that cannot work inside it. The refusal precedes the
            # sandbox probe so it reports the real reason on any host.
            raise InvalidSnapshot("The xcode fixture cannot run inside the command sandbox")
        sandbox_request = require_sandbox(sandbox_required or bool(limits and "disk_bytes" in limits))
        if type(config) is not dict:
            raise InvalidSnapshot("Expected a diagnostic fixture configuration")
        agent = config.get("fixture") == "agent"
        if agent:
            validated = agent_config(config, workspace=workspace_request is not None)
            if required_limits or sandbox_required:
                raise InvalidSnapshot(
                    "Agent runs spawn no fixture process; required limits and the "
                    "--sandbox flag apply to diagnostic fixtures")
        elif config.get("fixture") == "terminal" and set(config) == {"fixture", "lifetime_seconds", "output_limit"}:
            validated = terminal_config(config["lifetime_seconds"], config["output_limit"])
        elif config.get("fixture") == "claude":
            validated = claude_config(config)
        elif config.get("fixture") == "codex":
            validated = codex_config(config)
            if workspace_request is None:
                raise InvalidSnapshot("Codex runs require --repository for a prepared Git workspace")
        elif config.get("fixture") == "xcode" and set(config) == {"fixture", "output_limit"}:
            validated = xcode_config(config["output_limit"])
        elif set(config) == {"fixture", "steps", "interval_ms", "output_limit"}:
            validated = fixture_config(config["steps"], config["interval_ms"], config["output_limit"])
        else:
            raise InvalidSnapshot("Expected a diagnostic fixture configuration")
        if config != validated:
            raise InvalidSnapshot("Unsupported diagnostic fixture")
        request = {"operation": "submit", "config": config}
        if process_scope not in ("direct_child", "linux_subreaper"):
            raise InvalidSnapshot("Unsupported process scope")
        # Keep the historical default request fingerprint for original receipts.
        if process_scope != "direct_child":
            request["process_scope"] = process_scope
        if sandbox_request:
            request["sandbox"] = sandbox_request
        if limits:
            request["required_limits"] = limits
        if workspace_request is not None:
            if type(workspace_request) is not dict or set(workspace_request) != {"repository", "base_revision"}:
                raise InvalidSnapshot("Invalid workspace request")
            workspace_request = normalize_workspace_request(**workspace_request)
            request["workspace_request"] = workspace_request
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            if workspace_request is not None:
                source = Path(workspace_request["repository"])
                for cleaned in self.database._cleanup_workspaces(db):
                    scope = cleaned["cleanup"]["removal_scope"]
                    for target in (scope["worktree"], scope["git_registration"]):
                        if target is not None and _path_within(source, target):
                            raise Conflict("The requested source is reserved by a recorded cleanup attempt")
            task_id, run_id, launch_id = _id("task"), _id("run"), _id("launch")
            # Agent sessions are created by their supervisor; the column binds
            # then, because session_id references the sessions table itself.
            # External-agent tasks never bind a diagnostic session: their
            # canonical record is the settled adapter verdict, and a resumed
            # attempt carries a new run_id the session identity cannot take.
            session_id = (None if config.get("fixture") in ("agent", "claude", "codex")
                          else _id("session"))
            now = _now()
            workspace = None if workspace_request is None else canonical_json({
                "workspace_id": _id("workspace"), "state": "requested", "request": workspace_request,
                "plan": None, "identity": None, "error_code": None, "error_message": None})
            db.execute("""INSERT INTO runtime_tasks
                (task_id, run_id, launch_id, config, state, version, sequence, reason, created_at, updated_at,
                 workspace, process_tracking, execution_scope, session_id, terminal, resource_limits, sandbox)
                VALUES (?, ?, ?, ?, 'queued', 1, 0, 'pending_fixture_start', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                       (task_id, run_id, launch_id, canonical_json(config), now, now, workspace,
                        "linux_subreaper" if process_scope == "linux_subreaper" else "direct_children",
                        canonical_json({"mode": process_scope,
                                        "state": "pending" if process_scope == "linux_subreaper" else "untracked",
                                        "reason_code": None}), session_id,
                        canonical_json(new_terminal()) if config["fixture"] == "terminal" else None,
                        canonical_json(limits) if limits else None,
                        canonical_json(sandbox_request) if sandbox_request else None))
            self._event(db, task_id, "task.submitted")
            return self._receipt(db, idempotency_key, digest, self._snapshot(self._row(db, task_id)))

    def get(self, task_id):
        with self.database._transaction() as db:
            return self._snapshot(self._row(db, task_id))

    def bind_session(self, task_id, *, expected_version, idempotency_key):
        """Checkpoint an unbound legacy run from this control event onward.

        This trusted control operation preserves execution ownership and all
        earlier events/receipts. It neither reconciles nor launches a process.
        Identical retries return the original receipt, including its version.
        """
        _integer(expected_version, 1, 2**53 - 2, "Expected task version")
        request = {"operation": "bind_session", "task_id": task_id,
                   "expected_version": expected_version}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            fixture = json.loads(row["config"]).get("fixture")
            if fixture == "agent":
                raise Conflict("Agent tasks bind their session at run time")
            if fixture in ("claude", "codex"):
                raise Conflict("External-agent tasks carry no diagnostic session")
            if row["session_id"] is not None:
                raise Conflict("Diagnostic task already has a canonical session binding")
            if row["version"] != expected_version:
                raise Conflict("Task version changed; reload before binding")
            db.execute("UPDATE runtime_tasks SET session_id = ?, version = version + 1 WHERE task_id = ?",
                       (_id("session"), task_id))
            self._event(db, task_id, "task.session_bound")
            return self._receipt(db, idempotency_key, digest, self._snapshot(self._row(db, task_id)))

    def session_projection(self, task_id, *, version=None):
        """Read historical operation/resource evidence without reconciling owners.

        Omitting version selects the last committed task-control checkpoint.
        No process inspection, write, launch, recovery or capacity release occurs.
        """
        if version is not None:
            _integer(version, 1, 2**53 - 1, "Checkpoint version")
        with self.database._transaction() as db:
            row = self._row(db, task_id)
            session_id = row["session_id"]
            if session_id is None:
                if json.loads(row["config"]).get("fixture") == "agent":
                    raise Conflict("The agent session has not been created yet")
                raise Conflict("Legacy diagnostic task has no canonical session binding")
            head = db.execute("SELECT writer, latest_version FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            agent = json.loads(row["config"]).get("fixture") == "agent"
            if head is not None and head["writer"] != "diagnostic_runtime":
                if agent:
                    raise Conflict("The task's canonical session is owned by agent inference")
                raise IntegrityError("Task has no matching runtime-owned canonical session")
            if head is None:
                if agent:
                    raise Conflict("The agent session has not been created yet")
                raise IntegrityError("Task has no matching runtime-owned canonical session")
            if head["latest_version"] != row["version"]:
                raise IntegrityError("Task has no matching runtime-owned canonical session")
            checkpoint = self.database._load_snapshot(db, session_id, row["version"] if version is None else version)
            if (checkpoint["schema_version"] != 2 or checkpoint["task_id"] != task_id
                    or checkpoint["run_id"] != row["run_id"]):
                raise IntegrityError("Task has no matching diagnostic checkpoint")
            metadata = checkpoint["metadata"]
            # _load_snapshot already verified these bytes/hash/identity. Reading
            # them again within this transaction cannot observe a newer blob.
            blob = db.execute("SELECT data FROM artifacts WHERE session_id = ? AND artifact_id = ?",
                              (session_id, metadata["runtime_state_ref"]["id"])).fetchone()
            state = json.loads(blob[0])
            link = db.execute("""SELECT e.body FROM runtime_session_events AS l
                JOIN runtime_events AS e ON e.task_id = l.task_id AND e.sequence = l.sequence
                WHERE l.session_id = ? AND l.state_version = ? AND l.task_id = ? AND l.sequence = ?""",
                              (session_id, checkpoint["state_version"], task_id,
                               metadata["task_control_cursor"]["sequence"])).fetchone()
            try:
                event = json.loads(link[0]) if link else None
                validate_checkpoint_event(event, checkpoint, state)
            except (ValueError, KeyError, TypeError) as exc:
                raise IntegrityError("Invalid diagnostic task-event correspondence") from exc
            return project_checkpoint(checkpoint, state)

    def list_tasks(self, limit=100):
        """Compatibility wrapper for callers that need only the first page."""
        return self.list_tasks_page(limit)["tasks"]

    def list_tasks_page(self, limit=100, cursor=None):
        """Read a live, newest-first page using immutable creation keys."""
        _integer(limit, 1, 1000, "Limit")
        if cursor is not None:
            if (type(cursor) is not dict or set(cursor) != {"stream", "task_id"}
                    or cursor["stream"] != "task_list"
                    or type(cursor["task_id"]) is not str
                    or re.fullmatch(r"task-[0-9a-f]{32}", cursor["task_id"]) is None):
                raise InvalidSnapshot("Expected a task_list cursor with a task ID")
        with self.database._transaction() as db:
            predicate = ""
            parameters: tuple[object, ...] = ()
            if cursor is not None:
                # Resolve the immutable boundary in this database. Never silently
                # restart pagination for an unknown or foreign task ID.
                boundary = self._row(db, cursor["task_id"])
                predicate = "WHERE (created_at, task_id) < (?, ?) "
                parameters = (boundary["created_at"], boundary["task_id"])
            rows = db.execute(
                "SELECT * FROM runtime_tasks " + predicate +
                "ORDER BY created_at DESC, task_id DESC LIMIT ?",
                parameters + (limit + 1,))
            # Convert while iterating so retained output blobs are not held for
            # every row in the page at once.
            snapshots = [self._snapshot(row) for row in rows]
            tasks = snapshots[:limit]
            next_cursor = ({"stream": "task_list", "task_id": tasks[-1]["task_id"]}
                           if tasks else (dict(cursor) if cursor is not None else None))
            return {"tasks": tasks, "cursor": next_cursor, "has_more": len(snapshots) > limit}

    def claim(self, task_id, owner, supervisor_pid):
        """Called with the per-run lock held, before Popen. Never retries a launch."""
        with self.database._transaction(write=True) as db:
            row = self._row(db, task_id)
            if row["state"] != "queued":
                return None
            if self._queue_status(db)["available"] == 0:
                if row["reason"] != "execution_capacity_wait":
                    self._transition(db, task_id, "queued", "execution_capacity_wait", "run.capacity_wait")
                return None
            return self._transition(db, task_id, "starting", "fixture_launch_in_progress", "run.starting",
                                    owner=owner, supervisor_pid=supervisor_pid, owner_generation=1,
                                    process_tracking=("linux_subreaper" if json.loads(row["execution_scope"])["mode"] ==
                                                      "linux_subreaper" else "direct_children"))

    @staticmethod
    def _queue_status(db):
        config = db.execute("SELECT max_active, config_version FROM runtime_queue WHERE singleton = 1").fetchone()
        if config is None:
            raise IncompatibleStore("Missing queue configuration")
        counts = dict(db.execute("SELECT state, COUNT(*) FROM runtime_tasks GROUP BY state"))
        active = sum(counts.get(state, 0) for state in ACTIVE)
        # An interrupted run may still own live execution. Do not release its
        # reservation because a service restarted or a timeout expired.
        uncertain = counts.get("interrupted", 0)
        occupied = active + uncertain
        maximum = config["max_active"]
        return {"max_active": maximum, "config_version": config["config_version"],
                "active": active, "interrupted": uncertain, "occupied": occupied,
                "queued": counts.get("queued", 0),
                "available": None if maximum is None else max(0, maximum - occupied)}

    def queue_status(self):
        with self.database._transaction() as db:
            return self._queue_status(db)

    def configure_queue(self, max_active):
        """Trusted service owner sets a persistent limit while holding its lock."""
        validate_max_active(max_active)
        with self.database._transaction(write=True) as db:
            self._queue_status(db)
            db.execute("""UPDATE runtime_queue SET max_active = ?, config_version = config_version + 1
                WHERE singleton = 1 AND (max_active IS NULL OR max_active != ?)""", (max_active, max_active))
            return self._queue_status(db)

    def active_task_ids(self):
        with self.database._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT task_id FROM runtime_tasks WHERE state IN ('starting', 'running', 'stopping')")]

    def task_for_run(self, run_id):
        with self.database._transaction() as db:
            row = db.execute("SELECT task_id FROM runtime_tasks WHERE run_id = ?", (run_id,)).fetchone()
            return None if row is None else row[0]

    def queued_task_ids(self, limit):
        _integer(limit, 1, 32, "Queue page size")
        with self.database._transaction() as db:
            return [row[0] for row in db.execute(
                "SELECT task_id FROM runtime_tasks WHERE state = 'queued' ORDER BY created_at, task_id LIMIT ?",
                (limit,))]

    def started(self, task_id, owner, process_pid, *, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            if row["state"] not in ("starting", "stopping") or row["process_pid"] is not None:
                raise Conflict("A process is already recorded for this launch")
            # A cancellation committed during Popen remains stopping.
            state = "stopping" if row["state"] == "stopping" else "running"
            fields = {}
            if row["terminal"] is not None:
                terminal = json.loads(row["terminal"])
                resource = next((r for r in json.loads(row["process_resources"])
                                 if r["resource_id"] == terminal["process_resource_id"]), None)
                if terminal["state"] != "launching" or resource is None or resource["pid"] != process_pid:
                    raise Conflict("Terminal readiness has no matching launch")
                terminal["state"] = "open"
                fields["terminal"] = canonical_json(terminal)
            return self._transition(db, task_id, state,
                                    "cancellation_requested" if state == "stopping" else "fixture_running",
                                    "run.started", process_pid=process_pid, **fields)

    def bind_agent_session(self, task_id, owner, session_id, *, expected_generation=None):
        """The owning supervisor binds the session it just created.

        `session_id` references the sessions table, so creation always commits
        first. A retry with the same ID is a no-op; a different one conflicts.
        """
        if type(session_id) is not str or not session_id.startswith("session-"):
            raise InvalidSnapshot("Expected a session-… identity")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            if json.loads(row["config"]).get("fixture") != "agent":
                raise Conflict("Only agent tasks bind inference sessions")
            if row["session_id"] is not None:
                if row["session_id"] == session_id:
                    return self._snapshot(row)
                raise Conflict("Agent task is bound to another session")
            db.execute("UPDATE runtime_tasks SET session_id = ?, version = version + 1 WHERE task_id = ?",
                       (session_id, task_id))
            self._event(db, task_id, "task.session_bound")
            return self._snapshot(self._row(db, task_id))

    def inference_started(self, task_id, owner, *, expected_generation=None):
        """A claimed agent run begins driving its session; it has no child process."""
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            if row["state"] not in ("starting", "stopping"):
                raise Conflict("Inference cannot begin outside a starting run")
            state = "stopping" if row["state"] == "stopping" else "running"
            return self._transition(db, task_id, state,
                                    "cancellation_requested" if state == "stopping" else "inference_running",
                                    "run.started")

    def finish_inference(self, task_id, owner, verdict, reason, *, expected_generation=None):
        """Settle an agent run from its driver verdict, honouring cancellation first."""
        if verdict not in ("finished", "failed"):
            raise InvalidSnapshot("An inference verdict is finished or failed")
        if type(reason) is not str or not reason:
            raise InvalidSnapshot("An inference reason code is required")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            self._require_settled_processes(row)
            if row["state"] == "stopping":
                state, reason = "cancelled", "fixture_termination_confirmed"
            else:
                state = verdict
            return self._transition(db, task_id, state, reason, "run." + state)

    def _owned(self, db, task_id, owner, *, expected_generation=None):
        if expected_generation is not None:
            _integer(expected_generation, 1, 2**53 - 1, "Expected owner generation")
        row = self._row(db, task_id)
        if (row["owner"] != owner or row["state"] not in ACTIVE or
                (expected_generation is not None and row["owner_generation"] != expected_generation)):
            raise Conflict("The supervisor no longer owns this active run")
        return row

    def _process_write(self, db, task_id, resources, resource, kind):
        resource["updated_at"] = _now()
        db.execute("UPDATE runtime_tasks SET process_resources = ?, version = version + 1 WHERE task_id = ?",
                   (canonical_json(resources), task_id))
        self._event(db, task_id, kind, resource["resource_id"])

    def _scope_write(self, db, task_id, scope, state, reason=None):
        scope.update(state=state, reason_code=reason)
        db.execute("UPDATE runtime_tasks SET execution_scope = ?, version = version + 1 WHERE task_id = ?",
                   (canonical_json(scope), task_id))
        self._event(db, task_id, "execution_scope." + state)

    def scope_empty(self, task_id, owner, *, expected_generation=None):
        """Owner asserts an observed empty Linux child inventory, not parent exit."""
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            scope = json.loads(row["execution_scope"])
            if (scope["mode"] != "linux_subreaper" or scope["state"] not in ("pending", "active", "empty") or
                    any(r["state"] not in ("exited", "not_started") for r in json.loads(row["process_resources"]))):
                raise Conflict("Empty scope requires a live owner and settled resource records")
            if scope["state"] != "empty":
                self._scope_write(db, task_id, scope, "empty")

    def scope_unavailable(self, task_id, owner, *, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            scope = json.loads(row["execution_scope"])
            if scope["mode"] != "linux_subreaper" or scope["state"] != "pending" or json.loads(row["process_resources"]):
                raise Conflict("Scope setup can fail only before execution starts")
            self._scope_write(db, task_id, scope, "unsupported", "linux_scope_unavailable")
            return self._transition(db, task_id, "failed", "linux_scope_unavailable", "run.failed")

    def process_admit(self, task_id, owner, purpose, command_digest, *, expected_generation=None):
        if (purpose not in ("fixture", "workspace_git", "terminal_fixture",
                            "external_agent") or type(command_digest) is not str or
                not re.fullmatch(r"[0-9a-f]{64}", command_digest)):
            raise InvalidSnapshot("Expected a supported process purpose and command digest")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            resources = json.loads(row["process_resources"])
            scope = json.loads(row["execution_scope"])
            # Only this attempt's children gate admission: a prior attempt's
            # `unknown` resources are settled history — their owner is gone and
            # their records are retained, not replayed or re-killed.
            attempt = [r for r in resources if r["run_id"] == row["run_id"]]
            if (row["state"] != "starting" or row["process_tracking"] not in ("direct_children", "linux_subreaper") or
                    (scope["mode"] == "linux_subreaper" and scope["state"] != "empty") or
                    any(r["state"] not in ("exited", "not_started") for r in attempt)):
                raise Conflict("Process admission requires a starting run with no unsettled child")
            if scope["mode"] == "linux_subreaper":
                self._scope_write(db, task_id, scope, "active")
            resource = {"resource_id": _id("resource"), "kind": "process", "scope": "direct_child",
                        "task_id": task_id, "run_id": row["run_id"], "owner_token": owner,
                        "owner_generation": row["owner_generation"], "purpose": purpose,
                        "command_digest": command_digest, "state": "launching", "pid": None,
                        "exit_code": None, "reason_code": None, "created_at": _now(), "updated_at": _now()}
            if purpose == "external_agent":
                if json.loads(row["config"]).get("fixture") not in ("claude", "codex"):
                    raise Conflict("External-agent purpose differs from the submitted profile")
            elif purpose in ("fixture", "terminal_fixture"):
                if (row["terminal"] is not None) != (purpose == "terminal_fixture"):
                    raise Conflict("Fixture purpose differs from the submitted profile")
                if row["terminal"] is not None:
                    terminal = json.loads(row["terminal"])
                    if terminal["state"] != "pending" or terminal["process_resource_id"] is not None:
                        raise Conflict("A terminal launch cannot be repeated")
                    terminal.update(state="launching", process_resource_id=resource["resource_id"])
                    db.execute("UPDATE runtime_tasks SET terminal = ? WHERE task_id = ?",
                               (canonical_json(terminal), task_id))
            resources.append(resource)
            self._process_write(db, task_id, resources, resource, "process.admitted")
            return resource["resource_id"]

    def process_adopt(self, task_id, owner, origin_resource_id, pid, *, expected_generation=None):
        """Trusted worker records a pidfd it acquired for an unreaped child."""
        _integer(pid, 1, 2**53 - 1, "Process PID")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            scope = json.loads(row["execution_scope"])
            resources = json.loads(row["process_resources"])
            origin = next((r for r in resources if r["resource_id"] == origin_resource_id), None)
            if (scope != {"mode": "linux_subreaper", "state": "active", "reason_code": None} or
                    origin is None or origin["scope"] != "direct_child" or origin["owner_token"] != owner or
                    origin["owner_generation"] != row["owner_generation"] or
                    origin["state"] not in ("running", "stopping") or
                    any(r["pid"] == pid and r["state"] not in PROCESS_FINAL for r in resources)):
                raise Conflict("Descendant adoption has no matching active execution scope")
            resource = {"resource_id": _id("resource"), "kind": "process", "scope": "adopted_child",
                        "origin_resource_id": origin_resource_id, "task_id": task_id, "run_id": row["run_id"],
                        "owner_token": owner, "owner_generation": row["owner_generation"], "purpose": "descendant",
                        "command_digest": None, "state": "running", "pid": pid, "exit_code": None,
                        "reason_code": None, "created_at": _now(), "updated_at": _now()}
            resources.append(resource)
            self._process_write(db, task_id, resources, resource, "process.adopted")
            return resource["resource_id"]

    def process_update(self, task_id, owner, resource_id, state, *, pid=None, exit_code=None, reason=None,
                       expected_generation=None):
        transitions = {"launching": {"running", "not_started", "exited", "unknown"},
                       "running": {"stopping", "exited", "unknown"}, "stopping": {"exited", "unknown"}}
        if state in ("running", "exited"):
            _integer(pid, 1, 2**53 - 1, "Process PID")
        elif pid is not None:
            raise InvalidSnapshot("This transition cannot replace the recorded PID")
        if state == "exited":
            _integer(exit_code, -(2**31), 2**31 - 1, "Exit code")
        elif exit_code is not None:
            raise InvalidSnapshot("Only confirmed exit has an exit code")
        if reason is not None and (type(reason) is not str or not reason):
            raise InvalidSnapshot("Process reason must be a nonempty code")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            resources = json.loads(row["process_resources"])
            resource = next((r for r in resources if r["resource_id"] == resource_id), None)
            if (resource is None or resource["owner_token"] != owner or
                    resource["owner_generation"] != row["owner_generation"] or
                    state not in transitions.get(resource["state"], set())):
                raise Conflict("Process transition has no matching live owner and resource")
            if pid is not None and resource["pid"] not in (None, pid):
                raise Conflict("A process resource cannot change its PID")
            if pid is not None:
                resource["pid"] = pid
            resource.update(state=state, exit_code=exit_code)
            if reason is not None:
                resource["reason_code"] = reason
            self._process_write(db, task_id, resources, resource, "process." + state)

    @staticmethod
    def _require_settled_processes(row):
        scope = json.loads(row["execution_scope"])
        # Only this attempt's children must settle: earlier attempts keep their
        # `unknown` resources as retained evidence — a lost owner can never be
        # re-killed, so its records settle as history, not as blockers.
        attempt = [r for r in json.loads(row["process_resources"])
                   if r["run_id"] == row["run_id"]]
        if (row["process_tracking"] not in ("direct_children", "linux_subreaper") or
                (scope["mode"] == "linux_subreaper" and scope["state"] != "empty") or
                any(r["state"] not in ("exited", "not_started") for r in attempt)):
            raise Conflict("Run termination cannot be confirmed with unsettled process resources")

    def _interrupt_processes(self, db, task_id, row, reason):
        resources = json.loads(row["process_resources"])
        for resource in resources:
            if resource["state"] not in PROCESS_FINAL:
                resource.update(state="unknown", reason_code=reason)
                self._process_write(db, task_id, resources, resource, "process.unknown")
        scope = json.loads(row["execution_scope"])
        if scope["mode"] == "linux_subreaper" and scope["state"] in ("pending", "active"):
            self._scope_write(db, task_id, scope, "unknown", reason)

    def cancel_preparation(self, task_id, owner, *, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            if row["state"] != "stopping":
                raise Conflict("No cancellation was requested")
            self._require_settled_processes(row)
            workspace = json.loads(row["workspace"])
            if workspace["state"] == "preparing":
                workspace.update(state="interrupted", error_code="workspace_preparation_cancelled",
                                 error_message="Owned child stopped; workspace effects require inspection")
                self._workspace_update(db, task_id, workspace, "workspace.interrupted")
            return self._transition(db, task_id, "cancelled", "workspace_preparation_cancelled", "run.cancelled")

    def _workspace_update(self, db, task_id, workspace, kind):
        db.execute("UPDATE runtime_tasks SET workspace = ?, version = version + 1 WHERE task_id = ?",
                   (canonical_json(workspace), task_id))
        self._event(db, task_id, kind)

    def workspace_preparing(self, task_id, owner, plan, *, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            workspace = json.loads(row["workspace"])
            if workspace["state"] != "requested" or row["state"] != "starting":
                raise Conflict("Workspace creation is not admitted in this state")
            workspace.update(state="preparing", plan=plan)
            self._workspace_update(db, task_id, workspace, "workspace.preparing")

    def workspace_ready(self, task_id, owner, identity, *, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            workspace = json.loads(row["workspace"])
            if workspace["state"] != "preparing":
                raise Conflict("Workspace has no matching creation intent")
            workspace.update(state="ready", identity=identity)
            self._workspace_update(db, task_id, workspace, "workspace.ready")

    def workspace_failed(self, task_id, owner, error_code, message, *, uncertain=False, expected_generation=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            if uncertain:
                self._interrupt_processes(db, task_id, row, error_code)
            else:
                self._require_settled_processes(row)
            workspace = json.loads(row["workspace"])
            workspace.update(state="interrupted" if uncertain else "failed", error_code=error_code, error_message=message)
            self._workspace_update(db, task_id, workspace, "workspace." + workspace["state"])
            state = "interrupted" if uncertain else "failed"
            return self._transition(db, task_id, state, error_code, "run." + state)

    def append_output(self, task_id, owner, data, *, expected_generation=None):
        if type(data) is not bytes or len(data) > 65536:
            raise InvalidSnapshot("Output chunks must contain at most 65536 bytes")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            cap = json.loads(row["config"])["output_limit"]
            kept = row["output"] + data[:max(0, cap - len(row["output"]))]
            total = row["output_total"] + len(data)
            db.execute("UPDATE runtime_tasks SET output = ?, output_total = ? WHERE task_id = ?",
                       (kept, total, task_id))
            if total > cap and row["output_total"] <= cap:
                db.execute("UPDATE runtime_tasks SET version = version + 1 WHERE task_id = ?", (task_id,))
                self._event(db, task_id, "output.truncated")

    def decide_approval(self, task_id, approval_id, decision, *, reason=None, idempotency_key):
        """Record one approval decision as durable task evidence.

        The session stays single-writer: the waiting run reads these events
        and commits the matching operation transition itself.
        """
        if decision not in ("granted", "denied", "revoked"):
            raise InvalidSnapshot("Approval decisions are granted, denied or revoked")
        if approval_id is not None and (type(approval_id) is not str
                                        or not approval_id.startswith("approval-")):
            raise InvalidSnapshot("Approvals are named approval-…")
        if reason is not None and (type(reason) is not str or not 1 <= len(reason) <= 2048):
            raise InvalidSnapshot("Denial reasons are 1–2048 characters")
        request = {"operation": "decide_approval", "task_id": task_id,
                   "approval_id": approval_id, "decision": decision, "reason": reason}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if json.loads(row["config"]).get("fixture") != "agent" or row["session_id"] is None:
                raise Conflict("Only a bound agent session carries approvals")
            session = self.database.get(row["session_id"])
            waiting = {op["approval_ref"]: op for op in session["metadata"]["operations"]
                       if op["state"] == "awaiting_approval"}
            if approval_id is None:
                if not waiting:
                    raise NotFound("No pending approvals")
                if len(waiting) != 1:
                    raise Conflict("Name --approval; %d approvals are pending" % len(waiting))
                approval_id = next(iter(waiting))
            current = self._approval_decisions(db, task_id).get(approval_id)
            if decision == "revoked":
                if current is None or current["decision"] != "granted":
                    raise Conflict("Only a granted approval can be revoked")
                if approval_id not in waiting:
                    raise Conflict("The granted approval was already consumed")
            else:
                if current is not None:
                    raise Conflict("Approval %s was already decided" % approval_id)
                if approval_id not in waiting:
                    raise NotFound("No pending approval %s" % approval_id)
            operation = waiting[approval_id]
            # Bind the decision to who decided and the exact arguments the
            # grant covers — the digest makes a changed proposal visibly not
            # the approved action.
            try:
                decided_by = getpass.getuser() or "unknown"
            except Exception:
                decided_by = "unknown"
            arguments_digest = hashlib.sha256(self.database.get_artifact(
                row["session_id"], operation["arguments_ref"])).hexdigest()
            # The policy is pinned at session create, so the ref records
            # which policy version the decision was taken under.
            self._event(db, task_id, "approval.decision",
                        extra={"approval": {"id": approval_id, "decision": decision,
                                            "reason": reason, "decided_by": decided_by,
                                            "operation_id": operation["operation_id"],
                                            "arguments_sha256": arguments_digest,
                                            "policy_ref": session["metadata"]["policy_ref"]}})
            snapshot = self._snapshot(self._row(db, task_id))
            return self._receipt(db, idempotency_key, digest, snapshot)

    def approval_decisions(self, task_id):
        """approval_id → {decision, reason} from recorded approval.decision events."""
        with self.database._transaction() as db:
            return self._approval_decisions(db, task_id)

    def swap_model(self, task_id, to_profile, *, expected_epoch=None,
                   credential=None, idempotency_key):
        """Record a durable model-switch request on the bound session.

        The session stays single-writer: the owning run consumes the
        request at a turn boundary and commits the coordinator phases.
        `expected_epoch` binds the caller's view — a stale guard conflicts.
        `credential` names the target profile's credential; omitted means
        the run's configured credential also serves the target.
        """
        if type(to_profile) is not str or not to_profile:
            raise InvalidSnapshot("swap-model needs a target model profile")
        if expected_epoch is not None:
            _integer(expected_epoch, 0, 2**53 - 1, "Expected model epoch")
        request = {"operation": "swap_model", "task_id": task_id,
                   "to_profile": to_profile, "expected_epoch": expected_epoch,
                   "credential": credential}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if json.loads(row["config"]).get("fixture") != "agent" or row["session_id"] is None:
                raise Conflict("Only a bound agent session can switch models")
            session = self.database.get(row["session_id"])
            swap = session["metadata"]["swap"]
            if swap is not None and swap["status"] in (
                    "requested", "draining", "preparing", "committed"):
                raise Conflict("A model switch already holds the slot")
            if expected_epoch is not None and expected_epoch != session["model_epoch"]:
                raise Conflict("Model epoch changed")
            if session["metadata"]["model_profile_ref"]["id"] == to_profile:
                raise Conflict("The session already binds that model profile")
            if self._pending_swap(db, task_id) is not None:
                raise Conflict("A switch request is already pending")
            swap_id = "swap-" + uuid.uuid4().hex
            self._event(db, task_id, "model.swap",
                        extra={"swap": {"id": swap_id, "to_profile": to_profile,
                                        "expected_epoch": expected_epoch,
                                        "credential": credential,
                                        "from_epoch": session["model_epoch"]}})
            snapshot = self._snapshot(self._row(db, task_id))
            return self._receipt(db, idempotency_key, digest, snapshot)

    def record_swap_outcome(self, task_id, owner, swap_id, swap_record, *,
                            expected_generation=None):
        """The owning run records a swap's terminal outcome as task evidence."""
        with self.database._transaction(write=True) as db:
            self._owned(db, task_id, owner, expected_generation=expected_generation)
            self._event(db, task_id, "model.swap.settled",
                        extra={"swap": dict(swap_record, of=swap_id)})

    def pending_swap(self, task_id):
        """The newest unconsumed model.swap request, or None."""
        with self.database._transaction() as db:
            return self._pending_swap(db, task_id)

    def record_verification(self, task_id, candidate, *, expected_version):
        """Record a captured candidate and its check evidence atomically.

        The compare-and-set on the task version is the race guard: a run
        resumed mid-verify bumps the version, this write conflicts, and
        the stale evidence is discarded rather than bound to new work.
        """
        with self.database._transaction(write=True) as db:
            row = self._row(db, task_id)
            if row["version"] != expected_version:
                raise Conflict("The task changed while verification ran")
            db.execute("UPDATE runtime_tasks SET candidate = ?, version = version + 1 "
                       "WHERE task_id = ?", (canonical_json(candidate), task_id))
            self._event(db, task_id, "verification.settled",
                        extra={"candidate": {"id": candidate["candidate_id"],
                                             "tree": candidate["tree"],
                                             "state": candidate["verification_state"]}})
            # New evidence replaces the candidate an acceptance bound to;
            # the decision survives as invalidated history in one commit.
            self._invalidate_acceptance(db, task_id, "candidate_replaced")

    def _invalidate_acceptance(self, db, task_id, reason):
        """Flip an accepted decision to invalidated inside its caller's
        transaction; unaccepted or already-invalidated records stay put."""
        row = self._row(db, task_id)
        if not row["acceptance"]:
            return
        acceptance = json.loads(row["acceptance"])
        if acceptance["state"] != "accepted":
            return
        acceptance = dict(acceptance, state="invalidated",
                          invalidated_at=_now(), invalidation_reason=reason)
        db.execute("UPDATE runtime_tasks SET acceptance = ? WHERE task_id = ?",
                   (canonical_json(acceptance), task_id))
        self._event(db, task_id, "acceptance.invalidated",
                    extra={"acceptance": {"id": acceptance["decision_id"],
                                          "candidate_id": acceptance["candidate_id"],
                                          "reason": reason}})

    def record_acceptance(self, task_id, acceptance, *, expected_version):
        """Commit a user acceptance bound to the named candidate.

        The version compare-and-set is the same race guard as
        record_verification: a task that moved mid-review conflicts and
        the decision is not recorded against newer work.
        """
        with self.database._transaction(write=True) as db:
            row = self._row(db, task_id)
            if row["version"] != expected_version:
                raise Conflict("The task changed while acceptance was recorded")
            db.execute("UPDATE runtime_tasks SET acceptance = ?, version = version + 1 "
                       "WHERE task_id = ?", (canonical_json(acceptance), task_id))
            self._event(db, task_id, "acceptance.decided",
                        extra={"acceptance": {"id": acceptance["decision_id"],
                                              "candidate_id": acceptance["candidate_id"],
                                              "state": "accepted"}})

    def record_export(self, task_id, export, *, expected_version):
        """Record that an export bundle was written, version-fenced.

        Export does not change task content, but the bump keeps an export
        racing a resume or re-verification honest: only one commits, and
        the loser sees a moved task instead of an ambiguous record.
        """
        with self.database._transaction(write=True) as db:
            row = self._row(db, task_id)
            if row["version"] != expected_version:
                raise Conflict("The task changed while the export was written")
            db.execute("UPDATE runtime_tasks SET version = version + 1 "
                       "WHERE task_id = ?", (task_id,))
            self._event(db, task_id, "export.written",
                        extra={"export": export})

    def swap_request(self, task_id, swap_id):
        """The recorded model.swap request for one swap id, or None."""
        with self.database._transaction() as db:
            for (body,) in db.execute(
                    "SELECT body FROM runtime_events WHERE task_id = ? ORDER BY sequence",
                    (task_id,)):
                event = json.loads(body)
                swap = event["payload"].get("swap")
                if (event["type"] == "model.swap" and type(swap) is dict
                        and swap.get("id") == swap_id):
                    return swap
            return None

    def record_swap_resolve(self, task_id, owner, swap_id, from_status, action, *,
                            expected_generation=None):
        """The owning run records a swap recovery decision as task evidence."""
        with self.database._transaction(write=True) as db:
            self._owned(db, task_id, owner, expected_generation=expected_generation)
            self._event(db, task_id, "model.swap.resolved",
                        extra={"swap": {"of": swap_id, "from_status": from_status,
                                        "action": action}})

    @staticmethod
    def _pending_swap(db, task_id):
        request = None
        for (body,) in db.execute(
                "SELECT body FROM runtime_events WHERE task_id = ? ORDER BY sequence",
                (task_id,)):
            event = json.loads(body)
            swap = event["payload"].get("swap")
            if type(swap) is not dict:
                continue
            if event["type"] == "model.swap":
                request = swap
            elif (event["type"] == "model.swap.settled" and request is not None
                  and swap.get("of") == request["id"]):
                request = None
        return request

    @staticmethod
    def _approval_decisions(db, task_id):
        decisions = {}
        for (body,) in db.execute(
                "SELECT body FROM runtime_events WHERE task_id = ? ORDER BY sequence",
                (task_id,)):
            event = json.loads(body)
            approval = event["payload"].get("approval")
            if event["type"] == "approval.decision" and type(approval) is dict:
                decisions[approval["id"]] = {"decision": approval["decision"],
                                             "reason": approval.get("reason"),
                                             "decided_at": event["timestamp"]}
        return decisions

    # Reasons a settled agent run can resume from: each is an external
    # condition that may now be resolved. Everything else is final.
    RESUMABLE_REASONS = ("awaiting_approval", "usage_limit", "authentication_required",
                         "paused")

    def resume(self, task_id, *, idempotency_key):
        """Requeue a settled agent run against its committed session.

        The session keeps its original run binding (run_id is immutable
        there); resume starts a new run attempt on the same task, and the
        run.resume event records the from→to mapping. The new run reloads
        the bound session — parked proposals and recorded decisions are
        consumed by the gate, never replayed blindly.
        """
        request = {"operation": "resume", "task_id": task_id}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if row["purged"] is not None:
                raise Conflict("A purged task retains no runnable content")
            fixture = json.loads(row["config"]).get("fixture")
            if fixture in ("claude", "codex"):
                # An external agent has no resumable session — resume
                # re-executes the task request under a fresh attempt.
                if row["state"] != "interrupted":
                    raise Conflict("Only an interrupted external-agent run can be resumed")
                if row["session_id"] is not None:
                    # A pre-adapter task bound to a diagnostic session cannot
                    # take a new run_id without breaking session identity.
                    raise Conflict("This external-agent run's session binding predates resume support")
            elif fixture != "agent":
                raise Conflict("Only agent runs resume against their session")
            if row["state"] not in ("finished", "failed", "interrupted"):
                raise Conflict("Only a settled agent run can be resumed")
            if fixture == "agent" and row["session_id"] is None:
                raise Conflict("This settled run has no resumable session state")
            if fixture == "agent" and row["reason"] not in self.RESUMABLE_REASONS:
                if row["state"] != "interrupted":
                    raise Conflict("This settled run has no resumable session state")
                # An interrupted run resumes only when every operation sits
                # at a safe boundary. Anything between authorized and
                # terminal is an uncertain effect never silently replayed.
                session = self.database.get(row["session_id"])
                mid = [op["operation_id"]
                       for op in session["metadata"]["operations"]
                       if op["state"] in ("authorized", "dispatched", "running")]
                if mid:
                    raise Conflict(
                        "Resume refuses to replay %d uncertain effect(s)" % len(mid))
            run_id = _id("run")
            db.execute("""UPDATE runtime_tasks SET version = version + 1,
                state = 'queued', reason = 'resume_queued', run_id = ?, launch_id = ?,
                owner = NULL, supervisor_pid = NULL, owner_generation = 0,
                process_pid = NULL, exit_code = NULL, candidate = NULL
                WHERE task_id = ?""",
                       (run_id, _id("launch"), task_id))
            self._event(db, task_id, "run.resume", extra={"resume": {
                "from_run_id": row["run_id"], "to_run_id": run_id,
                "from_reason": row["reason"]}})
            # A new run attempt makes the old candidate's evidence stale:
            # the candidate column clears above and a recorded acceptance
            # invalidates in the same commit, before any dispatch.
            self._invalidate_acceptance(db, task_id, "new_run")
            return self._receipt(db, idempotency_key, digest, self._snapshot(self._row(db, task_id)))

    RETRY_FEEDBACK_MARKER = "\n\n--- Verification failure feedback ---\n"

    def retry_for_fix(self, task_id, feedback, *, idempotency_key):
        """Requeue a finished task whose verification failed, reusing its worktree.

        Preserves all prior edits in the bound workspace and keeps `base_revision`
        unchanged so the final diff covers every fix from the original base.
        """
        if type(feedback) is not str or not feedback.strip() or len(feedback) > 8192:
            raise InvalidSnapshot("Retry feedback must be 1-8192 characters of text")
        clean_feedback = feedback.strip()
        request = {"operation": "retry_for_fix", "task_id": task_id, "feedback": clean_feedback}
        # First check replay / eligibility cleanly before appending any session message.
        with self.database._transaction(write=False) as db:
            _, existing = self._request(db, idempotency_key, request)
            if existing is not None:
                return existing
            row = self._row(db, task_id)
            if row["purged"] is not None:
                raise Conflict("A purged task retains no runnable content")
            config = json.loads(row["config"])
            fixture = config.get("fixture")
            if fixture not in ("claude", "codex", "agent"):
                raise Conflict("Only agent, claude, or codex tasks support verification retry")
            if row["state"] != "finished":
                raise Conflict("Verification retry requires a finished task")
            candidate = json.loads(row["candidate"]) if row["candidate"] else None
            if candidate is None or candidate.get("verification_state") == "passed":
                raise Conflict("Verification retry requires a failed verification candidate")
            session_id = row["session_id"]

        if fixture == "agent":
            if session_id is None:
                raise Conflict("This agent task has no session to continue")
            from .session_inference import append_user_message
            append_user_message(
                self.database,
                session_id,
                clean_feedback,
                source_id="verification-feedback",
                idempotency_key="retry-feedback-" + idempotency_key,
            )

        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if row["purged"] is not None:
                raise Conflict("A purged task retains no runnable content")
            if row["state"] != "finished":
                raise Conflict("Verification retry requires a finished task")
            candidate = json.loads(row["candidate"]) if row["candidate"] else None
            if candidate is None or candidate.get("verification_state") == "passed":
                raise Conflict("Verification retry requires a failed verification candidate")
            config = json.loads(row["config"])
            fixture = config.get("fixture")
            if fixture in ("claude", "codex"):
                description = config.get("task_description") or ""
                if description and config["task"].startswith(description):
                    original_task = description + config["task"][len(description):].split(
                        self.RETRY_FEEDBACK_MARKER, 1
                    )[0]
                    room = MAX_TASK_CHARS - len(self.RETRY_FEEDBACK_MARKER) - len(description)
                    if room < 1:
                        raise InvalidSnapshot("The unchanged request leaves no room for retry feedback")
                    clean_feedback = clean_feedback[:room]
                    if len(original_task) + len(self.RETRY_FEEDBACK_MARKER) + len(clean_feedback) > MAX_TASK_CHARS:
                        original_task = description
                else:
                    original_task = config["task"].split(self.RETRY_FEEDBACK_MARKER, 1)[0]
                budget = MAX_TASK_CHARS - len(self.RETRY_FEEDBACK_MARKER) - len(clean_feedback)
                updated_task = original_task[:budget] + self.RETRY_FEEDBACK_MARKER + clean_feedback
                config = dict(config, task=updated_task)
            run_id = _id("run")
            db.execute("""UPDATE runtime_tasks SET version = version + 1,
                config = ?, state = 'queued', reason = 'resume_queued', run_id = ?, launch_id = ?,
                owner = NULL, supervisor_pid = NULL, owner_generation = 0,
                process_pid = NULL, exit_code = NULL, candidate = NULL
                WHERE task_id = ?""",
                       (canonical_json(config), run_id, _id("launch"), task_id))
            self._event(db, task_id, "run.resume", extra={"resume": {
                "from_run_id": row["run_id"], "to_run_id": run_id,
                "from_reason": row["reason"]}})
            self._invalidate_acceptance(db, task_id, "new_run")
            return self._receipt(db, idempotency_key, digest, self._snapshot(self._row(db, task_id)))

    def purge(self, task_id, *, idempotency_key):
        """Delete a settled task's retained content; keep only the tombstone.

        O2 accounting: every reference inside the store is deleted with the
        content it names — events, session documents, artifacts, output —
        so nothing dangles. `runtime_requests` idempotency keys stay: an
        expired mutation key must remain recognizable, never recreatable
        as new work. The task row survives as a tombstone (purged
        timestamp); run_id/launch_id uniqueness is preserved forever.
        """
        request = {"operation": "purge", "task_id": task_id}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if row["purged"] is not None:
                raise Conflict("This task is already purged")
            if row["state"] not in TERMINAL:
                raise Conflict("Only a settled task can be purged")
            workspace = json.loads(row["workspace"]) if row["workspace"] else None
            if workspace is not None:
                cleanup = workspace.get("cleanup")
                if cleanup is None or cleanup["state"] != "removed":
                    raise Conflict("A retained workspace must be cleaned up before purge")
            counts = {}
            counts["events"] = db.execute(
                "SELECT COUNT(*) FROM runtime_events WHERE task_id = ?",
                (task_id,)).fetchone()[0]
            counts["output_bytes"] = len(row["output"])
            session_id = row["session_id"]
            # Foreign keys are enforced: children delete before parents, and
            # the tombstone unlinks its session before the session rows go.
            if session_id is not None:
                counts["artifacts"] = db.execute(
                    "SELECT COUNT(*) FROM artifacts WHERE session_id = ?",
                    (session_id,)).fetchone()[0]
                counts["snapshots"] = db.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE session_id = ?",
                    (session_id,)).fetchone()[0]
            else:
                counts.update(artifacts=0, snapshots=0)
            db.execute("DELETE FROM runtime_session_events WHERE task_id = ?",
                       (task_id,))
            db.execute("DELETE FROM runtime_events WHERE task_id = ?", (task_id,))
            db.execute("UPDATE runtime_tasks SET session_id = NULL WHERE task_id = ?",
                       (task_id,))
            if session_id is not None:
                # requests → events → snapshots → sessions is the reference
                # chain; children delete first.
                for table in ("requests", "events", "artifacts", "snapshots",
                              "sessions"):
                    db.execute("DELETE FROM %s WHERE session_id = ?" % table,
                               (session_id,))
            db.execute("""UPDATE runtime_tasks SET version = version + 1,
                sequence = 0, owner = NULL, supervisor_pid = NULL,
                owner_generation = 0, process_pid = NULL,
                output = X'', output_total = 0, candidate = NULL,
                acceptance = NULL, process_resources = '[]',
                terminal = NULL, purged = ?, updated_at = ?
                WHERE task_id = ?""", (_now(), _now(), task_id))
            # The deleted history keeps a single marker: attach on the
            # tombstone replays this event instead of silent emptiness.
            self._event(db, task_id, "task.purged", extra={"purged": counts})
            snapshot = self._snapshot(self._row(db, task_id))
            # The deletion accounting is part of the stored receipt — a replay
            # reports the same counts rather than re-deriving them.
            receipt = {"operation_id": _id("control"), "snapshot": snapshot,
                       "purged": counts}
            db.execute("INSERT INTO runtime_requests VALUES (?, ?, ?)",
                       (idempotency_key, digest, canonical_json(receipt)))
            return receipt

    def pause(self, task_id, *, idempotency_key):
        """Record a durable pause request for a live or queued agent run.

        The request is task-control evidence only — the owning run consumes
        it at a turn boundary and settles `finished`/`paused` (resumable).
        A queued run carries the request into its attempt and parks before
        its first turn. Counter, terminal and external-agent fixtures have
        no internal safe boundary, so pausing them is refused rather than
        approximated by a kill.
        """
        request = {"operation": "pause", "task_id": task_id}
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, request)
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if row["purged"] is not None:
                raise Conflict("A purged task retains no runnable content")
            if json.loads(row["config"]).get("fixture") != "agent":
                raise Conflict("Safe-boundary pause is only supported for agent runs")
            if row["state"] != "queued" and row["state"] not in ACTIVE:
                raise Conflict("Only a live or queued agent run can be paused")
            db.execute("UPDATE runtime_tasks SET version = version + 1 WHERE task_id = ?",
                       (task_id,))
            self._event(db, task_id, "pause.requested")
            return self._receipt(db, idempotency_key, digest,
                                 self._snapshot(self._row(db, task_id)))

    def pause_pending(self, task_id, run_id):
        """Whether an unconsumed pause request stands for this run attempt.

        A request binds the run_id live when it was recorded: a resumed
        attempt starts unpaused, matching the replay-conservative rule that
        a fresh run never silently re-applies a prior attempt's control.
        """
        with self.database._transaction() as db:
            row = self._row(db, task_id)
            if row["state"] != "queued" and row["state"] not in ACTIVE:
                return False
            for record in db.execute(
                    "SELECT body FROM runtime_events WHERE task_id = ? ORDER BY sequence",
                    (task_id,)).fetchall():
                event = json.loads(record["body"])
                if (event["type"] == "pause.requested"
                        and event["run_id"] == run_id):
                    return True
            return False

    def cancel(self, task_id, *, idempotency_key):
        with self.database._transaction(write=True) as db:
            digest, receipt = self._request(db, idempotency_key, {"operation": "cancel", "task_id": task_id})
            if receipt is not None:
                return receipt
            row = self._row(db, task_id)
            if row["state"] == "queued":
                snapshot = self._transition(db, task_id, "cancelled", "cancelled_before_launch", "run.cancelled")
            elif row["state"] in ("starting", "running"):
                snapshot = self._transition(db, task_id, "stopping", "cancellation_requested", "cancel.requested")
            else:
                snapshot = self._snapshot(row)
            return self._receipt(db, idempotency_key, digest, snapshot)

    def record_external_result(self, task_id, owner, record, *, expected_generation=None):
        """Durably record the external adapter's normalized result payload."""
        if type(record) is not dict:
            raise InvalidSnapshot("Expected an adapter result record")
        with self.database._transaction(write=True) as db:
            self._owned(db, task_id, owner, expected_generation=expected_generation)
            db.execute("UPDATE runtime_tasks SET version = version + 1 "
                       "WHERE task_id = ?", (task_id,))
            self._event(db, task_id, "external_agent.settled",
                        extra={"adapter": record})
            return self._snapshot(self._row(db, task_id))

    def external_result(self, task_id):
        """Read the latest adapter verdict for the current attempt, if it exists."""
        with self.database._transaction() as db:
            row = self._row(db, task_id)
            for record in db.execute(
                    "SELECT body FROM runtime_events WHERE task_id = ? ORDER BY sequence DESC",
                    (task_id,)):
                event = json.loads(record[0])
                if event["run_id"] != row["run_id"]:
                    break
                if event["type"] == "external_agent.settled":
                    return event["payload"]["adapter"]
                if event["type"] == "run.started":
                    break
        return {}

    def finish(self, task_id, owner, exit_code, *, failure=None,
               expected_generation=None, success_reason=None):
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            self._require_settled_processes(row)
            # A recorded cancellation outranks an ambiguous adapter verdict:
            # the child was asked to stop; its exit evidence is not an error.
            if row["state"] == "stopping":
                state, reason = "cancelled", "fixture_termination_confirmed"
            elif failure:
                state, reason = "failed", failure
            elif exit_code == 0:
                state = "finished"
                reason = success_reason or "fixture_exited_verification_unavailable"
            else:
                state, reason = "failed", "fixture_exit_failure"
            return self._transition(db, task_id, state, reason, "run." + state, exit_code=exit_code)

    def interrupt(self, task_id, reason="supervisor_owner_lost"):
        """Reconcile owner loss after acquiring the run lock, before any claim."""
        with self.database._transaction(write=True) as db:
            row = self._row(db, task_id)
            return self._interrupt(db, task_id, row, reason)

    def interrupt_owned(self, task_id, owner, reason, *, expected_generation):
        """A claimed supervisor may interrupt only its original active ownership."""
        # Unlike observer reconciliation, this path must never omit fencing.
        _integer(expected_generation, 1, 2**53 - 1, "Expected owner generation")
        with self.database._transaction(write=True) as db:
            row = self._owned(db, task_id, owner, expected_generation=expected_generation)
            return self._interrupt(db, task_id, row, reason)

    def _interrupt(self, db, task_id, row, reason):
        if row["state"] in ACTIVE:
            self._interrupt_processes(db, task_id, row, reason)
            workspace = json.loads(row["workspace"]) if row["workspace"] else None
            if workspace and workspace["state"] == "preparing":
                workspace.update(state="interrupted", error_code=reason,
                                 error_message="Workspace preparation lost its supervisor; automatic replay is blocked")
                self._workspace_update(db, task_id, workspace, "workspace.interrupted")
            return self._transition(db, task_id, "interrupted", reason, "run.interrupted")
        return self._snapshot(row)

    def events_after(self, task_id, cursor, limit=100):
        self._cursor(cursor, task_id, "task_control", "sequence")
        _integer(limit, 1, 1000, "Limit")
        with self.database._transaction() as db:
            row = self._row(db, task_id)
            after = cursor["sequence"]
            if after > row["sequence"]:
                raise Conflict("Task cursor is ahead of retained history")
            events = [json.loads(r[0]) for r in db.execute(
                "SELECT body FROM runtime_events WHERE task_id = ? AND sequence > ? ORDER BY sequence LIMIT ?",
                (task_id, after, limit))]
            next_cursor = dict(cursor, sequence=events[-1]["sequence"] if events else after)
            return {"events": events, "cursor": next_cursor,
                    "has_more": next_cursor["sequence"] < row["sequence"]}

    @staticmethod
    def _cursor(cursor, task_id, stream, counter):
        if (type(cursor) is not dict or set(cursor) != {"stream", "task_id", counter}
                or cursor["stream"] != stream or cursor["task_id"] != task_id):
            raise InvalidSnapshot("Cursor namespace or task does not match")
        _integer(cursor[counter], 0, 2**53 - 1, "Cursor")

    def output_after(self, task_id, cursor, limit=65536):
        _integer(limit, 1, 65536, "Output page size")
        with self.database._transaction() as db:
            row = self._row(db, task_id)
            if row["terminal"] is not None:
                return self.terminals.output_after(task_id, cursor, limit)
            self._cursor(cursor, task_id, "fixture_output", "offset")
            offset = cursor["offset"]
            if offset > len(row["output"]):
                raise Conflict("Output cursor is ahead of retained output")
            data = row["output"][offset:offset + limit]
            end = offset + len(data)
            return {"encoding": "base64", "data": base64.b64encode(data).decode("ascii"),
                    "cursor": dict(cursor, offset=end), "has_more": end < len(row["output"]),
                    "retained_bytes": len(row["output"]), "observed_bytes": row["output_total"],
                    "truncated": row["output_total"] > len(row["output"])}
