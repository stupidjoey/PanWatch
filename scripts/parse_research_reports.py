#!/usr/bin/env python3
"""研报解析 CLI — 手动/定时触发。

用法:
  python scripts/parse_research_reports.py            # 拉 30 条,最多解析 10 条
  python scripts/parse_research_reports.py --n 50     # 拉 50 条
  python scripts/parse_research_reports.py --max 5    # 最多解析 5 条
  python scripts/parse_research_reports.py --force    # 忽略已解析去重,强制重跑
  python scripts/parse_research_reports.py --hours 24 # 只看最近 24h 新增的研报(默认)
  python scripts/parse_research_reports.py --feed feed/212
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

# 保证从项目根目录运行
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


async def main() -> None:
    parser = argparse.ArgumentParser(description="研报解析流水线")
    parser.add_argument("--n", type=int, default=30, help="拉取研报条数")
    parser.add_argument("--max", type=int, default=10, help="最多解析条数")
    parser.add_argument("--force", action="store_true", help="忽略去重强制重跑")
    parser.add_argument("--hours", type=int, default=24, help="只看最近 N 小时新增的研报(默认 24,历史不读)")
    parser.add_argument("--feed", default="feed/212", help="FreshRSS feed id")
    args = parser.parse_args()

    from src.web.database import SessionLocal
    from src.web.models import AIService, AIModel
    from src.core.ai_client import AIClient
    from src.modules.research.reports import run_research_pipeline

    db = SessionLocal()
    try:
        svc = db.query(AIService).first()
        if svc:
            # 优先选 flash（研报解析用便宜模型，老大 2026-08-02 指定）
            model = (
                db.query(AIModel)
                .filter(AIModel.service_id == svc.id, AIModel.name.ilike("%flash%"))
                .first()
            )
            if not model:
                model = db.query(AIModel).filter(AIModel.service_id == svc.id).first()
        else:
            model = None
    finally:
        db.close()

    if not svc or not model:
        print("❌ 未配置 AI 服务,无法解析研报")
        sys.exit(1)

    client = AIClient(base_url=svc.base_url, api_key=svc.api_key, model=model.model or model.name)
    print(f"🤖 AI: {svc.name}/{model.name} ({model.model})")

    stats = await run_research_pipeline(
        client,
        feed_id=args.feed,
        n=args.n,
        max_parse=args.max,
        force=args.force,
        hours=args.hours,
    )
    print()
    print("=== 研报解析完成 ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    asyncio.run(main())
