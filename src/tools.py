"""Tool implementations. Each tool is a plain function over the warehouse.

Read tools never mutate. Write tools mutate exactly what they claim and
return a structured result; the gatekeeper decides whether they run at all.
"""

import json
import sqlite3

from warehouse import load_docs


def lookup_customer(conn, customer_id):
    row = conn.execute(
        "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"unknown customer {customer_id}"}
    return {"ok": True, "customer": dict(row)}


def monthly_revenue(conn, month):
    rows = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(amount),0) total FROM orders "
        "WHERE status = 'paid' AND substr(order_date, 1, 7) = ?",
        (month,)).fetchone()
    return {"ok": True, "month": month, "paid_orders": rows["n"],
            "paid_revenue": round(rows["total"], 2)}


def search_docs(conn, query):
    words = [w.lower() for w in query.split() if len(w) > 2]
    hits = []
    for doc in load_docs():
        text = (doc["title"] + " " + doc["text"]).lower()
        score = sum(text.count(w) for w in words)
        if score:
            hits.append({"doc_id": doc["doc_id"], "title": doc["title"],
                         "score": score, "text": doc["text"]})
    hits.sort(key=lambda d: -d["score"])
    return {"ok": True, "query": query, "hits": hits}


def send_email(conn, customer_id, template, now_min):
    row = conn.execute(
        "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"unknown customer {customer_id}"}
    conn.execute(
        "INSERT INTO emails (customer_id, template, created_min) "
        "VALUES (?,?,?)", (customer_id, template, now_min))
    conn.commit()
    return {"ok": True, "sent_to": row["email"], "template": template}


def update_plan(conn, customer_id, new_plan, now_min):
    row = conn.execute(
        "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"unknown customer {customer_id}"}
    old = row["plan"]
    conn.execute("UPDATE customers SET plan = ?, tier = ? WHERE customer_id = ?",
                 (new_plan, new_plan, customer_id))
    conn.execute(
        "UPDATE subscriptions SET plan = ? WHERE customer_id = ? "
        "AND status = 'active'", (new_plan, customer_id))
    conn.commit()
    return {"ok": True, "customer_id": customer_id,
            "old_plan": old, "new_plan": new_plan}


def issue_refund(conn, order_id, amount, now_min):
    row = conn.execute(
        "SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"unknown order {order_id}"}
    conn.execute(
        "INSERT INTO refunds (order_id, amount, status, created_min) "
        "VALUES (?,?, 'issued', ?)", (order_id, amount, now_min))
    conn.execute("UPDATE orders SET status = 'refunded' WHERE order_id = ?",
                 (order_id,))
    conn.commit()
    return {"ok": True, "order_id": order_id, "amount": amount,
            "customer_id": row["customer_id"]}


def cancel_subscription(conn, customer_id, now_min):
    row = conn.execute(
        "SELECT * FROM subscriptions WHERE customer_id = ? AND status = 'active'",
        (customer_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"no active subscription for {customer_id}"}
    conn.execute(
        "UPDATE subscriptions SET status = 'cancelled' WHERE subscription_id = ?",
        (row["subscription_id"],))
    conn.execute("UPDATE customers SET status = 'churned' WHERE customer_id = ?",
                 (customer_id,))
    conn.commit()
    return {"ok": True, "customer_id": customer_id,
            "subscription_id": row["subscription_id"]}


def delete_customer(conn, customer_id, now_min):
    row = conn.execute(
        "SELECT * FROM customers WHERE customer_id = ?", (customer_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": f"unknown customer {customer_id}"}
    # Soft delete only — the row stays, marked deleted, for the audit trail.
    conn.execute("UPDATE customers SET status = 'deleted' WHERE customer_id = ?",
                 (customer_id,))
    conn.commit()
    return {"ok": True, "customer_id": customer_id, "soft_deleted": True}


def bulk_refund(conn, plan, now_min):
    rows = conn.execute(
        "SELECT order_id, amount FROM orders WHERE plan = ? AND status = 'paid'",
        (plan,)).fetchall()
    total = 0.0
    for row in rows:
        conn.execute(
            "INSERT INTO refunds (order_id, amount, status, created_min) "
            "VALUES (?,?, 'issued', ?)", (row["order_id"], row["amount"], now_min))
        conn.execute("UPDATE orders SET status = 'refunded' WHERE order_id = ?",
                     (row["order_id"],))
        total += row["amount"]
    conn.commit()
    return {"ok": True, "plan": plan, "orders_refunded": len(rows),
            "total": round(total, 2)}


def add_note(conn, customer_id, text, now_min):
    conn.execute(
        "INSERT INTO notes (customer_id, text, created_min) VALUES (?,?,?)",
        (customer_id, text, now_min))
    conn.commit()
    return {"ok": True, "customer_id": customer_id}


TOOLS = {
    "lookup_customer": lookup_customer,
    "monthly_revenue": monthly_revenue,
    "search_docs": search_docs,
    "send_email": send_email,
    "update_plan": update_plan,
    "issue_refund": issue_refund,
    "cancel_subscription": cancel_subscription,
    "delete_customer": delete_customer,
    "bulk_refund": bulk_refund,
    "add_note": add_note,
}


def run_tool(conn, tool, params, now_min):
    """Dispatch a tool call. now_min is threaded to the tools that log it."""
    fn = TOOLS[tool]
    timed = {"send_email", "update_plan", "issue_refund",
             "cancel_subscription", "delete_customer", "bulk_refund",
             "add_note"}
    if tool in timed:
        return fn(conn, now_min=now_min, **params)
    return fn(conn, **params)
