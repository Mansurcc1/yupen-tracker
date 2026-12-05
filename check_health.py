"""Workflow health flag; do not mistake a built HTML file for fresh market data."""
import json
import os
from core import ROOT


def health():
    try:
        state = json.loads((ROOT / "data/status.json").read_text(encoding="utf-8"))
        complete = state.get("requested_count", 0) > 0 and state.get("fresh_count") == state.get("requested_count")
        summary = f"本次有效数据 {state.get('fresh_count', 0)}/{state.get('requested_count', 0)}；日历口径：{state.get('calendar_basis', '未知')}"
    except (OSError, ValueError):
        complete = False
        summary = "本次抓取没有生成状态记录，不能确认更新成功。"
    print(summary)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("complete=" + str(complete).lower() + "\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(summary + "\n")
    return complete


if __name__ == "__main__":
    health()
