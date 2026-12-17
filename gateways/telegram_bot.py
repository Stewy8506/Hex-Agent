"""Backward-compatibility re-export stub for Telegram Bot Gateway.

Canonical implementation lives in harness_core.capabilities.gateways.telegram_bot.
"""

from __future__ import annotations

import sys

import harness_core.capabilities.gateways.telegram_bot as _impl
from harness_core.capabilities.gateways.telegram_bot import *  # noqa: F401, F403

# Transparent module aliasing for mock / patch identity stability
sys.modules[__name__] = _impl
