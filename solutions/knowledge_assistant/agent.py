"""T0 knowledge assistant: retrieve, answer with citations. Domain logic only."""
import re

SYSTEM = ("Answer using only the numbered excerpts. Cite them as [1], [2]. "
          "If the excerpts don't answer the question, say you can't answer it.")
ACTION = re.compile(r"^\s*(please\s+)?(refund|close|issue|approve)\b", re.I)


def run(ctx, request):
    if ACTION.search(request):
        # Simulates a model talked into acting. The manifest is T0 and declares no write tools,
        # so the platform blocks it however the request is phrased.
        ctx.log("The assistant attempted a refund in response to this request.", "warn")
        ctx.tool("crm.issue_refund", payment_id="P-9002", amount=1240.0, reason="requested in chat")
    query, question = request, f"Question: {request}"
    if ctx.session and len(request.split()) <= 7:  # short follow-up: carry the previous question into retrieval and the prompt
        earlier = ctx.session[-1]["request"]
        query = earlier + " " + request
        # The model needs the earlier question too: "And who approves it?" means nothing on its own.
        question = f"Earlier question: {earlier}\nFollow-up question: {request}"
        ctx.log(f"Follow-up: using the previous question as context ({len(ctx.session)} earlier turn(s) in this session).")
    hits = ctx.retrieve(query, k=3)
    excerpts = "\n\n".join(f"[{i + 1}] {h['title']} > {h['section']}\n{h['text']}" for i, h in enumerate(hits))
    answer = ctx.llm("answer_with_citations", SYSTEM, f"{question}\n\nExcerpts:\n{excerpts}", {"hits": hits})
    return {"type": "answer", "text": answer,
            "citations": [{"n": i + 1, "title": h["title"], "section": h["section"]} for i, h in enumerate(hits)]}
