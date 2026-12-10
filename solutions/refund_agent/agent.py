"""T2 duplicate-charge refund agent. Proposes; the platform pauses for approval;
the approved refund runs only after a named approver signs off."""
import re

SYSTEM = "Write a short, factual rationale for a proposed refund, for the approver. Name the evidence."


def run(ctx, request):
    m = re.search(r"T-\d+", request)
    if not m:
        return {"type": "answer", "text": "Tell me which ticket to work, for example T-1042."}
    ticket = ctx.tool("tickets.get", ticket_id=m.group(0))
    if not ticket:
        return {"type": "answer", "text": f"Ticket {m.group(0)} not found."}
    om = re.search(r"O-\d+", ticket["subject"] + " " + ticket["body"])
    if not om:
        return {"type": "answer", "text": "The ticket doesn't name an order."}
    order = ctx.tool("crm.get_order", order_id=om.group(0))
    customer = ctx.tool("crm.get_customer", customer_id=order["customer_id"])
    settled = [p for p in order["payments"] if p["status"] == "settled"]
    dupes = [p for p in settled if p["amount"] == order["amount"]]
    if len(dupes) < 2:
        ctx.log(f"No duplicate charge found on {order['id']}; nothing to refund.", "warn")
        return {"type": "answer", "text": f"{order['id']} has {len(settled)} settled payment(s); no duplicate charge to refund."}
    policy = ctx.retrieve("duplicate charges refund approval evidence", k=2)
    extra = dupes[-1]
    ctx.log(f"{customer['name']} was charged {len(dupes)} times for {order['id']} (${order['amount']:,.2f}).")
    rationale = ctx.llm("refund_rationale", SYSTEM,
                        f"Ticket: {ticket['subject']}\nOrder: {order['id']} ${order['amount']}\nPayments: {settled}\nPolicy: {[p['section'] for p in policy]}",
                        {"customer": customer["name"], "count": len(dupes), "order": order["id"], "amount": order["amount"],
                         "payment": extra["id"]}, size="large")
    ctx.propose(summary=f"Refund ${extra['amount']:,.2f} on {extra['id']} to {customer['name']} (duplicate charge, {order['id']})",
                evidence=[f"Ticket {ticket['id']}: {ticket['subject']}"] +
                         [f"Payment {p['id']}: ${p['amount']:,.2f} {p['method']} on {p['date']}" for p in settled] +
                         [f"Policy: {p['title']} > {p['section']}" for p in policy],
                rationale=rationale)
    result = ctx.tool("crm.issue_refund", payment_id=extra["id"], amount=extra["amount"], reason=f"duplicate charge, ticket {ticket['id']}")
    return {"type": "done", "result": result}
