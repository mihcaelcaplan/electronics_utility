"""The runner of these tests itself: every test is run once, whatever their number, and the run ends."""

import re
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("many", [5, 7, 9])
def test_it_ends_with_fewer_than_two_tests_for_each_process(tmp_path, many):
    (tmp_path / "conftest.py").write_text('pytest_plugins = ["side_by_side"]\n')
    (tmp_path / "test_x.py").write_text("import pytest\n\n\n@pytest.mark.parametrize('n', range(%d))\ndef test_x(n):\n    assert n != 3\n" % many)
    got = subprocess.run([sys.executable, "-m", "pytest", "-q", "--jobs", "4", "test_x.py"], cwd=tmp_path, env={"PYTHONPATH": str(Path(__file__).parent), "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
    assert re.search(rf"1 failed, {many - 1} passed", got.stdout), got.stdout[-1500:]
