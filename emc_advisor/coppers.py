"""What depends only on the board as drawn, worked out once and kept with it: merged fills, bands along edges, distances.

It survives a change of role, stackup or setting, and serves every analysis of the same loaded board. ``make`` may therefore look at the board alone, and
the key must name everything else it uses: a layer, a set of nets, a width, and any limit that someone may try other values of. No planned via, cut or move belongs in here."""

from __future__ import annotations

_PARTS = ("tracks", "vias", "footprints", "zones", "drawn", "outline")


def kept(board, key: tuple, make):
    """What ``make()`` gave for this ``key`` on this board; read only. A board that was given other tracks, vias, parts or zones begins anew, and its
    copies keep what they had."""
    now = [getattr(board, p, None) for p in _PARTS]
    memo = board.__dict__.get("_kept")
    if memo is None or any(a is not b for a, b in zip(memo[0], now)):
        memo = board.__dict__["_kept"] = (now, {})
    if key not in memo[1]:
        memo[1][key] = make()
    return memo[1][key]
