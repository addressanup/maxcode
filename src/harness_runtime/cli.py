"""One-shot JSON CLI for the diagnostic Foundation slice."""

import argparse
import json
import os
import platform
import sqlite3
import sys
import time
from pathlib import Path

from harness_state import (Conflict, IncompatibleStore, InvalidSnapshot,
                           NotFound, StateError)
from harness_state.store import DATABASE_VERSION

from . import VERSION
from .control import Runtime, default_state_directory, external_binary, state_directory
from .credentials import (PROVIDERS, CredentialUnavailable, add_key, add_local,
                          describe as credential_describe,
                          remove as remove_credential, status as credential_status)
from .inference import admit as infer_admit
from .providers import ProviderError, probe as providers_probe
from .git_workspace import GitInterrupted, Git, Workspaces, WorkspaceError, WorkspaceUnsupported, workspace_request
from .linux_scope import ScopeUnavailable, capability as linux_scope_capability, require_available
from .native_service import preflight as service_preflight
from .release_verify import ReleaseError, ReleaseKeyMissing
from .resource_limits import (ResourceLimitUnavailable, capability as resource_limit_capability,
                              parse_required_limits, require_limits)
from .sandbox import (SandboxUnavailable, capability as sandbox_capability,
                      require_sandbox, self_check as sandbox_self_check)
from .service import SUPERVISOR_UNITS, run_service, service_status
from .service_install import install as install_service, installation, uninstall as uninstall_service
from .store import RUNTIME_FORMAT, TERMINAL, fixture_config, validate_max_active
from .launchd_jobs import require_available as require_supervisor_jobs
from .systemd_units import (SupervisorUnitStateUnknown, SupervisorUnitsUnavailable,
                            require_available as require_supervisor_units)
from .terminal_state import (TerminalUnavailable, capability as terminal_capability, decode_input,
                             require_available as require_terminal, terminal_config)
from .xcode import XcodeUnavailable, capability as xcode_capability, require_available as require_xcode
from .workspace_cleanup import CleanupPreview
from .workspace_apply import CleanupApply, CleanupUnconfirmed, validate_plan_id


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise InvalidSnapshot(message)


class RequiredLimits(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise InvalidSnapshot("--require-limits may only be supplied once")
        setattr(namespace, self.dest, values)


def parser():
    root = Parser(description="Local coding harness with persistent tasks, supervised agents and verification.",
                  epilog="Example: harness run --fixture counter --idempotency-key demo-1")
    root.add_argument("--version", action="version", version="harness " + VERSION)
    root.add_argument("--state-dir",
                      help="Private runtime directory (default: $XDG_STATE_HOME/maxcode or ~/.local/state/maxcode)")
    sub = root.add_subparsers(dest="command", required=True, parser_class=Parser)
    init = sub.add_parser("init", help="Configure a project without replacing existing files",
                          epilog="Example: harness init --guidance AGENTS.md")
    init.add_argument("directory", nargs="?",
                      help="Project root (default: current directory)")
    init.add_argument("--guidance", action="append", default=[],
                      metavar="PATH",
                      help="Adopt a guidance file with digest-bound provenance (repeatable)")
    run = sub.add_parser("run", help="Submit a diagnostic process or a session-driven agent run",
                         epilog="Example: harness run --fixture counter --steps 50 --idempotency-key demo-2")
    run.add_argument("--fixture", choices=["counter", "terminal", "agent", "claude", "codex", "xcode"], required=True)
    run.add_argument("--steps", type=int, default=10)
    run.add_argument("--interval-ms", type=int, default=100)
    run.add_argument("--model", help="Agent fixture: a pinned model profile such as gpt-6.1-sol")
    run.add_argument("--credential", help="Agent fixture: the cred-… profile from auth status")
    run.add_argument("--task", help="Agent fixture: the task text (or --task-file)")
    run.add_argument("--task-file", help="Agent fixture: read the task text from a file; '-' reads stdin")
    run.add_argument("--instructions", help="Agent fixture: JSON file of instruction records "
                     "[{\"authority\": \"system|developer\", \"text\": …}]; '-' reads stdin; "
                     "default is a minimal coding-agent instruction")
    run.add_argument("--context", action="append", default=[], metavar="PATH",
                     help="Agent fixture: include a file's content as untrusted "
                          "context with digest provenance (repeatable; resolves "
                          "inside --repository or the current directory)")
    run.add_argument("--tools", help="Agent fixture: JSON file of tool declarations "
                     "[{\"name\": …, \"description\": …, \"parameters\": {…}}]; '-' reads stdin")
    run.add_argument("--policy", help="Agent fixture: JSON gate policy "
                     "{\"read_root\": …, \"requires_approval\": […]}; '-' reads stdin")
    run.add_argument("--max-steps", type=int, default=16,
                     help="Agent fixture: bound committed model turns to 1–64 (default 16)")
    run.add_argument("--lifetime-seconds", type=int, default=30, help="Terminal fixture lifetime, 1–60 seconds")
    run.add_argument("--claude-binary", help="Claude fixture: explicit claude binary path (default: PATH lookup)")
    run.add_argument("--codex-binary", help="Codex fixture: explicit codex binary path (default: PATH lookup)")
    run.add_argument("--timeout-seconds", type=int, default=600,
                     help="External-agent fixture: bound the run to 1–3600 seconds (default 600)")
    run.add_argument("--output-limit", type=int, default=65536, help="Retain the first N output bytes")
    run.add_argument("--require-limits", type=parse_required_limits, action=RequiredLimits,
                     help="Mandatory JSON cpu_time_ms, memory_bytes, disk_bytes or processes limits; currently unsupported")
    run.add_argument("--idempotency-key", required=True)
    run.add_argument("--enqueue", action="store_true", help="Submit without client dispatch; a running service may start it")
    run.add_argument("--sandbox", action="store_true", help="Run the fixture inside the OS sandbox; exit 8 if unavailable")
    run.add_argument("--wait-seconds", type=int, default=0, help="Wait 0–120 seconds; timeout never cancels")
    run.add_argument("--repository", help="Local repository for a retained, task-specific Git worktree")
    run.add_argument("--base-revision", help="Full commit ID (default: HEAD observed during preparation)")
    run.add_argument("--contract",
                     help="Agent fixture: completion contract JSON file or '-' for stdin; "
                          "{\"checks\": [{\"id\": …, \"argv\": […]}]} — nonempty, runs inside a "
                          "disposable copy of the captured candidate")
    run.add_argument("--process-scope", choices=["direct-child", "linux-subreaper"], default="direct-child",
                     help="Linux subreaper mode drains descendants after each command; it is not isolation")
    tasks = sub.add_parser("tasks", help="Page through diagnostic tasks, newest first", epilog="Example: harness tasks --limit 20")
    tasks.add_argument("--limit", type=int, default=100)
    tasks.add_argument("--cursor", type=json.loads, help="JSON task_list cursor returned by an earlier tasks call")
    status = sub.add_parser("status", help="Inspect and reconcile one task", epilog="Example: harness status TASK_ID")
    status.add_argument("task_id")
    attach = sub.add_parser("attach", help="Reconnect and read retained events/output",
                            epilog="Example: harness attach TASK_ID --wait-seconds 5")
    attach.add_argument("task_id")
    attach.add_argument("--wait-seconds", type=int, default=5, help="Finite wait, 0–120 seconds (default: 5)")
    attach.add_argument("--cursor", type=json.loads, help="JSON task_control cursor returned by an earlier attach")
    attach.add_argument("--output-cursor", type=json.loads, help="JSON fixture_output cursor from an earlier attach")
    cancel = sub.add_parser("cancel", help="Request termination of an owned diagnostic process",
                            epilog="Example: harness cancel TASK_ID --idempotency-key stop-1 --wait-seconds 5")
    cancel.add_argument("task_id")
    cancel.add_argument("--idempotency-key", required=True)
    cancel.add_argument("--wait-seconds", type=int, default=0)
    for name, summary in (("approve", "Grant a pending tool approval for an agent run"),
                          ("deny", "Deny a pending tool approval; the model sees the reason"),
                          ("revoke", "Revoke an unconsumed grant before it dispatches")):
        command_parser = sub.add_parser(
            name, help=summary, epilog="Example: harness %s TASK_ID --idempotency-key dec-1" % name)
        command_parser.add_argument("task_id")
        command_parser.add_argument("--approval",
                                    help="approval-… id; required when several are pending")
        command_parser.add_argument("--reason", help="Note the model observes with the decision")
        command_parser.add_argument("--idempotency-key", required=True)
    pause = sub.add_parser("pause", help="Request a confirmed safe-boundary pause for an agent run",
                           epilog="Example: harness pause TASK_ID --idempotency-key pause-1")
    pause.add_argument("task_id")
    pause.add_argument("--idempotency-key", required=True)
    resume = sub.add_parser("resume", help="Requeue a settled agent run against its committed session",
                            epilog="Example: harness resume TASK_ID --idempotency-key resume-1")
    resume.add_argument("task_id")
    resume.add_argument("--idempotency-key", required=True)
    swap_model = sub.add_parser(
        "swap-model", help="Request a durable model switch on a bound agent session",
        epilog="Example: harness swap-model TASK_ID --to claude-haiku-5.5 --idempotency-key sw-1")
    swap_model.add_argument("task_id")
    swap_model.add_argument("--to", required=True, metavar="MODEL_PROFILE",
                            help="Target evaluated model profile")
    swap_model.add_argument("--expect-epoch", type=int,
                            help="Refuse if the session's model epoch no longer matches")
    swap_model.add_argument("--credential",
                            help="Target profile's credential profile (defaults to the run's)")
    swap_model.add_argument("--wait-seconds", type=int, default=0,
                            help="Wait 0–120 seconds for the switch to settle; timeout never cancels")
    swap_model.add_argument("--idempotency-key", required=True)
    terminal_input = sub.add_parser("input", help="Queue explicit bounded user bytes for a diagnostic terminal",
                                    epilog="Read run, terminal and owner generation from status; input never reads stdin.")
    terminal_input.add_argument("task_id")
    terminal_input.add_argument("--run-id", required=True)
    terminal_input.add_argument("--terminal-id", required=True)
    terminal_input.add_argument("--owner-generation", type=int, required=True)
    terminal_input.add_argument("--data-base64", required=True, help="Canonical base64 for 1–4096 bytes")
    terminal_input.add_argument("--idempotency-key", required=True)
    diff = sub.add_parser("diff", help="Inspect tracked changes against the recorded workspace base",
                          epilog="Example: harness diff TASK_ID")
    diff.add_argument("task_id")
    verify = sub.add_parser(
        "verify", help="Capture the workspace candidate and run the task's declared checks",
        epilog="Example: harness verify TASK_ID — exit 4 on a completed failing check, 12 when evidence is unresolved")
    verify.add_argument("task_id")
    accept = sub.add_parser(
        "accept", help="Record user acceptance of the named verified candidate; never merges or publishes",
        epilog="Example: harness accept TASK_ID --candidate candidate-…")
    accept.add_argument("task_id")
    accept.add_argument("--candidate", required=True,
                        help="The candidate_id this acceptance binds; a moved task or drifted worktree conflicts")
    export = sub.add_parser(
        "export", help="Write the accepted task's redacted result record and patch locally",
        epilog="Example: harness export TASK_ID --to ./out — refuses a non-empty destination")
    export.add_argument("task_id")
    export.add_argument("--to", required=True,
                        help="Destination directory; must be absent or empty")
    purge = sub.add_parser(
        "purge", help="Delete a settled task's retained content, keeping its tombstone",
        epilog="Example: harness purge TASK_ID --idempotency-key purge-1")
    purge.add_argument("task_id")
    purge.add_argument("--idempotency-key", required=True)
    workspace = sub.add_parser("workspace", help="Inspect a retained Git workspace",
                               epilog="Example: harness workspace inspect TASK_ID")
    workspace_sub = workspace.add_subparsers(dest="workspace_command", required=True, parser_class=Parser)
    inspect = workspace_sub.add_parser("inspect", help="Validate workspace identity and read Git status",
                                       epilog="Example: harness workspace inspect TASK_ID")
    inspect.add_argument("task_id")
    cleanup = workspace_sub.add_parser("cleanup", help="Preview blockers or explicitly apply a current clean plan",
                                       epilog="Example: harness workspace cleanup TASK_ID --apply PLAN_ID")
    cleanup.add_argument("task_id")
    cleanup.add_argument("--apply", metavar="PLAN_ID", help="Remove only the owned clean workspace and branch")
    state = sub.add_parser("state", help="Inspect or remove this state directory",
                           epilog="Example: harness state remove")
    state_sub = state.add_subparsers(dest="state_command", required=True, parser_class=Parser)
    remove = state_sub.add_parser(
        "remove", help="Preview removal, or delete owned state with --apply",
        epilog="Example: harness state remove --apply --remove-workspaces")
    remove.add_argument("--apply", action="store_true",
                        help="Delete the previewed owned content; blockers still refuse")
    remove.add_argument("--remove-workspaces", action="store_true",
                        help="Also delete retained workspaces holding unintegrated work")
    remove.add_argument("--credentials", action="store_true",
                        help="Also remove every credential profile and the profile index")
    update = sub.add_parser(
        "update", help="Verify a signed release manifest and package before installation",
        epilog="Example: harness update --manifest release.json --package dist.tar.gz")
    update.add_argument("--manifest", required=True, metavar="PATH",
                        help="Signed release manifest JSON")
    update.add_argument("--package", required=True, metavar="PATH",
                        help="The package file the manifest pins by digest")
    update.add_argument("--signature", metavar="PATH",
                        help="Detached base64 RS256 signature (default: MANIFEST.sig)")
    update.add_argument("--key", metavar="PATH",
                        help="Release key JWK (default: release.jwk in the state directory)")
    service = sub.add_parser("service", help="Run or inspect the local queue service",
                             epilog="Example: harness service run --max-active 2")
    service_sub = service.add_subparsers(dest="service_command", required=True, parser_class=Parser)
    serve = service_sub.add_parser("run", help="Dispatch queued work until SIGINT or SIGTERM; keep supervisors alive",
                                   epilog="Example: harness service run --max-active 2")
    serve.add_argument("--max-active", type=int, required=True, help="Persist a concurrency limit of 1–32 runs")
    serve.add_argument("--supervisor-units", choices=SUPERVISOR_UNITS, default="direct",
                       help="Start supervisors as detached children (direct), Linux systemd user units (systemd) "
                            "or macOS launchd jobs (launchd)")
    service_sub.add_parser("status", help="Show service lock, durable capacity reservations and installation",
                           epilog="Example: harness service status")
    install = service_sub.add_parser("install", help="Run the queue service now and at each login as a user service",
                                     epilog="Example: harness service install --max-active 2")
    install.add_argument("--max-active", type=int, required=True, help="Persist a concurrency limit of 1–32 runs")
    service_sub.add_parser("uninstall", help="Stop and remove the installed queue service; runs keep going",
                           epilog="Example: harness service uninstall")
    service_sub.add_parser("preflight", help="Observe the user service manager without opening state or installing jobs",
                           epilog="Example: harness service preflight")
    sandbox = sub.add_parser("sandbox", help="Inspect the command sandbox without opening state",
                             epilog="Example: harness sandbox check")
    sandbox_sub = sandbox.add_subparsers(dest="sandbox_command", required=True, parser_class=Parser)
    sandbox_sub.add_parser("check", help="Run fixed probes inside the sandbox and report each boundary",
                           epilog="Example: harness sandbox check; exit 8 means no sandbox works here")
    auth = sub.add_parser("auth", help="Manage provider credentials without opening state",
                          epilog="Example: harness auth add-key --provider openai < key.txt")
    auth_sub = auth.add_subparsers(dest="auth_command", required=True, parser_class=Parser)
    auth_sub.add_parser("status", help="List credential profiles and store availability; never prints secrets")
    add_key_parser = auth_sub.add_parser(
        "add-key", help="Read an API key from stdin and store it under a new credential profile",
        epilog="The key comes from a pipe or an echo-off prompt, never an argument")
    add_key_parser.add_argument("--provider", choices=list(PROVIDERS), required=True)
    add_key_parser.add_argument("--label", help="A display label for the profile")
    add_key_parser.add_argument("--store", choices=["auto", "keychain", "secret-service", "file"], default="auto",
                                help="auto uses this platform's OS store; file keeps the key in a protected 0600 file")
    add_local_parser = auth_sub.add_parser(
        "add-local", help="Register a local OpenAI-compatible model endpoint (Ollama, MLX, LM Studio)")
    add_local_parser.add_argument("--provider", choices=["ollama"], default="ollama")
    add_local_parser.add_argument("--base-url", help="Base URL, e.g. http://127.0.0.1:11434 or http://127.0.0.1:8080")
    add_local_parser.add_argument("--label", help="A display label for the profile")
    add_local_parser.add_argument("--store", choices=["auto", "keychain", "secret-service", "file"], default="file")
    logout = auth_sub.add_parser("logout", help="Remove one credential profile and its stored secret")
    logout.add_argument("profile", help="The cred-… profile ID from auth status")
    login = auth_sub.add_parser(
        "login", help="Sign in a ChatGPT plan through the browser with PKCE",
        epilog="Example: harness auth login chatgpt --label work")
    login.add_argument("service", choices=["chatgpt"], help="Only ChatGPT plan sign-in is supported")
    login.add_argument("--label", help="A display label for the profile")
    login.add_argument("--profile", help="Reauthorize an existing cred-… plan profile")
    login.add_argument("--store", choices=["auto", "keychain", "secret-service", "file"], default="auto")
    login.add_argument("--timeout", type=int, default=300,
                       help="Seconds to wait for the browser callback")
    infer = sub.add_parser("infer", help="Admit one canonical invocation to a model and print the result",
                           epilog="Example: harness infer --model gpt-6.1-sol --credential cred-… "
                                  "--invocation request.json performs one real call; API keys are "
                                  "billed and ChatGPT plan calls count against plan quota")
    infer.add_argument(
        "--model", required=True,
        help="Model profile: gpt-6.1-sol, claude-haiku-5-5, gemini-2.5-pro, gemini-2.5-flash, openrouter/<id>, ollama/<id>, or mlx/<id>")
    infer.add_argument("--credential", required=True, help="The cred-… profile from auth status")
    infer.add_argument("--invocation",
                       help="Canonical invocation JSON file; '-' or omitted reads stdin")
    doctor = sub.add_parser("doctor", help="Report this slice's actual capabilities",
                            epilog="Example: harness doctor --probe cred-… lists the key's model catalog "
                                   "through the network; it is not billed")
    doctor.add_argument("--probe", metavar="CREDENTIAL_PROFILE",
                        help="Test a stored credential against its provider's model catalog (uses the network)")
    return root


def _auth_logout(profile_id):
    meta = credential_describe(profile_id)
    if meta["mode"] == "chatgpt_plan":
        from .chatgpt_auth import logout as chatgpt_logout
        return chatgpt_logout(profile_id)
    return {"profile": remove_credential(profile_id), "revocation": None}


def _auth_login(args):
    from .chatgpt_auth import begin_login, begin_reauth, finish_login, MANAGE_USAGE_URL
    import webbrowser
    attempt = (begin_reauth(args.profile) if args.profile
               else begin_login(store=args.store))
    opened = webbrowser.open(attempt["url"])
    if not opened:
        if args.profile:
            raise CredentialUnavailable(
                "No browser opened and a reauthorization URL carries a token hint; "
                "run this command where a browser is available")
        print("Open this URL to sign in:\n%s" % attempt["url"], file=sys.stderr)
    print("Waiting for the ChatGPT sign-in…", file=sys.stderr)
    profile = finish_login(attempt, label=args.label, timeout=args.timeout)
    if not args.profile:
        print("You're using your ChatGPT plan — manage usage at %s" % MANAGE_USAGE_URL,
              file=sys.stderr)
    return None, {"auth": {"operation": "login", "profile": profile}}, 0


def _await_swap(runtime, task_id, seconds):
    """Bounded wait for a swap request to settle; honest on timeout."""
    deadline = time.monotonic() + seconds
    while True:
        pending = runtime.store.pending_swap(task_id)
        if pending is None:
            session_id = runtime.store.get(task_id)["session"]["session_id"]
            return runtime.store.database.get(session_id)["metadata"]["swap"]
        if time.monotonic() >= deadline:
            return {"status": "pending", "request": pending}
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def _wait(runtime, task_id, seconds):
    deadline = time.monotonic() + seconds
    while True:
        snapshot = runtime.status(task_id)
        if snapshot["run_state"] in TERMINAL:
            if (snapshot["run_state"] == "finished"
                    and snapshot["reason_code"] == "paused"):
                return snapshot, 6
            return snapshot, {"finished": 3, "failed": 4, "cancelled": 5, "interrupted": 7}[snapshot["run_state"]]
        if time.monotonic() >= deadline:
            return snapshot, 10
        time.sleep(min(0.05, max(0, deadline - time.monotonic())))


DEFAULT_INSTRUCTIONS = [{"authority": "system", "text": "You are a coding agent."}]


def _read_arg_text(inline, path, label):
    if inline is not None and path is not None:
        raise InvalidSnapshot("Pass either --%s or --%s-file, not both" % (label, label))
    if inline is not None:
        return inline
    if path is None:
        return None
    if path == "-":
        if sys.stdin.isatty():
            raise InvalidSnapshot("Pipe the %s on stdin" % label)
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise InvalidSnapshot("The %s file could not be read" % label) from exc


def _agent_config(args):
    if args.model is None or args.credential is None:
        raise InvalidSnapshot("Agent runs need --model and --credential")
    task = _read_arg_text(args.task, args.task_file, "task")
    if task is None:
        raise InvalidSnapshot("Agent runs need --task or --task-file")
    text = _read_arg_text(None, args.instructions, "instructions")
    instructions = DEFAULT_INSTRUCTIONS if text is None else _arg_json(text, "instructions")
    tools = _arg_json(_read_arg_text(None, args.tools, "tools"), "tools") if args.tools else None
    policy = _arg_json(_read_arg_text(None, args.policy, "policy"), "policy") if args.policy else {}
    contract = (_arg_json(_read_arg_text(None, args.contract, "contract"), "contract")
                if args.contract else None)
    if args.steps != 10 or args.interval_ms != 100 or args.lifetime_seconds != 30:
        raise InvalidSnapshot("--steps, --interval-ms and --lifetime-seconds apply to process fixtures")
    # K1: a workspace-bound run adopts guidance from the repository being
    # worked on; otherwise the current project (cwd) supplies maxcode.json.
    # Digest verification happens now — the submitted config carries the
    # exact bytes the session later commits, so a queued run cannot pick up
    # content changed between submit and start.
    project = Path(args.repository).resolve() if args.repository else Path.cwd()
    from .project_init import load_context_files, load_guidance
    return {"fixture": "agent", "model": args.model, "credential": args.credential,
            "task": task, "instructions": instructions, "tools": tools,
            "policy": policy, "contract": contract,
            "max_steps": args.max_steps, "output_limit": args.output_limit,
            "guidance": load_guidance(project),
            "context": load_context_files(args.context, project)}


def _external_agent_config(args):
    for flag in ("model", "credential", "instructions", "tools", "policy"):
        if getattr(args, flag):
            raise InvalidSnapshot("--%s applies to the agent fixture" % flag.replace("_", "-"))
    if args.max_steps != 16:
        raise InvalidSnapshot("--max-steps applies to the agent fixture")
    if args.steps != 10 or args.interval_ms != 100 or args.lifetime_seconds != 30:
        raise InvalidSnapshot("--steps, --interval-ms and --lifetime-seconds apply to process fixtures")
    task = _read_arg_text(args.task, args.task_file, "task")
    if task is None:
        raise InvalidSnapshot("External-agent runs need --task or --task-file")
    contract = (_arg_json(_read_arg_text(None, args.contract, "contract"), "contract")
                if args.contract else None)
    requested = args.codex_binary if args.fixture == "codex" else args.claude_binary
    # The supervisor uses a minimal PATH. Resolve the user's installation in
    # the submitting process, then probe and launch that same absolute path.
    binary = external_binary(args.fixture, requested)
    if requested and not binary:
        raise InvalidSnapshot("Requested %s binary is not on an absolute PATH entry." % args.fixture)
    return {"fixture": args.fixture, "task": task,
            "binary": binary,
            "timeout_seconds": args.timeout_seconds,
            "output_limit": args.output_limit, "contract": contract}


def _xcode_config(args):
    for flag in ("model", "credential", "instructions", "tools", "policy",
                 "claude_binary", "codex_binary", "contract", "context"):
        if getattr(args, flag):
            raise InvalidSnapshot("--%s does not apply to the xcode fixture"
                                  % flag.replace("_", "-"))
    if args.max_steps != 16:
        raise InvalidSnapshot("--max-steps applies to the agent fixture")
    if args.timeout_seconds != 600:
        raise InvalidSnapshot("--timeout-seconds applies to the claude fixture")
    if args.steps != 10 or args.interval_ms != 100 or args.lifetime_seconds != 30:
        raise InvalidSnapshot("--steps, --interval-ms and --lifetime-seconds apply to process fixtures")
    return {"fixture": "xcode", "output_limit": args.output_limit}


def _arg_json(text, label):
    try:
        return json.loads(text)
    except ValueError as exc:
        raise InvalidSnapshot("The %s JSON could not be parsed" % label) from exc


def _replay(runtime, task_id, cursor=None, output_cursor=None, *, display=True):
    if output_cursor is None:
        snapshot = runtime.store.get(task_id)
        output_cursor = {"stream": "fixture_output", "task_id": task_id, "offset": 0}
        if "terminal" in snapshot:
            output_cursor.update(stream="terminal_output", terminal_id=snapshot["terminal"]["terminal_id"])
    replay = {
        "control": runtime.store.events_after(task_id, cursor if cursor is not None else {
            "stream": "task_control", "task_id": task_id, "sequence": 0}),
        "output": runtime.store.output_after(task_id, output_cursor),
    }
    # L2: a displayed page filters configured secret values; the raw
    # retained bytes stay in the store under its filesystem control.
    # The cursor-validation call is discarded — it skips the read.
    if display:
        from .verification import redact_replay
        replay = redact_replay(replay)
    return replay


def _permission_report(directory):
    """The enforced state-directory permissions, observed after ensure."""
    try:
        info = directory.lstat()
    except OSError:
        return {"state_directory": {"path": str(directory), "exists": False,
                                    "owner_current": False, "private_mode": False,
                                    "writable": False, "pre_migration_backups": []}}
    backups = sorted(candidate.name for candidate in
                     directory.glob("state.pre-*.sqlite3") if candidate.is_file())
    return {"state_directory": {"path": str(directory), "exists": True,
                                "owner_current": info.st_uid == os.getuid(),
                                "private_mode": not info.st_mode & 0o077,
                                "writable": os.access(directory, os.W_OK),
                                "pre_migration_backups": backups}}


def dispatch(args):
    seconds = getattr(args, "wait_seconds", 0)
    if not 0 <= seconds <= 120:
        raise InvalidSnapshot("Wait seconds must be from 0 to 120")
    command = args.command
    if command == "init":
        from .project_init import init as init_project
        return None, {"init": init_project(args.directory or os.getcwd(),
                                           guidance=args.guidance)}, 0
    if command == "state" and args.state_command == "remove":
        from .state_removal import apply as remove_state, preview as preview_removal
        flags = {"remove_workspaces": args.remove_workspaces,
                 "remove_credentials": args.credentials}
        directory = args.state_dir or default_state_directory()
        report = remove_state(directory, **flags) if args.apply else preview_removal(directory, **flags)
        return None, {"state_removal": report}, 0
    if command == "update":
        from .release_verify import verify_release
        directory = args.state_dir or default_state_directory()
        return None, {"update": verify_release(directory, args.manifest, args.package,
                                               args.signature, key_path=args.key)}, 0
    if command == "service" and args.service_command == "preflight":
        return None, {"service_preflight": service_preflight()}, 0
    if command == "sandbox":
        report = sandbox_self_check()
        return None, {"sandbox_check": report}, 0 if report["passed"] else 1
    if command == "auth":
        if args.auth_command == "status":
            return None, {"auth": dict(credential_status(), operation="status")}, 0
        if args.auth_command == "add-key":
            if sys.stdin.isatty():
                import getpass
                secret = getpass.getpass("API key: ")
            else:
                secret = sys.stdin.read()
            profile = add_key(args.provider, secret, label=args.label, store=args.store)
            return None, {"auth": {"operation": "add-key", "profile": profile}}, 0
        if args.auth_command == "add-local":
            profile = add_local(args.provider, base_url=args.base_url, label=args.label, store=args.store)
            return None, {"auth": {"operation": "add-local", "profile": profile}}, 0
        if args.auth_command == "login":
            return _auth_login(args)
        removed = _auth_logout(args.profile)
        auth_result = {"auth": {"operation": "logout", "profile": removed["profile"]}}
        if removed.get("revocation"):
            auth_result["auth"]["revocation"] = removed["revocation"]
        return None, auth_result, 0
    if command == "infer":
        if args.invocation and args.invocation != "-":
            try:
                text = Path(args.invocation).read_text(encoding="utf-8")
            except OSError as exc:
                raise InvalidSnapshot("The invocation file could not be read") from exc
        else:
            if sys.stdin.isatty():
                raise InvalidSnapshot("Pass --invocation FILE or pipe the invocation JSON on stdin")
            text = sys.stdin.read()
        try:
            invocation = json.loads(text)
        except ValueError as exc:
            raise InvalidSnapshot("The invocation is not readable JSON") from exc
        return None, {"infer": infer_admit(args.model, args.credential, invocation)}, 0
    if command == "doctor":
        preflight_report = service_preflight()
        linux_scope = linux_scope_capability()
        terminal = terminal_capability()
        try:
            git = {"available": True, "version": Git().version,
                   "error_code": None}
        except (WorkspaceError, OSError) as exc:
            git = {"available": False, "version": None, "error_code": getattr(exc, "code", "git_unavailable")}
        credentials = credential_status()
        probe_report = providers_probe(args.probe) if args.probe else None
        limits_report = resource_limit_capability()
        sandbox_report = sandbox_capability()
        xcode_report = xcode_capability()
        state_dir = state_directory(args.state_dir)
        from .claude_adapter import CAPABILITIES as CLAUDE_CAP, discover
        from .codex_adapter import CAPABILITIES as CODEX_CAP, discover as discover_codex
        adapter = dict(CLAUDE_CAP, discovery=discover())
        codex = dict(CODEX_CAP, discovery=discover_codex())
        return None, {
            "version": VERSION, "platform": platform.system(), "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version, "database_format": DATABASE_VERSION, "diagnostic_runtime_format": RUNTIME_FORMAT,
            "state_directory": str(state_dir), "remote_listener": False,
            "git": git, "linux_subreaper": linux_scope, "terminal": terminal,
            "resource_limits": limits_report,
            "service_preflight": preflight_report,
            "sandbox": sandbox_report,
            "credentials": credentials,
            "probe": probe_report,
            "external_adapters": {"claude-code": adapter, "codex-cli": codex},
            "xcode": xcode_report,
            "permissions": _permission_report(state_dir),
            "capabilities": {"counter_fixture": True, "durable_submission": True,
                             "task_control_replay": True, "bounded_output_replay": True,
                             "owned_fixture_cancellation": True, "supervisor_loss_detection": True,
                             "coding_agents": True, "model_calls": True, "agent_runs": True,
                             "external_agent_adapter": (adapter["discovery"]["available"] or
                                                        (codex["discovery"]["available"] and
                                                         codex["discovery"].get("compatible", False))),
                             "pty": terminal["available"],
                             "terminal_fixture": terminal["available"], "bounded_terminal_input": terminal["available"],
                             "security_isolation": False,
                             "credential_store": any(store["available"] for store in credentials["stores"].values()),
                             "approval_enforcement": True, "git_workspaces": git["available"],
                             "workspace_diff": git["available"], "workspace_cleanup": git["available"],
                             "workspace_cleanup_preview": git["available"],
                             "owned_process_records": True, "workspace_preparation_cancellation": git["available"],
                             "linux_descendant_cleanup": linux_scope["available"],
                             "command_sandbox": sandbox_report["available"],
                             "xcode_fixture": xcode_report["available"],
                             "model_switching": True, "context_management": True,
                             "pause_resume": True, "retention_purge": True,
                             "resource_broker": False, "automatic_queue_scheduling": True,
                             "foreground_queue_service": True, "run_concurrency_limit": True,
                             "installed_user_service": preflight_report["installation_supported"],
                             "resource_limits": any(control["supported"] for control in
                                                  limits_report["controls"].values()),
                             "verification": True},
        }, 0
    # Capability rejection must precede opening (and migrating) durable state.
    if command == "run":
        require_limits(args.require_limits, fixture=args.fixture)
        if args.sandbox:
            require_sandbox(True)
    if command == "run" and args.process_scope == "linux-subreaper":
        require_available()
    if command == "service" and args.service_command == "run":
        validate_max_active(args.max_active)
        if args.supervisor_units == "systemd":
            require_supervisor_units()
        elif args.supervisor_units == "launchd":
            require_supervisor_jobs(args.state_dir or default_state_directory())
    if command == "service" and args.service_command == "install":
        validate_max_active(args.max_active)
        # The installed dispatcher uses this platform's supervisor units or jobs.
        if sys.platform == "darwin":
            require_supervisor_jobs(args.state_dir or default_state_directory())
        else:
            require_supervisor_units()
    if command == "service" and args.service_command == "uninstall" and sys.platform != "darwin":
        # Removal needs the manager, never a particular install location.
        require_supervisor_units()
    if command == "run" and args.fixture == "terminal":
        require_terminal()
    if command == "run" and args.fixture == "xcode":
        require_xcode()
    if command == "input":
        decode_input(args.data_base64)
    if command == "workspace" and args.workspace_command == "cleanup":
        if args.apply is not None:
            validate_plan_id(args.apply)
        runtime = Runtime(args.state_dir, read_only=True)
        if args.apply is not None:
            # Require existing current-format state before writable access. An
            # explicit ordinary runtime open performs upgrades, never cleanup.
            runtime = Runtime(args.state_dir)
            record = CleanupApply(runtime).apply(args.task_id, args.apply)
            return record["operation_id"], {"cleanup_apply": record}, 0 if record["state"] == "removed" else 7
        return None, CleanupPreview(runtime).preview(args.task_id), 0
    runtime = Runtime(args.state_dir)
    if command == "service" and args.service_command in ("install", "uninstall"):
        report = (install_service(runtime, args.max_active) if args.service_command == "install"
                  else uninstall_service(runtime))
        return None, {"service_installation": report}, 0
    if command == "service":
        if args.service_command == "run":
            result = run_service(runtime, args.max_active, args.supervisor_units)
        else:
            result = service_status(runtime)
            report = installation(runtime)
            if report is not None:
                result["installation"] = report
        return None, {"service": result}, 0
    if command == "tasks":
        page = runtime.store.list_tasks_page(args.limit, args.cursor)
        page["tasks"] = [runtime.status(item["task_id"]) for item in page["tasks"]]
        return None, page, 0
    if command == "status":
        return None, {"snapshot": runtime.status(args.task_id)}, 0
    if command in ("diff", "workspace"):
        manager = Workspaces(runtime)
        return None, manager.diff(args.task_id) if command == "diff" else manager.inspect(args.task_id), 0
    if command == "verify":
        from .verification import verify as run_verification
        record = run_verification(runtime, args.task_id)
        return None, {"verification": record, "snapshot": runtime.status(args.task_id)}, \
            {"passed": 0, "failed": 4, "unresolved": 12}[record["verification_state"]]
    if command == "accept":
        from .verification import accept as record_acceptance
        record = record_acceptance(runtime, args.task_id, args.candidate)
        return None, {"acceptance": record,
                      "snapshot": runtime.status(args.task_id)}, 0
    if command == "export":
        from .verification import export as write_export
        record = write_export(runtime, args.task_id, args.to)
        return None, {"export": record,
                      "snapshot": runtime.status(args.task_id)}, 0
    if command == "purge":
        # Reconcile owner loss first: a dead writer's live state must settle
        # before retention can end.
        runtime.status(args.task_id)
        receipt = runtime.store.purge(args.task_id,
                                      idempotency_key=args.idempotency_key)
        return None, {"receipt": receipt,
                      "snapshot": runtime.status(args.task_id)}, 0
    receipt = None
    if command == "run":
        if args.claude_binary and args.fixture != "claude":
            raise InvalidSnapshot("--claude-binary applies to the claude fixture")
        if args.codex_binary and args.fixture != "codex":
            raise InvalidSnapshot("--codex-binary applies to the codex fixture")
        if args.timeout_seconds != 600 and args.fixture not in ("claude", "codex"):
            raise InvalidSnapshot("--timeout-seconds applies to external-agent fixtures")
        if args.contract and args.fixture not in ("agent", "claude", "codex"):
            raise InvalidSnapshot("--contract applies to agent fixtures")
        if args.context and args.fixture != "agent":
            raise InvalidSnapshot("--context applies to the agent fixture")
        config = (_agent_config(args) if args.fixture == "agent" else
                  _external_agent_config(args) if args.fixture in ("claude", "codex") else
                  terminal_config(args.lifetime_seconds, args.output_limit) if args.fixture == "terminal" else
                  _xcode_config(args) if args.fixture == "xcode" else
                  fixture_config(args.steps, args.interval_ms, args.output_limit))
        if args.base_revision and not args.repository:
            raise InvalidSnapshot("--base-revision requires --repository")
        request = workspace_request(args.repository, args.base_revision) if args.repository else None
        receipt = runtime.store.submit(config, idempotency_key=args.idempotency_key, workspace_request=request,
                                       process_scope=args.process_scope.replace("-", "_"),
                                       required_limits=args.require_limits, sandbox_required=args.sandbox)
        task_id = receipt["snapshot"]["task_id"]
    else:
        task_id = args.task_id
    # Validate replay cursors before starting a queued task or entering a wait.
    if command == "attach":
        _replay(runtime, task_id, args.cursor, args.output_cursor,
                display=False)
    if command == "cancel":
        runtime.status(task_id)
        receipt = runtime.store.cancel(task_id, idempotency_key=args.idempotency_key)
    if command == "pause":
        runtime.status(task_id)
        receipt = runtime.store.pause(task_id, idempotency_key=args.idempotency_key)
    if command == "resume":
        runtime.status(task_id)
        receipt = runtime.store.resume(task_id, idempotency_key=args.idempotency_key)
    if command in ("approve", "deny", "revoke"):
        runtime.status(task_id)
        decision = {"approve": "granted", "deny": "denied", "revoke": "revoked"}[command]
        receipt = runtime.store.decide_approval(
            task_id, args.approval, decision,
            reason=args.reason, idempotency_key=args.idempotency_key)
    if command == "swap-model":
        runtime.status(task_id)
        receipt = runtime.store.swap_model(
            task_id, args.to, expected_epoch=args.expect_epoch,
            credential=args.credential, idempotency_key=args.idempotency_key)
        if seconds:
            result = {"receipt": receipt,
                      "swap": _await_swap(runtime, task_id, seconds)}
            result["snapshot"] = runtime.status(task_id)
            return receipt["operation_id"], result, 0
    if command == "input":
        # The store resolves identical retries before checking changed state.
        # Observer reconciliation first records an owner loss conservatively.
        runtime.status(task_id)
        receipt = runtime.store.terminals.submit_input(
            task_id, args.data_base64, run_id=args.run_id, terminal_id=args.terminal_id,
            expected_generation=args.owner_generation, idempotency_key=args.idempotency_key)
    result = {}
    if receipt:
        result["receipt"] = receipt
    if command == "attach" or (command == "run" and not args.enqueue):
        try:
            runtime.launch(task_id)
        except OSError:
            result.update(snapshot=runtime.status(task_id), dispatch_error="supervisor_launch_failed")
            return receipt["operation_id"] if receipt else None, result, 1
    if seconds:
        snapshot, code = _wait(runtime, task_id, seconds)
    else:
        snapshot, code = runtime.status(task_id), 0
    result["snapshot"] = snapshot
    if command == "attach":
        result["replay"] = _replay(runtime, task_id, args.cursor, args.output_cursor)
    return receipt["operation_id"] if receipt else None, result, code


def main(argv=None):
    command = None
    try:
        args = parser().parse_args(argv)
        command = args.command
        operation_id, result, code = dispatch(args)
        response = {"schema_version": 1, "command": command, "operation_id": operation_id,
                    "result": result, "error": None}
    except (StateError, OSError, KeyboardInterrupt) as exc:
        if isinstance(exc, (IncompatibleStore, WorkspaceUnsupported, ScopeUnavailable, TerminalUnavailable,
                            SandboxUnavailable, CredentialUnavailable, XcodeUnavailable,
                            ResourceLimitUnavailable, SupervisorUnitsUnavailable, ReleaseKeyMissing)):
            code = 8
        elif isinstance(exc, (GitInterrupted, CleanupUnconfirmed, SupervisorUnitStateUnknown)):
            code = 7
        elif isinstance(exc, Conflict):
            code = 11
        elif isinstance(exc, ProviderError):
            code = 2 if exc.reason in ("context_window", "provider_error") else 8
        elif isinstance(exc, (InvalidSnapshot, NotFound, ReleaseError)):
            code = 2
        elif isinstance(exc, KeyboardInterrupt):
            code = 10
        else:
            code = 1
        response = {"schema_version": 1, "command": command, "operation_id": None, "result": None,
                    "error": {"code": getattr(exc, "code", "client_wait_interrupted" if code == 10 else "runtime_error"),
                              "message": str(exc) or "Client wait interrupted; no cancellation was requested"}}
    print(json.dumps(response, sort_keys=True, ensure_ascii=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
