#!/usr/bin/env python3
"""为 tradingagents 依赖的 analyst prompt 打幂等补丁：引用研报须注明券商名称。

背景：PanWatch 会把解析后的券商研报（research_reports 表）作为上下文喂给
TradingAgents 的 news_analyst / sentiment_analyst（经 toolkit_adapter 的
get_news/get_events 工具分支）。为让 agent 在结论里标注研报来源，需要在这两个
analyst 的 system prompt 里加一句"引用研报观点时须注明券商名称"。

这些 prompt 位于 .venv 的 site-packages 里，重装依赖会被冲掉，所以把补丁固化为
本脚本：重装 venv 后跑一次即可恢复，幂等可重复执行。

用法:
  python scripts/patch_tradingagents_prompt.py          # 默认打补丁
  python scripts/patch_tradingagents_prompt.py --check  # 只检查是否已打补丁

退出码: 0=成功(或已是最新) 1=失败(文件缺失/未找到插入点)
"""

import argparse
import sys
from pathlib import Path

# tradingagents analyst prompt 补丁标记（用于幂等判断）
NEWS_MARK = "always name the broker explicitly (e.g., 东吴证券)"
SENT_MARK = "Attribute research-report insights"

# news_analyst.py: 在 Markdown table 一句之后、get_language_instruction() 之前插入
NEWS_OLD = (
    '            + """ Make sure to append a Markdown table at the end of the report'
    ' to organize key points in the report, organized and easy to read."""\n'
    '            + get_language_instruction()'
)
NEWS_NEW = (
    '            + """ Make sure to append a Markdown table at the end of the report'
    ' to organize key points in the report, organized and easy to read."""\n'
    '            + """ When citing insights from sell-side research reports (研报),'
    ' always name the broker explicitly (e.g., 东吴证券)."""\n'
    '            + get_language_instruction()'
)

# sentiment_analyst.py: 在 best practices 第 8 条之后追加第 9 条
SENT_OLD = (
    "8. **Past sentiment is not predictive.** Frame your conclusions as signal for the"
    " trader to weigh alongside fundamentals and technicals, not as a price call."
)
SENT_NEW = (
    SENT_OLD
    + "\n\n9. **Attribute research-report insights.** When citing viewpoints from"
    " sell-side research reports (研报), always name the broker explicitly"
    " (e.g., 东吴证券) in the narrative."
)


def _analysts_dir() -> Path | None:
    """定位 tradingagents/agents/analysts 目录（.venv 下）。"""
    root = Path(__file__).resolve().parent.parent
    venv = root / ".venv"
    if not venv.is_dir():
        return None
    sp = venv / "lib"
    for pyver in sorted(sp.iterdir(), reverse=True) if sp.is_dir() else []:
        pkg = sp / pyver.name / "site-packages" / "tradingagents" / "agents" / "analysts"
        if pkg.is_dir():
            return pkg
    return None


def _apply(path: Path, old: str, new: str, mark: str) -> str:
    """对单个文件应用补丁。返回状态: patched / already / missing"""
    if not path.is_file():
        return "missing"
    text = path.read_text(encoding="utf-8")
    if mark in text:
        return "already"
    if old not in text:
        return "missing-insert-point"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return "patched"


def main() -> int:
    ap = argparse.ArgumentParser(description="tradingagents analyst prompt 幂等补丁")
    ap.add_argument("--check", action="store_true", help="只检查不修改")
    args = ap.parse_args()

    adir = _analysts_dir()
    if adir is None:
        print("❌ 找不到 .venv/tradingagents,跳过", file=sys.stderr)
        return 1

    jobs = [
        (adir / "news_analyst.py", NEWS_OLD, NEWS_NEW, NEWS_MARK, "news_analyst"),
        (adir / "sentiment_analyst.py", SENT_OLD, SENT_NEW, SENT_MARK, "sentiment_analyst"),
    ]

    ok = True
    for path, old, new, mark, label in jobs:
        if args.check:
            status = "已打补丁" if (path.is_file() and mark in path.read_text(encoding="utf-8")) else "未打补丁"
            print(f"[check] {label}: {status}")
            continue
        status = _apply(path, old, new, mark)
        if status == "patched":
            print(f"✅ {label}: 补丁已应用")
        elif status == "already":
            print(f"⏭️  {label}: 已是最新,跳过")
        else:
            print(f"❌ {label}: {status}", file=sys.stderr)
            ok = False

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
