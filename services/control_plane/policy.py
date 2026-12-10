"""Security rail: tool-call policy, checked in the tool gateway before every call.

Stands in for a policy service such as Cedar. Decisions: allow, deny or
needs_approval. Tool metadata (effect, minimum tier, scope) comes from the
tool servers' MCP tool descriptions, so the platform doesn't hard-code tools.
"""
from dataclasses import dataclass, field

from .tiers import TIERS, rank


@dataclass
class Decision:
    outcome: str
    reasons: list = field(default_factory=list)
    checks: list = field(default_factory=list)

    def to_dict(self):
        return {"outcome": self.outcome, "reasons": self.reasons, "checks": self.checks}


class PolicyEngine:
    def __init__(self):
        self.kill_switch = False

    def authorize(self, manifest, tool, args, ctx) -> Decision:
        """manifest: dict; tool: catalog entry dict or None; ctx: run state dict."""
        checks, reasons = [], []

        def check(name, ok, why=None):
            checks.append([name, bool(ok)])
            if not ok and why:
                reasons.append(why)

        name = (tool or {}).get("name", "?")
        if tool is None:
            check("Tool is registered", False, "tool is not in the tool catalog")
            return Decision("deny", reasons, checks)
        check("Tool is registered", True)
        tier = manifest["tier"]
        check("Tool declared in solution manifest", name in manifest["tools"], f"'{name}' isn't declared in the {manifest['solution']} manifest")
        check(f"Tier {tier} meets tool minimum {tool['min_tier']}", rank(tier) >= rank(tool["min_tier"]),
              f"'{name}' needs tier {tool['min_tier']}; {manifest['solution']} is {tier}")
        check(f"Effect '{tool['effect']}' allowed at {tier}", tool["effect"] in TIERS[tier]["effects"],
              f"{tier} solutions can't use '{tool['effect']}' tools")
        check(f"Data scope '{tool['scope']}' declared", tool["scope"] in manifest["data_scopes"],
              f"'{tool['scope']}' data is outside the manifest's data scopes")
        if tool["effect"] == "write":
            check("Kill switch off", not self.kill_switch, "Kill switch is on: all writes are halted")
        if reasons:
            return Decision("deny", reasons, checks)
        if tool["effect"] != "write":
            return Decision("allow", reasons, checks)

        mode = TIERS[tier]["write_mode"]
        if mode == "approval":
            ap = ctx.get("approval")
            if ap is None:
                checks.append(["Named approval on record", False])
                return Decision("needs_approval", [f"{tier} write: a named approver must approve this action"], checks)
            check("Named approval on record", ap.get("status") == "approved", "approval is not in approved state")
            check("Maker and checker are different people", ap.get("approver") != ap.get("requester"),
                  "maker-checker: the requester can't approve their own action")
            check("Approval matches this exact action", ap.get("tool") == name and ap.get("args") == args,
                  "the approved action differs from the one being executed")
            return Decision("deny" if reasons else "allow", reasons, checks)
        if mode == "limits":
            lim = manifest.get("limits", {})
            amt = abs(float(args.get("amount", 0)))
            done = ctx.get("writes", 0)
            check(f"Amount within limit (${amt:,.2f} <= ${lim.get('max_amount', 0):,.2f})", amt <= lim.get("max_amount", 0),
                  f"${amt:,.2f} is over the ${lim.get('max_amount', 0):,.2f} per-action limit")
            check(f"Action count within limit ({done + 1} <= {lim.get('max_actions_per_run', 0)})",
                  done + 1 <= lim.get("max_actions_per_run", 0), "per-run action limit reached")
            return Decision("deny" if reasons else "allow", reasons, checks)
        return Decision("deny", ["no write mode for this tier"], checks)
