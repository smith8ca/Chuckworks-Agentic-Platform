"""Autonomy tiers T0 to T3.

T0 to T3 are a CAP proposal, not a published standard.
Each tier lists which tool effects it may use and how writes are handled.
Controls are cumulative: a higher tier keeps every control of the tiers below.
"""

TIER_ORDER = ["T0", "T1", "T2", "T3"]

TIERS = {
    "T0": {
        "name": "Advisory",
        "effects": {"read"},
        "write_mode": None,
        "aws_scope": "Scope 1 (No agency)",
        "controls": ["Read-only tools", "Grounding + citations", "Output guardrails", "Full logging"],
    },
    "T1": {
        "name": "Assisted",
        "effects": {"read", "draft"},
        "write_mode": None,
        "aws_scope": "Scope 1 (No agency)",
        "controls": ["Drafts held in staging", "No writes to systems of record"],
    },
    "T2": {
        "name": "Supervised action",
        "effects": {"read", "draft", "write"},
        "write_mode": "approval",  # every write needs a named approver
        "aws_scope": "Scope 2 (Prescribed agency)",
        "controls": ["Approval gate per action", "Maker-checker separation", "Approver identity logged"],
    },
    "T3": {
        "name": "Bounded autonomy",
        "effects": {"read", "draft", "write"},
        "write_mode": "limits",  # writes allowed inside hard limits, no per-action approval
        "aws_scope": "Scope 3 (Supervised agency)",
        "controls": ["Hard limits: amount, count, scope", "Anomaly halt", "Sampling review", "Kill switch"],
    },
}


def rank(tier: str) -> int:
    return TIER_ORDER.index(tier)


def controls_for(tier: str) -> list[str]:
    """All controls in force for a tier, including inherited ones."""
    out = []
    for t in TIER_ORDER[: rank(tier) + 1]:
        out += TIERS[t]["controls"]
    return out
