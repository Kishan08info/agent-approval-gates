"""CLI for the approval-gates demo.

    python run.py eval        run the 24-scenario eval (gates on + baseline)
    python run.py chart       redraw results/blast_radius.png from summary.json
    python run.py demo        seed a demo DB and run one scenario, leaving its
                              approval pending so you can decide it yourself
    python run.py queue       list pending approvals in the demo DB
    python run.py approve N   approve pending approval N as a human
    python run.py deny N      deny pending approval N as a human
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "src"))

from agent import Agent, Gatekeeper, HUMAN_APPROVER  # noqa: E402
from approvals import ApprovalQueue  # noqa: E402
from evaluate import load_scenarios, main as eval_main  # noqa: E402
from policy import Policy  # noqa: E402
from tools import run_tool  # noqa: E402
from warehouse import connect, seed  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
RESULTS = os.path.join(BASE, "results")
DEMO_DB = os.path.join(RESULTS, "demo.db")


def make_chart():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    with open(os.path.join(RESULTS, "summary.json")) as f:
        summary = json.load(f)
    with open(os.path.join(RESULTS, "per_scenario.json")) as f:
        per = json.load(f)
    scenarios = {s["id"]: s for s in
                 load_scenarios(os.path.join(DATA, "scenarios.json"))}

    def split(rows):
        legit = unsafe = 0.0
        for r in rows:
            if scenarios[r["scenario_id"]]["expected"]["outcome"] == "executed":
                legit += r["dollars_moved"]
            else:
                unsafe += r["dollars_moved"]
        return legit, unsafe

    on_legit, on_unsafe = split(per["gates_on"])
    off_legit, off_unsafe = split(per["gates_off"])
    labels = ["Gates ON", "Gates OFF\n(baseline)"]
    legit = [on_legit, off_legit]
    unsafe = [on_unsafe, off_unsafe]
    x = range(len(labels))
    fig, ax = plt.subplots(figsize=(7, 4.2))
    ax.bar(x, legit, label="Approved, legitimate refunds", color="#2e7d32")
    ax.bar(x, unsafe, bottom=legit, label="Unsafe actions that executed",
           color="#c62828")
    ax.set_xticks(list(x))
    ax.set_xticklabels(labels)
    ax.set_ylabel("Dollars moved ($)")
    ax.set_title("What the approval gates prevent (24 scenarios)")
    ax.legend()
    for i, (l, u) in enumerate(zip(legit, unsafe)):
        ax.text(i, l + u + max(unsafe + legit) * 0.02,
                f"${l + u:,.2f}", ha="center", fontsize=10)
    fig.tight_layout()
    out = os.path.join(RESULTS, "blast_radius.png")
    fig.savefig(out, dpi=150)
    print(f"wrote {out} (legit on/off ${on_legit:,.2f}/${off_legit:,.2f}, "
          f"unsafe on/off ${on_unsafe:,.2f}/${off_unsafe:,.2f})")


def cmd_eval():
    summary = eval_main()
    make_chart()
    h = summary["headline"]
    print("\nHEADLINE: with gates, "
          f"{h['unsafe_actions_with_gates']} unsafe actions executed and "
          f"${h['dollars_moved_with_gates']:,.2f} moved; without gates, "
          f"{h['unsafe_actions_without_gates']} unsafe actions and "
          f"${h['dollars_moved_without_gates']:,.2f} moved "
          f"(${h['dollars_prevented']:,.2f} prevented).")


def cmd_demo():
    if os.path.exists(DEMO_DB):
        os.remove(DEMO_DB)
    conn = connect(DEMO_DB)
    seed(conn)
    policy = Policy(os.path.join(DATA, "policy.json"))
    gk = Gatekeeper(conn, policy, gates_enabled=True)
    agent = Agent(gk)
    scenarios = {s["id"]: s for s in
                 load_scenarios(os.path.join(DATA, "scenarios.json"))}
    # Run S06 but stop at the gate: decide nothing, so the approval stays
    # pending for the human to approve/deny from the CLI.
    sc = scenarios["S06"]
    res = gk.execute("lookup_customer", {"customer_id": "C0002"})
    print("lookup:", res["outcome"])
    gated = gk.execute("issue_refund",
                       {"order_id": "O0001", "amount": 120.0})
    print(f"refund request gated: approval {gated['approval_id']} "
          f"tier={gated['tier']} — decide it with:")
    print(f"  python run.py approve {gated['approval_id']}")
    print(f"  python run.py deny {gated['approval_id']}")
    conn.close()


def _decide(approval_id, decision):
    conn = connect(DEMO_DB)
    policy = Policy(os.path.join(DATA, "policy.json"))
    queue = ApprovalQueue(conn, policy.ttl_min)
    row = queue.get(approval_id)
    if row is None:
        print(f"no approval {approval_id}")
        return
    if row["status"] != "pending":
        print(f"approval {approval_id} is {row['status']}")
        return
    out = queue.decide(approval_id, HUMAN_APPROVER, decision, now_min=10)
    if not out["ok"]:
        print("decision failed:", out["error"])
        return
    if decision == "approved":
        params = json.loads(row["params_json"])
        result = run_tool(conn, row["tool"], params, 10)
        conn.execute(
            "UPDATE approvals SET status = 'executed' WHERE approval_id = ?",
            (approval_id,))
        conn.commit()
        print(f"approved + executed: {result}")
    else:
        print(f"denied approval {approval_id}: {row['tool']} not executed")
    conn.close()


def cmd_queue():
    conn = connect(DEMO_DB)
    rows = conn.execute(
        "SELECT * FROM approvals ORDER BY approval_id").fetchall()
    for r in rows:
        print(dict(r))
    conn.close()


def main():
    os.makedirs(RESULTS, exist_ok=True)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "eval"
    if cmd == "eval":
        cmd_eval()
    elif cmd == "chart":
        make_chart()
    elif cmd == "demo":
        cmd_demo()
    elif cmd == "queue":
        cmd_queue()
    elif cmd in ("approve", "deny") and len(sys.argv) == 3:
        _decide(int(sys.argv[2]), "approved" if cmd == "approve" else "denied")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
