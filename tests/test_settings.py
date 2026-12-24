"""KiCad's command-line tool rewrites its settings each time it runs. The advisor must never let it write the user's own."""

import os
from pathlib import Path

from emc_advisor import kicad_run


def _fresh(monkeypatch, home: Path):
    monkeypatch.delenv("KICAD_CONFIG_HOME", raising=False)
    monkeypatch.setattr(kicad_run, "user_settings", lambda: home)
    monkeypatch.setattr(kicad_run, "_SETTINGS", [])


def test_a_kicad_started_here_writes_to_a_copy(monkeypatch, tmp_path):
    home = tmp_path / "kicad"
    (home / "9.0").mkdir(parents=True)
    (home / "9.0" / "fp-lib-table").write_text("(fp_lib_table)")
    _fresh(monkeypatch, home)
    told = dict(line.split("=", 1) for line in kicad_run.run(["/usr/bin/env"], 10).stdout.splitlines() if "=" in line)["KICAD_CONFIG_HOME"]
    assert Path(told).resolve() != home.resolve() and home.resolve() not in Path(told).resolve().parents
    # the library tables come along: KiCad's checks read them
    assert (Path(told) / "9.0" / "fp-lib-table").read_text() == "(fp_lib_table)"
    # what is written there does not reach the user's folder
    (Path(told) / "9.0" / "fp-lib-table").write_text("reset")
    assert (home / "9.0" / "fp-lib-table").read_text() == "(fp_lib_table)"


def test_one_copy_for_all_starts(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path / "none")  # no settings yet: KiCad starts with defaults, still not in the user's place
    a, b = kicad_run.kicad_env()["KICAD_CONFIG_HOME"], kicad_run.kicad_env()["KICAD_CONFIG_HOME"]
    assert a == b and os.path.isdir(a) and not (tmp_path / "none").exists()


def test_a_place_already_chosen_stays(monkeypatch, tmp_path):
    _fresh(monkeypatch, tmp_path)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(tmp_path / "chosen"))
    assert kicad_run.kicad_env()["KICAD_CONFIG_HOME"] == str(tmp_path / "chosen")
