"""自己画的走势图的纯函数，在 node 里跑 tests/js/*.test.js：总览的 static/js/ov-chart.js（图上批注不压线、不重叠、不出界，
挑哪几条，刻度抽稀）、异动详情的 static/js/alert-chart.js（纵轴范围、时间刻度、指针附近的点）。
只用 node 自带的 assert，不需要 npm 装东西。"""

import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="没有装 node（CI 的 ubuntu 镜像自带）")
@pytest.mark.parametrize("name", ["ov_chart", "alert_chart"])
def test_chart_helpers_in_node(name):
    r = subprocess.run([NODE, str(Path(__file__).parent / "js" / f"{name}.test.js")], capture_output=True, text=True,
                       encoding="utf-8", timeout=60)
    assert r.returncode == 0 and "全部通过" in r.stdout, r.stderr[-2000:]
