"""Mandatory resource requests for the trusted diagnostic execution profile.

No native resource enforcement backend is implemented. Availability of an OS
API or an inherited process limit must never make one of these controls supported.
"""

import json

from harness_state import InvalidSnapshot, StateError


MAX_VALUE = 2**53 - 1
MAX_JSON_LENGTH = 4096
_CONTROLS = {
    "cpu_time_ms": ("milliseconds", "run_process_tree"),
    "memory_bytes": ("bytes", "run_process_tree"),
    "disk_bytes": ("bytes", "run_owned_storage"),
    "processes": ("count", "run_process_tree"),
}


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


def require_limits(value):
    # None is the API's omitted keyword, never an accepted JSON request.
    limits = validate_required_limits({} if value is None else value)
    if limits:
        raise ResourceLimitUnavailable(
            "Mandatory resource controls are unavailable in the trusted diagnostic profile: %s. "
            "No resource-limited execution was admitted." % ", ".join(sorted(limits)))


def capability():
    return {
        "schema_version": 1,
        "profile": "trusted_diagnostic",
        "controls": {
            name: {"supported": False, "unit": unit, "requested_scope": scope,
                   "reason_code": "resource_limit_backend_unavailable"}
            for name, (unit, scope) in _CONTROLS.items()
        },
    }
