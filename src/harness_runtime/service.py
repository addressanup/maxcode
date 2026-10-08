"""Opt-in foreground dispatch service. Supervisors retain execution ownership."""

import signal
import time

from harness_state import Conflict, StateError
from .control import service_lock
from .store import validate_max_active


class ServiceBusy(Conflict):
    code = "service_already_running"


class DispatchFailed(StateError):
    code = "supervisor_dispatch_failed"


def service_status(runtime):
    runtime.reconcile_active()
    with service_lock(runtime.directory) as acquired:
        held = not acquired
    # Release the probe before database I/O, which may wait on another writer.
    return {"lock_held": held, "queue": runtime.store.queue_status()}


class QueueService:
    """Single service-lock holder; admission still belongs to each supervisor."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.children = {}

    def tick(self, stopping=lambda: False):
        # Keep the actual Popen objects until reaped; never signal saved PIDs.
        pending = 0
        for task_id, process in list(self.children.items()):
            code = process.poll()
            state = self.runtime.store.get(task_id)["run_state"]
            if code is not None:
                del self.children[task_id]
                if code != 0 and state == "queued":
                    raise DispatchFailed("Supervisor exited before claiming a queued task; restart the service after repair")
            elif state == "queued":
                pending += 1
        self.runtime.reconcile_active()
        queue = self.runtime.store.queue_status()
        if queue["max_active"] is None:
            raise Conflict("Queue service requires a configured concurrency limit")
        free = max(0, queue["available"] - pending)
        if not free or stopping():
            return
        # Read enough candidates to include the service's pending launches.
        candidates = self.runtime.store.queued_task_ids(min(32, free + pending))
        for task_id in candidates:
            if stopping():
                return
            if task_id in self.children:
                continue
            process = self.runtime.launch(task_id)
            if process is not None:
                self.children[task_id] = process
                free -= 1
                if not free:
                    break


def run_service(runtime, max_active):
    validate_max_active(max_active)
    stopping = False

    def shutdown(signum, frame):
        nonlocal stopping
        stopping = True

    handlers = {sig: signal.signal(sig, shutdown) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        # A status probe can briefly hold the same lock. Give it time to leave
        # before reporting a competing service; a live service stays exclusive.
        with service_lock(runtime.directory, wait_seconds=0.5) as acquired:
            if not acquired:
                raise ServiceBusy("Another queue service holds this state directory")
            runtime.store.configure_queue(max_active)
            service = QueueService(runtime)
            while not stopping:
                service.tick(lambda: stopping)
                if not stopping:
                    time.sleep(0.1)
            # Stopping dispatch does not cancel independent supervisors. Their
            # durable reservations remain until their own terminal transitions.
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    return {"lock_held": False, "queue": runtime.store.queue_status(),
            "reason_code": "service_stop_requested"}
