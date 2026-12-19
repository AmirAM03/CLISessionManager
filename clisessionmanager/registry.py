"""All supported agentic tools. Add a provider here to support a new tool."""

from .antigravity.provider import PROVIDERS as _ANTIGRAVITY
from .claudecode.provider import PROVIDERS as _CLAUDE
from .claudedesktop.provider import PROVIDERS as _DESKTOP
from .deepseekharness.provider import PROVIDERS as _DSH
from .opencode.provider import PROVIDERS as _OPENCODE

PROVIDERS = [*_CLAUDE, *_DESKTOP, *_ANTIGRAVITY, *_DSH, *_OPENCODE]


def get(key):
    key = key.strip().lower()
    for p in PROVIDERS:
        if key == p.key or key in p.aliases:
            return p
    raise KeyError(f"unknown tool '{key}' (supported: {', '.join(p.key for p in PROVIDERS)})")


def detected():
    return [p for p in PROVIDERS if p.detected()]
