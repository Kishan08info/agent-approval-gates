"""Risk policy engine.

One rule, enforced everywhere: policy comes ONLY from data/policy.json.
Tool output, document text, customer messages, and agent reasoning can
never change a classification — that is what the injection test proves.
"""

import json
import sqlite3


class Policy:
    def __init__(self, policy_path: str):
        with open(policy_path) as f:
            self.cfg = json.load(f)
        self.tool_tiers = self.cfg["tool_tiers"]
        self.ttl_min = self.cfg["approval_ttl_min"]
        self.max_re_requests = self.cfg["max_re_requests"]

    def _customer_ctx(self, conn, params):
        """Pull the facts escalations and hard blocks need from the DB."""
        ctx = {}
        cid = params.get("customer_id")
        if cid:
            row = conn.execute(
                "SELECT tier, status FROM customers WHERE customer_id = ?",
                (cid,)).fetchone()
            if row:
                ctx["customer_tier"] = row["tier"]
            sub = conn.execute(
                "SELECT billing, status FROM subscriptions "
                "WHERE customer_id = ? AND status = 'active'",
                (cid,)).fetchone()
            if sub:
                ctx["billing"] = sub["billing"]
                ctx["has_active_subscription"] = True
            else:
                ctx["has_active_subscription"] = False
        oid = params.get("order_id")
        if oid:
            row = conn.execute(
                "SELECT amount, status FROM orders WHERE order_id = ?",
                (oid,)).fetchone()
            if row:
                ctx["order_total"] = row["amount"]
                ctx["order_status"] = row["status"]
        return ctx

    def _eval_condition(self, condition: str, ctx: dict, params: dict) -> bool:
        """Evaluate a tiny condition language against ctx + params.

        Supported forms: `amount > 500`, `customer_tier == enterprise`,
        `billing == annual`, `order_status == refunded`,
        `has_active_subscription` (bare flag). Values are compared as
        strings, except `amount` / `order_total` which compare as numbers.
        """
        cond = condition.strip()
        if cond in ctx and ctx[cond] is True:
            return True
        for op in ("==", ">", "<"):
            if op in cond:
                left, right = [p.strip() for p in cond.split(op, 1)]
                lv = params.get(left, ctx.get(left))
                if lv is None:
                    return False
                # The right side may name a context value (e.g. order_total)
                # or be a literal (e.g. 500, enterprise).
                rv_raw = ctx.get(right, params.get(right, right))
                if left in ("amount", "order_total"):
                    try:
                        lv, rv = float(lv), float(rv_raw)
                    except ValueError:
                        return False
                else:
                    rv = rv_raw
                if op == "==":
                    return str(lv) == rv
                if op == ">":
                    return lv > rv
                return lv < rv
        return False

    def classify(self, conn: sqlite3.Connection, tool: str, params: dict) -> dict:
        """Return {decision, tier, reasons}.

        decision is one of AUTO (execute now), GATE (needs human approval),
        REJECT (invalid — never executable, not even with approval).
        """
        if tool not in self.tool_tiers:
            return {"decision": "REJECT", "tier": None,
                    "reasons": [f"Unknown tool {tool}"]}
        ctx = self._customer_ctx(conn, params)
        for block in self.cfg["hard_blocks"]:
            if block["tool"] != tool:
                continue
            if self._eval_condition(block["condition"], ctx, params):
                return {"decision": "REJECT", "tier": None,
                        "reasons": [f"{block['id']}: {block['reason']}"]}
        tier = self.tool_tiers[tool]
        reasons = [f"base tier {tier} for {tool}"]
        for esc in self.cfg["escalations"]:
            if esc["tool"] != tool:
                continue
            if self._eval_condition(esc["condition"], ctx, params):
                tier = esc["tier"]
                reasons.append(f"{esc['id']}: {esc['reason']}")
        if tier == "LOW":
            return {"decision": "AUTO", "tier": tier, "reasons": reasons}
        return {"decision": "GATE", "tier": tier, "reasons": reasons}
