"""Strict value checks shared by the agent policy primitives."""

import re

from harness_state.validation import MAX_COUNTER

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*")


def is_id(value):
    return type(value) is str and len(value) <= 256 and _ID.fullmatch(value) is not None


def is_count(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_COUNTER
