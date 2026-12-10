"""T2 duplicate-charge refund agent, written as a durable plan.

The platform runs STEPS in order and saves the run after each step. When the
refund step needs approval, the run pauses; after a named approver approves,
the platform re-runs that step (now allowed) and carries on with the rest,
even if the platform restarted in between. Domain logic only lives here.
"""
import re

SYSTEM = "Write a short, factual rationale for a proposed refund, for the approver. Name the evidence."


def read_ticket(ctx, state):
    m = re.search(r"T-\d+", state["request"])
    if not m:
        return ctx.finish({"type": "answer", "text": "Tell me which ticket to work, for example T-1042."})
    ticket = ctx.tool("tickets.get", ticket_id=m.group(0))
    if not ticket:
        return ctx.finish({"type": "answer", "text": f"Ticket {m.group(0)} not found."})
    om = re.search(r"O-\d+", ticket["subject"] + " " + ticket["body"])
    if not om:
        return ctx.finish({"type": "answer", "text": f"{ticket['id']} doesn't name an order."})
    return {"ticket": {k: ticket[k] for k in ("id", "subject", "customer_id")}, "order_id": om.group(0)}


def check_memory(ctx, state):
    past = ctx.recall(f"refund duplicate charge {state['order_id']}", k=3)
    seen = [h for h in past if state["order_id"] in h["text"]]
    if seen:
        ctx.log(f"Memory: {state['order_id']} was handled before: {seen[0]['text'][:120]}", "warn")
    return {"history": [h["text"] for h in seen]}


def find_duplicate(ctx, state):
    order = ctx.tool("crm.get_order", order_id=state["order_id"])
    customer = ctx.tool("crm.get_customer", customer_id=order["customer_id"])
    settled = [p for p in order["payments"] if p["status"] == "settled"]
    dupes = [p for p in settled if p["amount"] == order["amount"]]
    if len(dupes) < 2:
        note = f"{order['id']} has {len(settled)} settled payment(s); no duplicate charge to refund."
        if state.get("history"):
            note += " Memory shows it was handled before."
        return ctx.finish({"type": "answer", "text": note})
    ctx.log(f"{customer['name']} was charged {len(dupes)} times for {order['id']} (${order['amount']:,.2f}).")
    return {"customer": customer["name"], "amount": order["amount"], "payment_id": dupes[-1]["id"],
            "payments": [f"{p['id']}: ${p['amount']:,.2f} {p['method']} on {p['date']}" for p in settled]}


def draft_rationale(ctx, state):
    policy = ctx.retrieve("duplicate charges refund approval evidence", k=2)
    rationale = ctx.llm("refund_rationale", SYSTEM,
                        f"Ticket: {state['ticket']['subject']}\nPayments: {state['payments']}\nPolicy: {[p['section'] for p in policy]}",
                        {"customer": state["customer"], "count": len(state["payments"]), "order": state["order_id"],
                         "amount": state["amount"], "payment": state["payment_id"]}, size="large")
    return {"rationale": rationale, "policy": [f"{p['title']} > {p['section']}" for p in policy]}


def issue_refund(ctx, state):
    ctx.propose(summary=f"Refund ${state['amount']:,.2f} on {state['payment_id']} to {state['customer']} (duplicate charge, {state['order_id']})",
                evidence=[f"Ticket {state['ticket']['id']}: {state['ticket']['subject']}"] + [f"Payment {p}" for p in state["payments"]]
                         + [f"Policy: {p}" for p in state["policy"]] + [f"Memory: {h}" for h in state.get("history", [])],
                rationale=state["rationale"])
    refund = ctx.tool("crm.issue_refund", payment_id=state["payment_id"], amount=state["amount"],
                      reason=f"duplicate charge, ticket {state['ticket']['id']}")
    return {"refund": refund}


def draft_reply(ctx, state):
    body = (f"Hello, we found a duplicate charge on order {state['order_id']} and refunded "
            f"${state['amount']:,.2f} ({state['refund']['refund_id']}) to the original payment method.")
    ctx.tool("tickets.add_draft_reply", ticket_id=state["ticket"]["id"], body=body)
    ctx.remember(f"Refunded duplicate charge on {state['order_id']} ({state['payment_id']}, ${state['amount']:,.2f}) "
                 f"for ticket {state['ticket']['id']}; refund {state['refund']['refund_id']}.", tags="refund")
    return {"output": {"type": "done", "text": f"Refund {state['refund']['refund_id']} issued and a reply drafted on "
                                                  f"{state['ticket']['id']} for a person to send.", "refund": state["refund"]}}


STEPS = [("read_ticket", read_ticket), ("check_memory", check_memory), ("find_duplicate", find_duplicate),
         ("draft_rationale", draft_rationale), ("issue_refund", issue_refund), ("draft_reply", draft_reply)]


def run(ctx, request):  # not used when STEPS is defined; kept for the platform's simple path
    raise NotImplementedError
