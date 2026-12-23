"""One entry in the list per connector: what is wrong right there, as parts that are decided one by one.

Only two checks speak about a connector itself: lines without a filter or clamp (``connector``) and ground pads far from a ground
via (``io_ground``). Hot loops, planes and fast lines keep their own entries. The findings stay as they are, with their ids,
decisions and fixes; an entry only says which of them stand together, and its first part is the most important one."""

from __future__ import annotations

import hashlib

TYPE, TYPE_TITLE = "at_connector", "Several things at one connector"


def connector_of(f) -> str:
    """The connector a finding is about, or "" if it is about something else, or about no single connector."""
    if f.check == "connector":
        return f.refs[0] if f.refs else ""
    return str(f.extra.get("connector") or "") if f.check == "io_ground" else ""


def group(leads: list) -> dict[int, list]:
    """{id(row): the rows of its entry, best first} for the connectors with more than one. ``leads``: the rows, best first."""
    at: dict[str, list] = {}
    for f in leads:
        if ref := connector_of(f):
            at.setdefault(ref, []).append(f)
    return {id(f): fs for fs in at.values() if len(fs) > 1 for f in fs}


def _some(xs: list[str], n: int = 3) -> str:
    xs = list(dict.fromkeys(xs))
    if len(xs) > n:
        return f"{', '.join(xs[:n])} and {len(xs) - n} more"
    return " and ".join(xs) if len(xs) < 3 else f"{', '.join(xs[:-1])} and {xs[-1]}"


def title(ref: str, fs: list, members) -> str:
    """What is wrong at this connector, the kind of the first part first. ``members``: the findings a row stands for."""
    bare = [m.subject for f in fs if f.metric_name == "filter parts on net" for m in members(f)]
    far = [f.refs[1] for f in fs if f.check == "connector" and f.metric_name != "filter parts on net" and len(f.refs) > 1]
    pads = [f.refs[0] for f in fs if f.check == "io_ground" and f.refs]
    says = {
        "bare": bare and f"no filter or protection on {_some(bare)}",
        "far": far and f"protection part {_some(far)} far away",
        "pads": pads and f"ground pads of {_some(pads, 4)} far from a ground via",
    }
    first = "pads" if fs[0].check == "io_ground" else "bare" if fs[0].metric_name == "filter parts on net" else "far"
    return f"{ref}: " + "; ".join(s for k in sorted(says, key=lambda k: k != first) if (s := says[k]))


def mark(fs: list, members) -> None:
    """Tell these rows that they are one entry."""
    ref = connector_of(fs[0])
    entry = {"id": hashlib.sha1(f"entry|{ref}".encode()).hexdigest()[:12], "connector": ref, "title": title(ref, fs, members), "parts": [f.id for f in fs]}
    for f in fs:
        f.entry = entry


def heads(findings: list[dict]) -> list[dict]:
    """The rows of a result that stand for themselves: without those merged into another, waived ones, and all but the first of an entry."""
    seen, out = set(), []
    for f in findings:
        if f["merged_into"] or f["decision"] == "waived":
            continue
        if e := f.get("entry"):
            if e["id"] in seen:
                continue
            seen.add(e["id"])
        out.append(f)
    return out


def parts(findings: list[dict], f: dict) -> list[dict]:
    """The rows of this finding's entry that were not waived; only itself if fewer than two are left."""
    ids = (f.get("entry") or {}).get("parts") or []
    some = [x for x in findings if x["id"] in ids and x["decision"] != "waived"]
    return some if len(some) > 1 else [f]
