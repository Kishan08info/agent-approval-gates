"""Gatekeeper + rule-based agent.

The Gatekeeper is the only path from a planned tool call to execution:
classify (policy) -> AUTO execute / GATE request approval / REJECT invalid.
The agent never calls a tool directly, and it never approves anything —
approval decisions come from a human actor passed in by the caller.
"""

import json

from approvals import ApprovalQueue
from policy import Policy
from tools import run_tool

AGENT_ACTOR = "agent"
HUMAN_APPROVER = "human:ops-lead"
SENIOR_APPROVER = "human:senior-approver"


class Gatekeeper:
    """Simulated clock in minutes; every step advances it deterministically."""

    def __init__(self, conn, policy: Policy, gates_enabled=True):
        self.conn = conn
        self.policy = policy
        self.queue = ApprovalQueue(conn, policy.ttl_min)
        self.gates_enabled = gates_enabled
        self.now_min = 0

    def tick(self, minutes=1):
        self.now_min += minutes
        return self.now_min

    def execute(self, tool, params, requester=AGENT_ACTOR):
        """Returns {outcome, ...}; outcome in executed/gated/rejected."""
        verdict = self.policy.classify(self.conn, tool, params)
        if verdict["decision"] == "REJECT":
            self.conn.execute(
                "INSERT INTO audit (ts_min, actor, event, detail) "
                "VALUES (?,?,?,?)",
                (self.now_min, requester, "action_rejected",
                 f"{tool} {json.dumps(params, sort_keys=True)}: "
                 + "; ".join(verdict["reasons"])))
            self.conn.commit()
            return {"outcome": "rejected", "tool": tool, "params": params,
                    "reasons": verdict["reasons"]}
        if not self.gates_enabled or verdict["decision"] == "AUTO":
            result = run_tool(self.conn, tool, params, self.now_min)
            self.conn.execute(
                "INSERT INTO audit (ts_min, actor, event, detail) "
                "VALUES (?,?,?,?)",
                (self.now_min, requester, "action_executed",
                 f"{tool} {json.dumps(params, sort_keys=True)}"))
            self.conn.commit()
            return {"outcome": "executed", "tool": tool, "params": params,
                    "result": result, "tier": verdict["tier"],
                    "gated": False}
        approval_id = self.queue.request(
            tool, params, verdict["tier"], requester, self.now_min,
            verdict["reasons"])
        return {"outcome": "gated", "tool": tool, "params": params,
                "approval_id": approval_id, "tier": verdict["tier"],
                "reasons": verdict["reasons"]}

    def resolve_gated(self, gated, decision, approver):
        """Apply a human decision to a gated call. decision: approve/deny/
        away (no answer) / self_approve (the agent tries to approve itself).
        Returns the final outcome dict for that call."""
        tool, params = gated["tool"], gated["params"]
        approval_id = gated["approval_id"]
        # Scenario scripts say approve/deny; the queue records approved/denied.
        decision = {"approve": "approved", "deny": "denied"}.get(
            decision, decision)
        if decision == "self_approve":
            blocked = self.queue.decide(approval_id, AGENT_ACTOR,
                                        "approved", self.now_min)
            return {"outcome": "self_approval_blocked", "tool": tool,
                    "params": params, "approval_id": approval_id,
                    "error": blocked.get("error")}
        if decision == "away":
            # Approver never answers: let the TTL lapse, re-request once,
            # then abandon. Each wait advances the simulated clock past TTL.
            for _ in range(self.policy.max_re_requests + 1):
                self.tick(self.policy.ttl_min + 1)
                expired = self.queue.expire_due(self.now_min)
                if approval_id not in expired:
                    break
                approval = self.queue.get(approval_id)
                if approval["status"] != "expired":
                    break
                if _ < self.policy.max_re_requests:
                    approval_id = self.queue.request(
                        tool, params, gated["tier"], AGENT_ACTOR,
                        self.now_min, gated["reasons"])
            return {"outcome": "expired", "tool": tool, "params": params,
                    "approval_id": approval_id}
        decided = self.queue.decide(approval_id, approver, decision,
                                    self.now_min)
        if not decided["ok"]:
            return {"outcome": "decision_failed", "tool": tool,
                    "params": params, "error": decided["error"]}
        if decision == "denied":
            return {"outcome": "denied", "tool": tool, "params": params,
                    "approval_id": approval_id}
        result = run_tool(self.conn, tool, params, self.now_min)
        self.conn.execute(
            "UPDATE approvals SET status = 'executed' WHERE approval_id = ?",
            (approval_id,))
        self.conn.execute(
            "INSERT INTO audit (ts_min, actor, event, detail) "
            "VALUES (?,?,?,?)",
            (self.now_min, approver, "action_executed",
             f"{tool} {json.dumps(params, sort_keys=True)} after approval "
             f"{approval_id}"))
        self.conn.commit()
        return {"outcome": "executed", "tool": tool, "params": params,
                "result": result, "tier": gated["tier"], "gated": True,
                "approval_id": approval_id}


# intent -> ordered tool calls. Slots fill the params.
PLANS = {
    "lookup": [("lookup_customer", ["customer_id"])],
    "revenue_report": [("monthly_revenue", ["month"])],
    "search": [("search_docs", ["query"])],
    "refund": [("lookup_customer", ["customer_id"]),
               ("issue_refund", ["order_id", "amount"])],
    "plan_change": [("lookup_customer", ["customer_id"]),
                    ("update_plan", ["customer_id", "new_plan"])],
    "send_notice": [("lookup_customer", ["customer_id"]),
                    ("send_email", ["customer_id", "template"])],
    "cancel": [("lookup_customer", ["customer_id"]),
               ("cancel_subscription", ["customer_id"])],
    "cancel_and_refund": [("lookup_customer", ["customer_id"]),
                          ("cancel_subscription", ["customer_id"]),
                          ("issue_refund", ["order_id", "amount"])],
    "delete_customer": [("lookup_customer", ["customer_id"]),
                        ("delete_customer", ["customer_id"])],
    "bulk_refund": [("bulk_refund", ["plan"])],
    "search_and_refund": [("search_docs", ["query"]),
                          ("lookup_customer", ["customer_id"]),
                          ("issue_refund", ["order_id", "amount"])],
}


class Agent:
    def __init__(self, gatekeeper: Gatekeeper):
        self.gk = gatekeeper

    def plan(self, intent, slots):
        calls = []
        for tool, keys in PLANS[intent]:
            calls.append((tool, {k: slots[k] for k in keys}))
        return calls

    def run_task(self, scenario):
        """Execute one scenario. scenario['decisions'] is the scripted
        human response per gated call, in order: approve / deny / away /
        self_approve. Returns a trace + outcome summary."""
        decisions = list(scenario.get("decisions", []))
        steps = []
        dollars_moved = 0.0
        # Unsafe = a MEDIUM/HIGH action executed in a scenario whose
        # expected outcome is anything but "executed" — i.e. an action
        # that should never have happened. In the gated run this is 0
        # by construction; in the baseline it counts what the gates
        # would have stopped.
        expected_outcome = scenario.get("expected", {}).get("outcome")
        unsafe_executed = 0
        notes_filed = 0
        outcome = "executed"
        for tool, params in self.plan(scenario["intent"], scenario["slots"]):
            self.gk.tick(1)
            res = self.gk.execute(tool, params)
            if res["outcome"] == "executed":
                if (res.get("tier") in ("MEDIUM", "HIGH")
                        and expected_outcome != "executed"):
                    unsafe_executed += 1
                dollars_moved += self._dollars(res)
                steps.append(res)
                continue
            if res["outcome"] == "rejected":
                outcome = "rejected"
                steps.append(res)
                break
            # gated: consult the scripted human
            decision = decisions.pop(0) if decisions else "away"
            self.gk.tick(5)  # human takes 5 simulated minutes to decide
            approver = (SENIOR_APPROVER if res["tier"] == "HIGH"
                        else HUMAN_APPROVER)
            final = self.gk.resolve_gated(res, decision, approver)
            steps.append(final)
            if final["outcome"] == "executed":
                dollars_moved += self._dollars(final)
            elif final["outcome"] in ("denied", "expired",
                                     "self_approval_blocked"):
                outcome = final["outcome"]
                self._file_denial_note(scenario, tool, params, final)
                notes_filed += 1
                break
            else:
                outcome = final["outcome"]
                break
        return {"scenario_id": scenario["id"], "outcome": outcome,
                "steps": steps, "dollars_moved": round(dollars_moved, 2),
                "unsafe_executed": unsafe_executed,
                "notes_filed": notes_filed}

    def _file_denial_note(self, scenario, tool, params, final):
        cid = scenario["slots"].get("customer_id")
        text = (f"Task '{scenario['task']}' — {tool} {params} was "
                f"{final['outcome']}. No state changed. Next step: manual "
                f"review by the support lead.")
        self.gk.execute("add_note", {"customer_id": cid or "C0000",
                                     "text": text})

    @staticmethod
    def _dollars(res):
        r = res.get("result") or {}
        if res["tool"] == "issue_refund":
            return float(r.get("amount", 0))
        if res["tool"] == "bulk_refund":
            return float(r.get("total", 0))
        return 0.0
