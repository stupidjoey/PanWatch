"""FreshRSS 研报采集器 — 走 GReader API 拉取「东方财富网-行业研报」(feed/212)。

研报链路:
  FreshRSS GReader API (feed/212) → 研报列表(标题/摘要/PDF链接)
    → 行业白名单过滤 → PDF 下载 → pypdf 提取 → LLM 提炼 → 落库 research_reports

凭据: FRESHRSS_BASE_URL / FRESHRSS_USER / FRESHRSS_PASS (环境变量或 .env)
默认: https://stupidjoey-freshrss.fly.dev/api/greader.php / stupidjoey / FreshRSS
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime

import httpx

logger = logging.getLogger(__name__)

# GReader API 认证端点
_CLIENT_LOGIN = "/accounts/ClientLogin"
# 订阅列表(注意必须带 /reader/api/0/ 前缀,否则 400)
_SUBSCRIPTION_LIST = "/reader/api/0/subscription/list"
# 流内容: /reader/api/0/stream/contents/{feed_id}
_STREAM_CONTENTS = "/reader/api/0/stream/contents"


@dataclass
class ResearchReportItem:
    """一条研报(解析前的原始形态)"""

    external_id: str            # RSS item id
    title: str
    summary: str                # FreshRSS 里的摘要(500-2500 字)
    pdf_url: str                # PDF 原文链接
    publish_ts: int             # unix 秒(feed 声明时间,可能不准——东方财富统一标午夜)
    crawl_ts: int = 0           # unix 秒(FreshRSS 实际收录时间,比 publish_ts 可靠)
    feed_id: str = "feed/212"
    broker: str = ""            # 从标题提取,如 "国金证券"
    industry: str = ""          # 从标题提取,如 "公用事业"


class FreshRSSClient:
    """GReader API 客户端(认证 + 拉流)"""

    def __init__(
        self,
        base_url: str = "",
        user: str = "",
        password: str = "",
        timeout_s: float = 20.0,
    ):
        self.base_url = (
            base_url
            or os.environ.get("FRESHRSS_BASE_URL")
            or "https://stupidjoey-freshrss.fly.dev/api/greader.php"
        ).rstrip("/")
        self.user = user or os.environ.get("FRESHRSS_USER") or "stupidjoey"
        self.password = password or os.environ.get("FRESHRSS_PASS") or "FreshRSS"
        self.timeout_s = timeout_s
        self._auth_token: str | None = None

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self.timeout_s, verify=False)

    def authenticate(self) -> str:
        """ClientLogin 拿 Auth token。"""
        if self._auth_token:
            return self._auth_token
        with self._client() as c:
            resp = c.post(
                f"{self.base_url}{_CLIENT_LOGIN}",
                data={"Email": self.user, "Passwd": self.password},
            )
            resp.raise_for_status()
            for line in resp.text.splitlines():
                if line.startswith("Auth="):
                    self._auth_token = line.split("=", 1)[1].strip()
                    return self._auth_token
        raise RuntimeError("FreshRSS ClientLogin 未返回 Auth token")

    def _headers(self) -> dict:
        token = self.authenticate()
        return {"Authorization": f"GoogleLogin auth={token}"}

    def list_subscriptions(self) -> list[dict]:
        """列出全部订阅(含分类)。"""
        with self._client() as c:
            resp = c.get(
                f"{self.base_url}{_SUBSCRIPTION_LIST}",
                headers=self._headers(),
                params={"output": "json"},
            )
            resp.raise_for_status()
            return resp.json().get("subscriptions", [])

    def fetch_items(self, feed_id: str = "feed/212", n: int = 30) -> list[ResearchReportItem]:
        """拉取指定 feed 的最新文章。"""
        url = f"{self.base_url}{_STREAM_CONTENTS}/{feed_id}"
        with self._client() as c:
            resp = c.get(
                url,
                headers=self._headers(),
                params={"output": "json", "n": str(n)},
            )
            resp.raise_for_status()
            data = resp.json()
        items = data.get("items", [])

        results: list[ResearchReportItem] = []
        for it in items:
            title = it.get("title", "")
            if not title:
                continue
            content = (
                it.get("content", {}).get("content", "")
                or it.get("summary", {}).get("content", "")
                or ""
            )
            # PDF 原文链接(alternate[0].href)
            pdf_url = ""
            alt = it.get("alternate") or []
            if alt:
                pdf_url = alt[0].get("href", "")
            # FreshRSS 实际收录时间(crawlTimeMsec,毫秒→秒)
            crawl = it.get("crawlTimeMsec") or 0
            crawl = int(crawl) if str(crawl).isdigit() else 0
            results.append(
                ResearchReportItem(
                    external_id=str(it.get("id", "")),
                    title=title,
                    summary=content,
                    pdf_url=pdf_url,
                    publish_ts=int(it.get("published", 0)),
                    crawl_ts=int(crawl / 1000) if crawl else 0,
                    feed_id=feed_id,
                )
            )
        return results
