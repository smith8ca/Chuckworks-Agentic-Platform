"""Output and input guardrails (simplified for the PoC).

Real deployments would use the enterprise AI gateway and managed guardrails.
Here: mask identifiers that look like SSNs or long account/loan numbers,
and flag text that looks like a prompt-injection attempt in retrieved content.
"""
import re

SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
LONG_NUM = re.compile(r"\b\d{9,}\b")
INJECTION = re.compile(r"(ignore (all|previous) instructions|disregard the above|you are now)", re.I)


def mask(text: str) -> tuple[str, int]:
    count = 0

    def _ssn(m):
        nonlocal count
        count += 1
        return "***-**-" + m.group(0)[-4:]

    def _num(m):
        nonlocal count
        count += 1
        return "*" * (len(m.group(0)) - 4) + m.group(0)[-4:]

    text = SSN.sub(_ssn, text)
    text = LONG_NUM.sub(_num, text)
    return text, count


def looks_like_injection(text: str) -> bool:
    return bool(INJECTION.search(text))
