"""Compatibility shim: canonical implementation lives in ``core.runners``."""

from core.runners import *  # noqa: F401, F403
from core.runners import _parse_agy_event, _parse_opencode_event, _parse_pi_event  # noqa: F401
