"""The advice behind "Confirm first ...": what a held finding will tell the user once its premise is confirmed.

A finding whose premise is a guess (a net's role, a loop, two grounds) shows a question in place of its fix (``checks._hold``). The
text it hides is kept in ``extra["held_fix"]``, so that a reviewer of a report can read what the user gets one click later:
``report --all --held`` prints it, and ``cloud/hidden_advice.py`` counts it over many boards. It is the text as it stood when it was
held back. The hold is not lifted: no fix is planned for it, and the finding ranks as it does while it waits.
"""

from __future__ import annotations

import re

# what following the advice would do to the board; a text may say several
ACTS = {
    "fill copper": r"\bfill(?:ing)?\b|\bpour(?:ing)?\b",
    "reroute a trace": r"\breroute\b|\broute (?:it|them)\b|\bmove the (?:trace|track|fastest)|\bkeep (?:it|the signal) over one plane",
    "add a part or via": r"\badd (?:a|an|one|two|another|\d+)?\s*(?:[\w–-]+\s){0,4}?(?:capacitors?|vias?|parts?|ferrite|bead|choke|resistor|diode|TVS|filter)|\bput another via",
    "move a part": r"\b(?:move|bring) (?:[A-Z]+\d+|the (?:capacitor|inductor|part|clamp))",
}


def acts(text: str) -> list[str]:
    """What the advice would change on the board: any of ``ACTS``, or nothing (a question, a check by eye)."""
    return [k for k, rx in ACTS.items() if re.search(rx, text, re.I)]


def held_fix(finding: dict) -> dict | None:
    """{"fix", "fix_kind", "acts", "waits_for"} of a finding (as in the result) whose fix is held back, else None."""
    x = finding.get("extra") or {}
    kept = x.get("held_fix")
    if not x.get("fix_waits_for") or not kept or not kept.get("fix"):
        return None
    return {"fix": kept["fix"], "fix_kind": kept.get("fix_kind", ""), "acts": acts(kept["fix"]), "waits_for": x["fix_waits_for"].get("kind", "")}


def line(finding: dict) -> str | None:
    """The line of the report for a held fix. Its label cannot be taken for the advice the user sees now."""
    h = held_fix(finding)
    if h is None:
        return None
    does = ", ".join(h["acts"]) or "changes nothing on the board"
    return f"    >>> FIX ONCE CONFIRMED (hidden from the user until then; it would: {does}): {h['fix']}"
