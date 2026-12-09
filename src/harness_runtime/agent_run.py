"""Owned agent runs: a supervisor claims the task, opens its session and drives turns.

There is no child process. The run's durable identity (task, run, session) is
created here idempotently, model turns are driven through session_inference,
and assistant text is mirrored into bounded run output. Cancellation is the
durable store decision, checked before every billed call — a stopping run
settles cancelled even mid-pause.
"""

import json
import shutil
import tempfile
import time
from pathlib import Path

from . import agent_gate, mcp_client, session_inference

# A usage-limit pause is a real pause: the run stays running, waits, and the
# committed session replays on retry. Only bounded retries keep a stuck quota
# from holding a run slot forever; the bound is generous and recorded here.
PAUSE_SECONDS = 30.0
PAUSE_RETRIES = 4
# An approval wait is a real wait: the run stays running and polls the
# recorded decisions. The bound keeps a forgotten approval from holding a
# run slot forever; the parked proposals survive for a future resume path.
APPROVAL_WAIT = 900.0
APPROVAL_POLL = 0.25


def _mirror_output(store, session_store, task_id, session_id, owner, generation, mirrored):
    """Append newly committed assistant text to bounded run output."""
    snapshot = session_store.get(session_id)
    for message in snapshot["conversation"]["messages"]:
        if message["message_id"] in mirrored or message["role"] != "assistant":
            continue
        mirrored.add(message["message_id"])
        document = json.loads(session_store.get_artifact(
            session_id, message["content_ref"]))
        text = "".join(block["text"] for block in document["blocks"]
                       if block.get("type") == "text")
        if text:
            store.append_output(task_id, owner, (text + "\n").encode("utf-8"),
                                expected_generation=generation)


def _cancelled(store, task_id, stopping):
    return stopping() or store.get(task_id)["run_state"] == "stopping"


def _wait(seconds, cancelled):
    deadline = time.monotonic() + seconds
    while not cancelled() and time.monotonic() < deadline:
        time.sleep(min(0.1, deadline - time.monotonic()))


def _await_decisions(store, task_id, wanted, seconds, cancelled, poll=APPROVAL_POLL):
    """Poll recorded approval decisions until any wanted one lands."""
    deadline = time.monotonic() + seconds
    while not cancelled() and time.monotonic() < deadline:
        decisions = store.approval_decisions(task_id)
        if any(approval_id in decisions for approval_id in wanted):
            return decisions
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
    return None


def run_agent(runtime, record, owner, generation, stopping, *, base_url=None,
              credential_root=None, pause_seconds=PAUSE_SECONDS,
              pause_retries=PAUSE_RETRIES, approval_wait=APPROVAL_WAIT,
              approval_poll=APPROVAL_POLL, workspace=None):
    """Drive a claimed agent task's session until a store verdict settles it.

    Returns the settled snapshot. Every exit path goes through a store
    transition — a driver that cannot finish its own verdict interrupts the
    run honestly rather than leaving it live. `workspace` is the prepared
    worktree path when the task binds a repository: the session's declared
    roots resolve inside it (absolute evidence in the pinned policy), and
    undeclared roots default to the checkout — the workspace IS the work
    area the user bound.
    """
    store = runtime.store
    task_id = record["task_id"]
    config = record["config"]
    session_store = store.database
    # A resumed run reuses the session bound by its first attempt; the
    # session identity derives from the run so a retried create binds the
    # same session, and the tasks column only references committed rows.
    if record["session"] is not None:
        session_id = record["session"]["session_id"]
    else:
        session_id = "session-" + record["run_id"][4:]
        policy = config.get("policy") or None
        if workspace is not None:
            bound = dict(policy or {})
            for key in ("read_root", "write_root", "command_root"):
                relative = bound.get(key, ".")
                bound[key] = str((workspace / relative).resolve())
            policy = bound
        session_inference.create(
            session_store, session_id=session_id, task_id=task_id,
            run_id=record["run_id"], task_request=config["task"],
            instructions=[(item["authority"], item["text"])
                          for item in config["instructions"]],
            model_id=config["model"], tools=config.get("tools"),
            policy=policy,
            guidance=config.get("guidance"), context=config.get("context"),
            conversation_context=config.get("conversation_context"),
            idempotency_key="agent-session-" + record["run_id"])
    store.bind_agent_session(task_id, owner, session_id, expected_generation=generation)
    store.inference_started(task_id, owner, expected_generation=generation)
    # budget.max_seconds bounds this attempt's wall clock: a resume or a
    # crashed attempt gets a fresh bound (documented per-attempt), checked
    # between turns and inside approval waits.
    budget = session_inference.budget_descriptor(
        session_store, session_store.get(session_id))
    max_seconds = budget.get("max_seconds")
    time_deadline = (time.monotonic() + max_seconds
                     if max_seconds is not None else None)
    paused = 0
    mirrored: set = set()
    # The process registry is attempt-owned: children live no longer than
    # the attempt that spawned them, and every exit path reaps them.
    process_dir = Path(tempfile.mkdtemp(prefix="maxcode-processes-"))
    processes = {"dir": process_dir, "by_handle": {}}
    mcp_pool = mcp_client.McpPool(workspace=workspace)

    def cancelled():
        return _cancelled(store, task_id, stopping)

    try:
        while True:
            if cancelled():
                return store.finish(task_id, owner, None, expected_generation=generation)
            if time_deadline is not None and time.monotonic() >= time_deadline:
                return store.finish_inference(task_id, owner, "finished",
                                              "time_limit",
                                              expected_generation=generation)
            swap = store.pending_swap(task_id)
            if swap is not None:
                # The coordinator only runs at this turn boundary; its own
                # commits fence the session while the phases execute.
                target_credential = swap.get("credential") or config["credential"]
                try:
                    outcome = session_inference.swap_model(
                        session_store, session_id, swap["to_profile"],
                        target_credential, swap_id=swap["id"],
                        cancelled=cancelled, base_url=base_url,
                        root=credential_root)
                except Exception as exc:
                    # The session may already be fenced by a partial
                    # coordinator run; the settled event closes the task's
                    # request loop either way.
                    outcome = {"status": "blocked", "reason_code": "coordinator_failed",
                               "detail": str(exc), "from_epoch": swap["from_epoch"],
                               "to_profile_ref": {"id": swap["to_profile"],
                                                  "version": 1}}
                store.record_swap_outcome(task_id, owner, swap["id"], outcome,
                                          expected_generation=generation)
                if outcome["status"] == "completed":
                    # Later turns bill the target profile's credential.
                    config = dict(config, credential=target_credential)
            session_swap = session_store.get(session_id)["metadata"]["swap"]
            if session_swap is not None and session_swap["status"] != "completed":
                # An interrupted or terminal swap still fences inference;
                # resolving it is the recorded recovery action — the
                # binding stays wherever the commits left it.
                action = session_inference.swap_resolve(session_store, session_id)
                store.record_swap_resolve(task_id, owner, session_swap["swap_id"],
                                          session_swap["status"], action,
                                          expected_generation=generation)
                if action == "completed":
                    # The session already binds the target; its original
                    # request names the credential later turns must bill.
                    request = store.swap_request(task_id, session_swap["swap_id"])
                    billed = (request or {}).get("credential") or config["credential"]
                    config = dict(config, credential=billed)
            if store.pause_pending(task_id, record["run_id"]):
                # A recorded pause settles at the boundary, before the next
                # billed call — never mid-turn. The run is resumable.
                return store.finish_inference(task_id, owner, "finished",
                                              "paused",
                                              expected_generation=generation)
            if (budget.get("max_disk_bytes") is not None
                    and agent_gate.disk_exceeded(session_store, session_id)):
                # Measured usage of the write root passed the pinned bound
                # (a wait, a resumed attempt, or a command's writes) — the
                # run settles rather than dispatching more work.
                return store.finish_inference(task_id, owner, "failed",
                                              "disk_limit_exceeded",
                                              expected_generation=generation)
            outcome = session_inference.drive(
                session_store, session_id, config["credential"],
                max_steps=config["max_steps"], base_url=base_url,
                root=credential_root)
            try:
                _mirror_output(store, session_store, task_id, session_id, owner,
                               generation, mirrored)
            except Exception:
                pass  # Output mirroring never blocks or fails a run's verdict.
            name = outcome["outcome"]
            if name == "paused":
                paused += 1
                if outcome["reason_code"] == "usage_limit" and paused <= pause_retries:
                    _wait(pause_seconds, cancelled)
                    continue
                return store.finish_inference(task_id, owner, "failed",
                                              outcome["reason_code"],
                                              expected_generation=generation)
            paused = 0
            if name == "failed":
                return store.finish_inference(task_id, owner, "failed",
                                              outcome["reason_code"],
                                              expected_generation=generation)
            if name == "awaiting_dispatch":
                deadline = time.monotonic() + approval_wait
                while True:
                    gated = agent_gate.gate_and_dispatch(
                        session_store, session_id, run_id=record["run_id"],
                        decisions=lambda: store.approval_decisions(task_id),
                        cancelled=cancelled, processes=processes,
                        mcp_pool=mcp_pool)
                    if gated["cancelled"]:
                        return store.finish(task_id, owner, None,
                                            expected_generation=generation)
                    if gated["stopped"]:
                        return store.finish_inference(task_id, owner, "failed",
                                                      gated["stopped"],
                                                      expected_generation=generation)
                    if not gated["pending_approval"]:
                        break
                    wanted = ["approval-" + op_id for op_id in gated["pending_approval"]]
                    wait_left = deadline - time.monotonic()
                    if time_deadline is not None:
                        wait_left = min(wait_left, time_deadline - time.monotonic())
                    decisions = _await_decisions(
                        store, task_id, wanted, max(0.0, wait_left),
                        cancelled, poll=approval_poll)
                    if decisions is None:
                        if cancelled():
                            break  # the top-of-loop check settles it cancelled
                        if (time_deadline is not None
                                and time.monotonic() >= time_deadline):
                            return store.finish_inference(
                                task_id, owner, "finished", "time_limit",
                                expected_generation=generation)
                        return store.finish_inference(
                            task_id, owner, "finished", "awaiting_approval",
                            expected_generation=generation)
                continue
            return store.finish_inference(task_id, owner, "finished",
                                          outcome.get("reason_code") or "inference_completed",
                                          expected_generation=generation)
    finally:
        mcp_pool.close_all()
        agent_gate.reap_processes(processes)
        shutil.rmtree(process_dir, ignore_errors=True)
