"""Fabricator stackup presets.

Only numbers stated on the fab's own pages are used; each preset names its source
and the date it was read. Anything derived is marked in ``notes``. Re-read the
source before ordering: fab pages are unversioned.
"""

from __future__ import annotations

READ_ON = "2026-12-21"
JLC_IMP = "https://jlcpcb.com/impedance"
JLC_CAP = "https://jlcpcb.com/capabilities/pcb-capabilities"
OSH_2 = "https://docs.oshpark.com/services/two-layer/"
OSH_4 = "https://docs.oshpark.com/services/four-layer/"
OSH_6 = "https://docs.oshpark.com/services/six-layer/"

JLC_DK = {"7628": 4.4, "3313": 4.1, "1080": 3.91, "2116": 4.16, "core": 4.6}
JLC_PP = {"7628": 0.2104, "3313": 0.0994, "1080": 0.0764, "2116": 0.1164}
JLC_CORE_4L = {"7628": 1.065, "3313": 1.265, "1080": 1.265, "2116": 1.265}


def _d(kind: str, thickness: float, er: float | None, material: str) -> dict:
    return {"type": kind, "thickness": thickness, "epsilon_r": er, "material": material}


def _jlc4(pp: str) -> dict:
    return {
        "id": f"jlc04161h-{pp}",
        "fab": "JLCPCB",
        "name": f"JLC04161H-{pp} (4 layer, 1.6 mm)",
        "layers": 4,
        "copper": [0.035, 0.0152, 0.0152, 0.035],
        "dielectrics": [
            _d("prepreg", JLC_PP[pp], JLC_DK[pp], f"{pp} prepreg"),
            _d("core", JLC_CORE_4L[pp], JLC_DK["core"], "core"),
            _d("prepreg", JLC_PP[pp], JLC_DK[pp], f"{pp} prepreg"),
        ],
        "mask": {"thickness": 0.0152, "epsilon_r": 3.8},
        "source": JLC_IMP,
        "notes": ["Core Er is JLCPCB's single stated core value (4.6).", "Mask thickness is the 0.6 mil JLCPCB models over traces."],
    }


PRESETS: list[dict] = [
    {
        "id": "jlc-2l-1.6",
        "fab": "JLCPCB",
        "name": "JLCPCB 2 layer, 1.6 mm FR-4",
        "layers": 2,
        "copper": [0.035, 0.035],
        "dielectrics": [_d("core", 1.53, 4.5, "FR-4")],
        "mask": {"thickness": 0.0152, "epsilon_r": 3.8},
        "source": JLC_CAP,
        "notes": ["Er 4.5 is stated for 2-layer boards.", "Core thickness is not stated; 1.53 mm is derived from 1.6 mm minus copper."],
    },
    _jlc4("7628"),
    _jlc4("3313"),
    _jlc4("2116"),
    _jlc4("1080"),
    {
        "id": "jlc06161h-7628",
        "fab": "JLCPCB",
        "name": "JLC06161H-7628 (6 layer, 1.6 mm)",
        "layers": 6,
        "copper": [0.035, 0.0152, 0.0152, 0.0152, 0.0152, 0.035],
        "dielectrics": [
            _d("prepreg", 0.2104, 4.4, "7628 prepreg"),
            _d("core", 0.4, 4.6, "core"),
            _d("prepreg", 0.2028, 4.4, "7628 prepreg"),
            _d("core", 0.4, 4.6, "core"),
            _d("prepreg", 0.2104, 4.4, "7628 prepreg"),
        ],
        "mask": {"thickness": 0.0152, "epsilon_r": 3.8},
        "source": JLC_IMP,
        "notes": ["Core Er is JLCPCB's single stated core value (4.6)."],
    },
    {
        "id": "oshpark-2l",
        "fab": "OSH Park",
        "name": "OSH Park 2 layer (1.6 mm, FR-4)",
        "layers": 2,
        "copper": [0.0356, 0.0356],
        "dielectrics": [_d("core", 1.524, 4.5, "KB6167F FR-4")],
        "mask": {"thickness": 0.0152, "epsilon_r": None},
        "source": OSH_2,
        "notes": ["Er 4.5 stated at 10 MHz.", "Core tolerance is 6 mil either way."],
    },
    {
        "id": "oshpark-4l",
        "fab": "OSH Park",
        "name": "OSH Park 4 layer (1.6 mm, FR408HR)",
        "layers": 4,
        "copper": [0.0432, 0.0175, 0.0175, 0.0432],
        "dielectrics": [
            _d("prepreg", 0.1999, 3.61, "FR408HR 2113"),
            _d("core", 0.9906, 3.61, "FR408HR"),
            _d("prepreg", 0.1999, 3.61, "FR408HR 2113"),
        ],
        "mask": {"thickness": 0.0152, "epsilon_r": None},
        "source": OSH_4,
        "notes": [
            "Er 3.61 is stated at 1 GHz for the board; the core is not given its own value.",
            "OSH Park notes a temporary alternate stackup for some 4-layer orders, not described here.",
        ],
    },
    {
        "id": "oshpark-6l",
        "fab": "OSH Park",
        "name": "OSH Park 6 layer (1.6 mm, FR408HR)",
        "layers": 6,
        "copper": [0.0432, 0.0175, 0.0175, 0.0175, 0.0175, 0.0432],
        "dielectrics": [
            _d("prepreg", 0.1107, 3.23, "FR408HR 106"),
            _d("core", 0.1016, 3.66, "FR408HR 2113"),
            _d("core", 0.9256, None, "FR408HR"),
            _d("core", 0.1016, 3.66, "FR408HR 2113"),
            _d("prepreg", 0.1107, 3.23, "FR408HR 106"),
        ],
        "mask": {"thickness": 0.0152, "epsilon_r": None},
        "source": OSH_6,
        "notes": ["The centre core's Er is not stated."],
    },
]


def presets_for(layers: int) -> list[dict]:
    return [dict(p, read_on=READ_ON) for p in PRESETS if p["layers"] == layers]


def get_preset(pid: str) -> dict | None:
    for p in PRESETS:
        if p["id"] == pid:
            return dict(p, read_on=READ_ON)
    return None


def closest_preset(dielectric_thicknesses: list[float]) -> tuple[dict | None, float]:
    """The preset whose dielectric thicknesses best match the board's (relative RMS error)."""
    best, best_err = None, float("inf")
    for p in PRESETS:
        th = [d["thickness"] for d in p["dielectrics"]]
        if len(th) != len(dielectric_thicknesses) or not th:
            continue
        err = (sum(((a - b) / b) ** 2 for a, b in zip(dielectric_thicknesses, th)) / len(th)) ** 0.5
        if err < best_err:
            best, best_err = p, err
    return (dict(best, read_on=READ_ON) if best else None), best_err
