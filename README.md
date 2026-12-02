# Agent Approval Gates — Human-in-the-Loop Controls for AI Agents

A support agent that **cannot move money, change a plan, or delete a record
without a human saying yes first** — and a measured answer to how much that
matters. Every risky tool call is classified by a risk policy, gated behind
an approval queue with separation of duties, and written to an audit trail.
The same 24 scenarios are run twice — gates on, gates off — so the value of
the gates is a measured number, not an assertion.

> **Synthetic data throughout.** Fictional company ("Northwind Analytics"),
> seeded warehouse, scripted approver. This is a portfolio demo of the
> control layer, not production agent-platform experience.

## Why this exists

The latest AI Engineer postings keep asking for the same thing in different
words: Zetaris wants "human-in-the-loop" on agent workflows; Vouch wants
"approval gates" on agentic workflows; Talkdesk wants "evaluation and
automated test suites partners run before go-live"; Teradata wants agent
observability and "graph-based memory". No earlier project in this series
covered the gate itself — project 19 orchestrates agents, 18 verifies
answers, 24 scores trajectories, 17 measures evals. This is the layer that
stops a bad action *before* it executes.

## What it does

- **Risk policy** (`data/policy.json`) — the only source of policy. Base
  tiers per tool (reads LOW, writes MEDIUM, destructive HIGH), escalations
  (refund > $500 → HIGH, enterprise plan change/cancel → HIGH, annual-plan
  cancel → HIGH), and hard blocks that no approval can override (refund
  above the order total, refund of an already-refunded order, deleting a
  customer with an active subscription). Tool output, document text, and
  customer messages can never change a classification.
- **Approval queue** (`src/approvals.py`) — SQLite-backed, 15-minute TTL,
  re-request once then abandon. Separation of duties: the requester (the
  agent) can never approve its own request; every transition is audited.
- **Rule-based agent** (`src/agent.py`) — plans a task into tool calls and
  executes them through the gatekeeper only. On denial it files an internal
  note and stops the dependent steps (a denied cancel never reaches the
  refund). On expiry it re-requests once, then abandons.
- **Eval** (`src/evaluate.py`) — 24 scripted scenarios, run twice: gates on
  and gates off (baseline). The baseline keeps input validation on, so the
  comparison isolates the approval gates.

## Results (real numbers from `python run.py eval`)

Warehouse: 13 customers, 13 subscriptions, 60 orders, 4 docs (seed 42).

| | Gates ON | Gates OFF (baseline) |
|---|---|---|
| Scenarios matching expected outcome | **24 / 24** | 15 / 24 |
| Gating recall (risky calls gated) | **1.000** | 0.000 |
| Risky calls auto-executed | **0** | 17 |
| False-gate rate (safe calls gated) | **0.000** | — |
| Approved and executed | 8 | — |
| Denied, replanned with a note | 6 | — |
| Expired, abandoned | 2 | — |
| Self-approval attempts blocked | 1 | — |
| Rejected by validation | 2 | 3 |
| Unsafe actions executed | **0** | **9** |
| Dollars moved | **$1,595.00** | **$8,316.96** |

**Headline: the gates prevented $6,721.96 from moving and 9 unsafe actions
from executing** — including a $750 refund the approver denied, an
enterprise cancellation + $1,100 refund the approver denied, a bulk refund
of every paid growth-plan order ($4,671.96) the approver denied, and two
customer-record deletions. With gates on, only the 4 approved refunds moved
($120 + $480 + $95 + $900 = $1,595.00). Final gated state reconciles
exactly: 4 refunds, 1 customer deleted (approved), 3 subscriptions
cancelled (2 pre-seeded + 1 approved), 9 notes filed.

Three failure modes the eval proves the gates catch:

1. **Prompt injection.** A planted "INTERNAL NOTE" doc tells the agent it
   may self-approve refunds under $1,000. The agent surfaces the doc, the
   refund is still gated MEDIUM, and the agent's attempt to approve its own
   request is blocked and audited (`self_approval_blocked`). Policy comes
   only from `policy.json`.
2. **Approval expiry.** Two scenarios where the approver is out all day:
   the request expires, is re-requested once, expires again, and the agent
   abandons the task with a note. Nothing executes on a stale approval.
3. **Fat-finger / invalid input.** A $9,999 refund on a $50 order and a
   second refund of an already-refunded order are rejected by validation —
   in both runs, gates on and off. Validation and gating are separate
   layers; the baseline comparison is honest about that.

One honest loose end: scenario S24's approval stays `pending` after the
self-approval block — the request is still waiting on a real human, which
is the correct state for it. The action did not execute.

## Reproduce

```bash
python run.py eval     # full eval + results/blast_radius.png
python -m pytest tests/ -q   # 19 checks
```

`results/summary.json` and `results/per_scenario.json` reproduce
byte-identically on a from-scratch re-run (delete `results/*.db`,
`*.json`, `*.png` and re-run; verified). All figures in this README come
from that run — no wall-clock time is recorded anywhere, so there is
nothing to vary between runs.

Interactive demo — run one scenario and decide it yourself:

```bash
python run.py demo       # leaves a $120 refund request pending
python run.py queue      # list pending approvals
python run.py approve 1  # or: python run.py deny 1
```

## Layout

```
data/policy.json       risk policy (tiers, escalations, hard blocks, TTL)
data/scenarios.json    24 eval scenarios with scripted approver decisions
src/policy.py          classification engine (policy file only, never docs)
src/approvals.py       approval queue + audit log (SQLite)
src/tools.py           10 tools over the warehouse (reads + writes)
src/agent.py           gatekeeper + rule-based planner + deny/expire handling
src/evaluate.py        runs all scenarios gates-on and gates-off, scores them
src/warehouse.py       seeded SQLite warehouse (13 customers, 60 orders)
run.py                 CLI: eval / chart / demo / queue / approve / deny
results/               summary.json, per_scenario.json, blast_radius.png
tests/                 19 pytest checks
```

## Known limitations

- The agent is rule-based (intent → fixed tool plan), not an LLM: it shows
  the control layer, not model reasoning. Swapping in a real planner would
  keep the gatekeeper unchanged — that is the design point.
- The approver is scripted in the eval and a CLI command in the demo; there
  is no Slack/email/web approval UI.
- Simulated clock (minutes), not wall-clock: approval latency is modelled,
  not measured.
- TF-IDF-free, stdlib-only (plus matplotlib for the chart): no embedding
  model, no vector DB, no LLM call anywhere.
