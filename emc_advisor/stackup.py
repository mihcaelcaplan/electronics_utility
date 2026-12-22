"""Stackup reading, placeholder detection and reference-plane inference."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

from .board import Board

KICAD_DEFAULT_ER = 4.5
KICAD_DEFAULT_TAND = 0.02
# An inner layer's nearer plane is its reference on its own once it carries this share of the return
# current, that is, when the other plane is at least twice as far. Our own choice, not a cited limit.
PRIMARY_SHARE = 2 / 3


@dataclass
class StackupReport:
    status: str  # "missing" | "placeholder" | "default_material" | "ok" | "two_layer_default"
    message: str
    # height from each copper layer to each adjacent copper layer, mm
    gaps: dict[str, dict[str, float]] = field(default_factory=dict)
    dielectrics: list[dict] = field(default_factory=list)
    assumed: bool = False  # heights below are KiCad-default guesses
    board_status: str = ""  # status of the stackup in the board file, before any user choice
    suggested_preset: str | None = None  # preset matching the board's thicknesses
    preset: str | None = None  # preset the user confirmed
    board_dielectrics: list[dict] = field(default_factory=list)  # as read from the board file

    def to_dict(self) -> dict:
        return asdict(self)


def _default_gaps(board: Board) -> list[float]:
    """KiCad's own default: copper 35 um, mask 10 um, remaining thickness split equally."""
    n = len(board.copper_layers)
    if n < 2:
        return []
    remaining = board.thickness - n * 0.035 - 2 * 0.01
    return [remaining / (n - 1)] * (n - 1)


def analyse_stackup(board: Board, choice: dict | None = None) -> StackupReport:
    """Read the board's stackup; ``choice`` is the user's confirmed preset/board/custom stackup."""
    rep = _analyse_board_stackup(board)
    rep.board_dielectrics = [dict(d) for d in rep.dielectrics]
    from .presets import closest_preset, get_preset

    th = [d["thickness"] for d in rep.dielectrics if d.get("thickness")]
    near, err = closest_preset(th) if th else (None, float("inf"))
    rep.suggested_preset = near["id"] if near and err < 0.08 else None
    rep.board_status = rep.status
    if not choice:
        return rep
    src = choice.get("source")
    cu = board.copper_layers
    diel = None
    if src == "preset":
        p = get_preset(choice.get("preset", ""))
        if p is None or p["layers"] != len(cu):
            rep.message = f"The chosen preset does not fit this {len(cu)}-layer board; using the board's own stackup. " + rep.message
            return rep
        diel = p["dielectrics"]
        rep.message = f"Confirmed: {p['name']} ({p['fab']}, read from {p['source']} on {p['read_on']})."
        rep.preset = p["id"]
    elif src == "custom":
        diel = [d for d in choice.get("dielectrics", []) if d.get("thickness")]
        if len(diel) != len(cu) - 1:
            rep.message = "The custom stackup has the wrong number of dielectrics; using the board's own. " + rep.message
            return rep
        rep.message = "Confirmed: custom stackup entered by the user."
    elif src == "board":
        rep.status = "confirmed"
        rep.assumed = False
        rep.message = "Confirmed: the stackup in the board file is the real one."
        return rep
    else:
        return rep
    rep.dielectrics = [dict(d) for d in diel]
    rep.gaps = {c: {} for c in cu}
    for i in range(len(cu) - 1):
        rep.gaps[cu[i]][cu[i + 1]] = diel[i]["thickness"]
        rep.gaps[cu[i + 1]][cu[i]] = diel[i]["thickness"]
    rep.status = "confirmed"
    rep.assumed = False
    return rep


def _analyse_board_stackup(board: Board) -> StackupReport:
    cu = board.copper_layers
    n = len(cu)
    unknown_note = (" A trace between two planes is checked against both together, because it is unknown which is nearer: "
                    "a slot in only one of them is not reported until the stackup is set.") if n >= 4 else ""
    st = board.stackup
    gaps: list[float] | None = None
    diel = []
    status = "ok"
    msg = ""

    if st:
        # walk the stackup, summing dielectric between consecutive copper layers
        cur = 0.0
        seen_cu = False
        g = []
        for layer in st:
            if layer.type == "copper":
                if seen_cu:
                    g.append(cur)
                cur, seen_cu = 0.0, True
            elif seen_cu and layer.type in ("core", "prepreg") or (seen_cu and "dielectric" in layer.name):
                cur += layer.thickness or 0.0
                diel.append(
                    {
                        "name": layer.name,
                        "type": layer.type,
                        "thickness": layer.thickness,
                        "material": layer.material,
                        "epsilon_r": layer.epsilon_r,
                        "loss_tangent": layer.loss_tangent,
                    }
                )
        if len(g) == n - 1 and all(x > 0 for x in g):
            gaps = g

    if gaps is None:
        gaps = _default_gaps(board)
        status = "missing"
        msg = "The board has no stackup; heights to reference planes are KiCad-default guesses and every height-scaled number is unreliable." + unknown_note
    else:
        thick = [d["thickness"] for d in diel if d["thickness"]]
        equal = len(set(round(t, 4) for t in thick)) == 1 and len(thick) > 1
        default_mat = all(
            (d["epsilon_r"] in (None, KICAD_DEFAULT_ER))
            and (d["loss_tangent"] in (None, KICAD_DEFAULT_TAND))
            and (d["material"] in (None, "FR4"))
            for d in diel
        )
        if n == 2 and default_mat:
            status = "two_layer_default"
            msg = "2-layer board on KiCad defaults. That is roughly right for a standard 1.6 mm board, so the analysis concentrates on copper continuity and loop size."
        elif equal and default_mat:
            status = "placeholder"
            msg = (
                f"The stackup looks untouched: {len(thick)} dielectrics of {thick[0]:.2f} mm each with Er 4.5. "
                "Real outer prepregs are usually 0.1 to 0.2 mm, so distances to the reference plane are probably more than twice too large." + unknown_note
            )
        elif default_mat:
            status = "default_material"
            msg = "Dielectric thicknesses have been set, but Er, loss and material are still KiCad defaults (FR4, 4.5, 0.02). Heights are trusted; impedance would be a band."
        else:
            msg = "Stackup has explicit thicknesses and materials."

    out: dict[str, dict[str, float]] = {c: {} for c in cu}
    for i in range(n - 1):
        out[cu[i]][cu[i + 1]] = gaps[i]
        out[cu[i + 1]][cu[i]] = gaps[i]
    return StackupReport(status=status, message=msg, gaps=out, dielectrics=diel, assumed=status in ("missing", "placeholder"))


@dataclass
class PlaneInfo:
    layer: str
    nets: dict[str, float]  # net -> fraction of board area covered on this layer
    is_plane: bool  # one or more nets together cover most of the board


def infer_planes(board: Board, roles: dict) -> dict[str, PlaneInfo]:
    area = board.outline.area if board.outline is not None and board.outline.area > 0 else None
    out = {}
    for layer in board.copper_layers:
        nets: dict[str, float] = {}
        for z in board.zones:
            if z.keepout:
                continue
            a = sum(p.area for p in z.fills.get(layer, []))
            if a:
                nets[z.net] = nets.get(z.net, 0.0) + a
        if area:
            nets = {k: v / area for k, v in nets.items()}
        else:
            tot = sum(nets.values()) or 1
            nets = {k: v / tot for k, v in nets.items()}
        ref_cov = sum(v for k, v in nets.items() if roles.get(k) and roles[k].role in ("ground", "power"))
        out[layer] = PlaneInfo(layer=layer, nets=dict(sorted(nets.items(), key=lambda kv: -kv[1])), is_plane=ref_cov >= 0.5)
    return out


def reference_layers(board: Board, layer: str) -> list[str]:
    """Copper layers adjacent to ``layer`` in the stack (1 for outer, 2 for inner)."""
    cu = board.copper_layers
    i = cu.index(layer)
    return [cu[j] for j in (i - 1, i + 1) if 0 <= j < len(cu)]


def reference_shares(board: Board, report: StackupReport, layer: str) -> dict[str, float]:
    """The share of a trace's return current that flows in each adjacent layer, if both are planes.

    Our own weighting, h2 / (h1 + h2) for the plane at h1. It is the electrostatic result for a
    thin line charge between two grounded plates in one dielectric, where a TEM line's current
    divides as its charge does; trace width and mixed dielectrics are ignored. Unknown heights
    (a missing or placeholder stackup) give equal shares: no preference, rather than a guess."""
    ls = reference_layers(board, layer)
    if len(ls) < 2:
        return {l: 1.0 for l in ls}
    h = [report.gaps.get(layer, {}).get(l) for l in ls]
    if report.assumed or not all(h):
        return {l: 0.5 for l in ls}
    return {ls[0]: h[1] / (h[0] + h[1]), ls[1]: h[0] / (h[0] + h[1])}
