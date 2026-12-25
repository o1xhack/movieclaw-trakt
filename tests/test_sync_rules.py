import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_documented_tests_exist():
    documented = set(
        re.findall(r"`(test_\w+)`", (ROOT / "docs/sync-rules.zh-CN.md").read_text("utf-8"))
    )
    source = "".join(p.read_text("utf-8") for p in (ROOT / "tests").glob("test_*.py"))
    assert documented and documented <= set(re.findall(r"def (test_\w+)", source))
