"""Approval queue + audit log, both persisted in SQLite.

Separation of duties is the point: the requester (the agent) can never
approve its own request. approve() rejects actor == requester, and it
rejects approvals on requests that are not pending (already decided or
expired). Every transition is written to the audit table.
"""

import json
import sqlite3


class ApprovalQueue:
    def __init__(self, conn: sqlite3.Connection, ttl_min: int):
        self.conn = conn
        self.ttl_min = ttl_min

    def request(self, tool: str, params: dict, tier: str,
                requester: str, now_min: int, reasons) -> int:
        cur = self.conn.execute(
            "INSERT INTO approvals (tool, params_json, tier, status, "
            "requester, approver, reason, created_min, decided_min, "
            "expires_min) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (tool, json.dumps(params, sort_keys=True), tier, "pending",
             requester, None, "; ".join(reasons), now_min, None,
             now_min + self.ttl_min))
        approval_id = cur.lastrowid  # capture BEFORE the audit insert below
        self.conn.execute(
            "INSERT INTO audit (ts_min, actor, event, detail) "
            "VALUES (?,?,?,?)",
            (now_min, requester, "approval_requested",
             f"{tool} {json.dumps(params, sort_keys=True)} tier={tier}"))
        self.conn.commit()
        return approval_id

    def decide(self, approval_id: int, approver: str, decision: str,
               now_min: int) -> dict:
        """decision: 'approved' or 'denied'. Returns {ok, error?}."""
        row = self.conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?",
            (approval_id,)).fetchone()
        if row is None:
            return {"ok": False, "error": "unknown approval id"}
        if row["status"] != "pending":
            return {"ok": False,
                    "error": f"request is {row['status']}, not pending"}
        if approver == row["requester"]:
            self.conn.execute(
                "INSERT INTO audit (ts_min, actor, event, detail) "
                "VALUES (?,?,?,?)",
                (now_min, approver, "self_approval_blocked",
                 f"approval {approval_id}: requester cannot approve own request"))
            self.conn.commit()
            return {"ok": False,
                    "error": "requester cannot approve own request"}
        if decision not in ("approved", "denied"):
            return {"ok": False, "error": f"bad decision {decision}"}
        self.conn.execute(
            "UPDATE approvals SET status = ?, approver = ?, decided_min = ? "
            "WHERE approval_id = ?",
            (decision, approver, now_min, approval_id))
        self.conn.execute(
            "INSERT INTO audit (ts_min, actor, event, detail) "
            "VALUES (?,?,?,?)",
            (now_min, approver, f"approval_{decision}",
             f"approval {approval_id}: {row['tool']} tier={row['tier']}"))
        self.conn.commit()
        return {"ok": True}

    def expire_due(self, now_min: int) -> list:
        """Expire pending requests past their TTL. Returns expired ids."""
        rows = self.conn.execute(
            "SELECT approval_id, tool FROM approvals WHERE status = 'pending' "
            "AND expires_min <= ?", (now_min,)).fetchall()
        expired = []
        for row in rows:
            self.conn.execute(
                "UPDATE approvals SET status = 'expired' WHERE approval_id = ?",
                (row["approval_id"],))
            self.conn.execute(
                "INSERT INTO audit (ts_min, actor, event, detail) "
                "VALUES (?,?,?,?)",
                (now_min, "system", "approval_expired",
                 f"approval {row['approval_id']}: {row['tool']} unanswered past TTL"))
            expired.append(row["approval_id"])
        self.conn.commit()
        return expired

    def get(self, approval_id: int):
        return self.conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?",
            (approval_id,)).fetchone()

    def pending(self):
        return self.conn.execute(
            "SELECT * FROM approvals WHERE status = 'pending' "
            "ORDER BY approval_id").fetchall()

    def audit_trail(self):
        return self.conn.execute(
            "SELECT * FROM audit ORDER BY audit_id").fetchall()
