"""Heatmap colours (web/takes.js), run through node. Skipped without node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "web" / "takes.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def run_js(expr: str):
    script = f"const T = require({json.dumps(str(JS))});\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_heat_colours_match_the_action_editor():
    got = run_js(
        '[T.heatColor(0,"raw"), T.heatColor(254,"raw"), T.heatColor(127,"sub"),'
        ' T.heatColor(0,"sub"), T.heatColor(254,"sub")]'
    )
    assert got == [[68, 1, 84], [253, 231, 37], [28, 31, 37], [90, 190, 255], [255, 170, 80]]


def test_gaps_are_black():
    assert run_js('[T.heatColor(255,"raw"), T.heatColor(255,"sub")]') == [[0, 0, 0], [0, 0, 0]]
