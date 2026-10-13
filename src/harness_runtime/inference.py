"""Inference admission: the gate between a canonical invocation and dispatch.

Every model call crosses this layer. It validates the canonical invocation,
counts the rendered request with the model profile's own counting endpoint,
refuses anything over the profile's usable window *before* a billed call,
then dispatches and binds the normalized result to a runtime-assigned
invocation ID and model epoch. The returned record names the model profile
and credential profile that served the call — never the secret.

There is no silent fallback: a `usage_limit` or `authentication` failure
stays that failure. See docs/model-independent-session-architecture.md
(boundary adapters, admission) and docs/artifacts/changes/provider-adapters.md.
"""

import uuid

from .credentials import describe
from .providers import ProviderError, complete, count_tokens, profile, validate_invocation


def admit(model_id, credential_id, invocation, *, model_epoch=0, counted=None,
          base_url=None, root=None):
    """Admit one canonical invocation; return its bound normalized result.

    Validation and provider/mode compatibility run before any network call;
    counting runs before the billed dispatch. `counted` supplies a count the
    caller already made with this profile's counting endpoint (the context
    manager's selection pass); otherwise admission counts here. `model_epoch`
    is the epoch assigned by the session state manager — epoch 0 while
    inference is exercised outside a run session.
    """
    validate_invocation(invocation)
    profile_ = profile(model_id)
    meta = describe(credential_id, root=root)
    mode = meta["mode"]
    if counted is None:
        counted = count_tokens(model_id, invocation, credential_id, mode=mode,
                               base_url=base_url, root=root)
    window = profile_["usable_window_tokens"]
    if counted > window:
        raise ProviderError(
            "The invocation needs %d input tokens; %s admits at most %d"
            % (counted, model_id, window), reason="context_window")
    result = complete(model_id, invocation, credential_id, mode=mode,
                      base_url=base_url, root=root)
    return {
        "invocation_id": "inv-" + str(uuid.uuid4()),
        "model_epoch": model_epoch,
        "model_profile": model_id,
        "provider": profile_["provider"],
        "credential_profile": credential_id,
        "credential_mode": mode,
        "counted_input_tokens": counted,
        "request_id": result["request_id"],
        "stop_reason": result["stop_reason"],
        "blocks": result["blocks"],
        "usage": result["usage"],
    }
