"""Audit rules.

Importing this package registers the default rule set. Rules are grouped by what
they reason about rather than by severity, so that adding a clause type touches
exactly one module.
"""

from .base import Rule, RuleContext, all_rules, register  # noqa: F401
from . import entitlements, hygiene, pricing, terms  # noqa: F401,E402

__all__ = ["Rule", "RuleContext", "all_rules", "register"]
