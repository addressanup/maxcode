"""Mandatory resource requests for the trusted diagnostic execution profile.

Linux enforces memory, process and CPU-time limits for the counter fixture
through a gated systemd user scope when the user manager has the required
controllers, and disk limits for workless runs through a size-capped tmpfs
inside the command sandbox. Every other control, fixture and host rejects
nonempty requests before effects. Availability of an OS API or an inherited
process limit never makes a control supported.
"""

import json

from harness_state import InvalidSnapshot, StateError
from . import linux_limits
from .sandbox import disk_capability


MAX_VALUE = 2**53 - 1
MAX_JSON_LENGTH = 4096
_CONTROLS = {
    "cpu_time_ms": ("milliseconds", "run_process_tree"),
    "memory_bytes": ("bytes", "run_process_tree"),
    "disk_bytes": ("bytes", "run_owned_storage"),
    "processes": ("count", "run_process_tree"),
}
_MECHANISMS = {"memory_bytes": "cgroup_memory_max_without_swap", "processes": "cgroup_pids_max_counting_threads",
               "cpu_time_ms": "cgroup_cpu_usage_watcher_and_kill",
               "disk_bytes": "sandbox_tmpfs_size_cap"}
LIMITED_FIXTURES = ("counter",)


class ResourceLimitUnavailable(StateError):
    code = "resource_limit_unavailable"


def validate_required_limits(value):
    if type(value) is not dict or any(key not in _CONTROLS for key in value):
        raise InvalidSnapshot("Resource limits must be an object with only cpu_time_ms, memory_bytes, disk_bytes, processes")
    for name, limit in value.items():
        if type(limit) is not int or not 1 <= limit <= MAX_VALUE:
            raise InvalidSnapshot("Required %s must be an integer from 1 to %d" % (name, MAX_VALUE))
    return dict(value)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidSnapshot("Resource-limit JSON must not contain duplicate keys")
        result[key] = value
    return result


def parse_required_limits(raw):
    if type(raw) is not str or len(raw) > MAX_JSON_LENGTH:
        raise InvalidSnapshot("Resource-limit JSON must contain at most 4096 characters")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise InvalidSnapshot("Resource limits must be a valid JSON object") from None
    return validate_required_limits(value)


def supported_controls():
    """Each control mapped to None when this host enforces it, else a reason."""
    return dict(linux_limits.enforceable(), disk_bytes=disk_capability()["reason_code"])


def require_limits(value, fixture="counter"):
    """Return the validated request, or raise unless every control is enforced."""
    # None is the API's omitted keyword, never an accepted JSON request.
    limits = validate_required_limits({} if value is None else value)
    if not limits:
        return None
    reasons = supported_controls() if fixture in LIMITED_FIXTURES else {}
    missing = sorted(name for name in limits if reasons.get(name, "fixture_unsupported") is not None)
    if missing:
        raise ResourceLimitUnavailable(
            "Mandatory resource controls are unavailable in the trusted diagnostic profile: %s. "
            "No resource-limited execution was admitted." % ", ".join(missing))
    return limits


def capability():
    reasons = supported_controls()
    controls = {}
    for name, (unit, scope) in _CONTROLS.items():
        enforced = reasons[name] is None
        controls[name] = {"supported": enforced, "unit": unit, "requested_scope": scope,
                          "reason_code": reasons[name],
                          "mechanism": _MECHANISMS[name] if enforced else None,
                          "fixtures": list(LIMITED_FIXTURES) if enforced else []}
    return {"schema_version": 2, "profile": "trusted_diagnostic", "controls": controls}
