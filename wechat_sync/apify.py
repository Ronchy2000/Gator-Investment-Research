"""Apify account history for incremental WeChat sync. Never log Actor payloads."""

from __future__ import annotations

import html
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

import requests


API_ROOT = "https://api.apify.com/v2"
# Do not follow a paid-plan upgrade or a larger monthly account limit.
MONTHLY_CAP_USD = 5.0


@dataclass(frozen=True)
class Actor:
    name: str
    slug: str
    limit: int
    cap_usd: float
    url_field: str
    time_field: str
    cover_field: str
    account_field: str

    def estimate(self, count: int) -> str:
        # Completed runs can report only the start fee until billing catches up.
        start = 0 if self.name == "AgentFlow" else 0.00005
        unit = 0.00499 if self.name == "SocialDataX" else 0.004
        return f"估算 ${start + count * unit:.5f}，单次上限 ${self.cap_usd:.3f}"

    def inputs(self, ghid: str) -> dict[str, Any]:
        if self.name == "ToolzerHub":
            return dict(accounts=[ghid], content="articles", maxItems=self.limit,
                        maxItemsPerAccount=self.limit, addonArticleStats=False)
        if self.name == "AgentFlow":
            return dict(mode="account", accounts=[ghid], maxItems=self.limit,
                        includeContent=False, includeStats=False, includeHtml=False)
        if self.name == "SocialDataX":
            return dict(operation="list_account_articles", account_id=ghid,
                        max_items=self.limit, auto_paginate=False)
        if self.name == "DataXAPI":
            return dict(accounts=[ghid], maxArticlesPerAccount=self.limit,
                        fullText=False, counts=False)
        raise ValueError("未知 Apify 供应商")


# Each Actor receives only the requested public gh_ ID. Limits are per account.
ACTORS = (
    Actor("ToolzerHub", "toolzerhub~wechat-official-account-articles-scraper",
          3, 0.013, "url", "create_time", "cover", "source_account"),
    Actor("AgentFlow", "agentflow~wechat-mp-scraper",
          5, 0.021, "url", "publishedAt", "coverUrl", "accountId"),
    Actor("SocialDataX", "socialdatax~socialdatax-wechat-mp-data-api",
          5, 0.026, "article_url", "publish_time", "cover_image_url", "query_account_id"),
    Actor("DataXAPI", "dataxapi~wechat-official-account-articles",
          10, 0.041, "url", "published_at", "cover_url", "input"),
)


class ApifyError(Exception):
    """Only locally generated messages may reach Actions logs."""


class _LimitsDenied(ApifyError):
    """The credential cannot read account usage before a run."""


def _number(value: Any) -> float:
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        raise ApifyError("用量数据缺失")
    if not math.isfinite(value) or value < 0:
        raise ApifyError("用量数据异常")
    return float(value)


def _timestamp(value: Any) -> int:
    if re.fullmatch(r"[1-9]\d{9}", str(value)):
        return int(value)
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is not None:
            return int(stamp.timestamp())
    raise ApifyError("发布时间无效")


def _resource_id(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ApifyError("任务或数据集标识无效")
    return value


def _articles(
    actor: Actor, dataset: Any, ghid: str, biz: str
) -> list[dict[str, Any]]:
    if not isinstance(dataset, list) or not dataset or len(dataset) > actor.limit:
        raise ApifyError("列表为空或超限，请检查供应商试用额度和服务状态")
    rows = []
    for item in dataset:
        if not isinstance(item, dict) or item.get("error") or item.get("success") is False:
            raise ApifyError("供应商未返回有效文章，请检查试用限制")
        if item.get(actor.account_field) != ghid:
            raise ApifyError("公众号原始 ID 不符")
        raw = item.get(actor.url_field)
        title = item.get("title")
        if not isinstance(raw, str) or not isinstance(title, str) or not title.strip():
            raise ApifyError("文章标题或链接缺失")
        url = html.unescape(raw.strip())
        parsed = urlsplit(url)
        query = parse_qs(parsed.query)
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.netloc != "mp.weixin.qq.com"
            or parsed.path != "/s"
            or query.get("__biz") != [biz]
            or any(len(query.get(k, [])) != 1 for k in ("mid", "idx", "sn", "chksm"))
            or not query["mid"][0].isdigit()
            or not query["idx"][0].isdigit()
        ):
            raise ApifyError("微信原文链接不完整或归属不符")
        cover = item.get(actor.cover_field)
        if not cover and isinstance(item.get("ext"), dict):
            cover = item["ext"].get(actor.cover_field)
        cover = html.unescape(cover) if isinstance(cover, str) else ""
        if not re.match(r"^(?:https?:)?//(?:mmbiz\.qpic\.cn|mmbiz\.qlogo\.cn)/", cover):
            cover = ""
        rows.append({
            "title": title.strip(),
            "downloadUrl": parsed._replace(scheme="https").geturl(),
            "coverUrl": cover,
            "publishTime": _timestamp(item.get(actor.time_field)),
        })
    return rows


class ApifyHistory:
    def __init__(self, token: str | tuple[str, ...]) -> None:
        if isinstance(token, str):
            token = (token,) if token else ()
        self._tokens = token
        self._index = 0
        self._session = requests.Session()
        self._reserved = 0.0
        self._pause = ""
        self.report: list[str] = []

    def _request(
        self, path: str, params: Optional[dict] = None, body: Optional[dict] = None
    ) -> Any:
        # Never repeat a POST after a timeout. It may already have been charged.
        try:
            response = self._session.request(
                "POST" if body is not None else "GET",
                API_ROOT + path,
                params=params, json=body,
                headers={"Authorization": f"Bearer {self._tokens[self._index]}"},
                timeout=(10, 60), allow_redirects=False,
            )
        except (requests.RequestException, UnicodeError) as error:
            raise ApifyError(f"网络请求失败（{type(error).__name__}）") from None
        status = response.status_code
        if path == "/users/me/limits" and status in {401, 403}:
            raise _LimitsDenied(f"Key #{self._index + 1} 无法读取用量（HTTP {status}）")
        if status == 401:
            self._pause = f"Apify Key #{self._index + 1} 认证失败，本轮暂停"
        elif status == 429:
            self._pause = "Apify 限流，本轮暂停"
        if self._pause:
            raise ApifyError(self._pause)
        if status not in {200, 201}:
            detail = {
                402: "请检查平台额度或供应商付费限制",
                403: "请检查令牌权限或供应商试用限制",
            }.get(status, "请求失败")
            raise ApifyError(f"HTTP {status}，{detail}")
        try:
            return response.json()
        except ValueError:
            raise ApifyError("响应不是有效 JSON") from None

    def _data(self, *args: Any, **kwargs: Any) -> dict:
        result = self._request(*args, **kwargs)
        if not isinstance(result, dict) or not isinstance(result.get("data"), dict):
            raise ApifyError("平台未返回任务或用量数据")
        return result["data"]

    def _limits(self) -> dict:
        # Switch credentials only before submission. Polling and dataset reads
        # must stay with the account that owns the run.
        while True:
            try:
                return self._data("/users/me/limits")
            except _LimitsDenied as error:
                if self._index + 1 >= len(self._tokens):
                    raise
                self._index += 1
                self.report.append(f"Apify {error}，改用 Key #{self._index + 1}")

    def _reserve(self, cap: float) -> None:
        try:
            data = self._limits()
            limit = min(MONTHLY_CAP_USD, _number(data["limits"]["maxMonthlyUsageUsd"]))
            used = _number(data["current"]["monthlyUsageUsd"])
        except (ApifyError, KeyError, TypeError, ValueError, OverflowError) as error:
            reason = str(error) if isinstance(error, ApifyError) else "用量数据缺失"
            self._pause = f"无法确认 Apify 剩余额度，跳过本轮 Apify（{reason}）"
            raise ApifyError(self._pause) from None
        # Usage on the platform may lag behind a just-finished or timed-out run.
        used = max(used, self._reserved)
        if used + cap > limit:
            reason = f"Apify 月预算不足，已用或预留 ${used:.4f}，上限 ${limit:.2f}"
            if used + min(actor.cap_usd for actor in ACTORS) > limit:
                self._pause = reason
            raise ApifyError(reason)
        self._reserved = used + cap

    def _run(self, actor: Actor, ghid: str) -> dict:
        run = self._data(
            f"/acts/{actor.slug}/runs",
            {"maxTotalChargeUsd": actor.cap_usd, "timeout": 90, "waitForFinish": 45},
            actor.inputs(ghid),
        )
        for _ in range(2):
            if run.get("status") not in {"READY", "RUNNING"}:
                break
            run_id = _resource_id(run.get("id"))
            run = self._data(f"/actor-runs/{run_id}", {"waitForFinish": 30})
        return run

    def fetch(
        self, name: str, ghid: str, biz: str, known_urls: frozenset[str]
    ) -> list[dict]:
        if not self._tokens:
            if not self.report:
                self.report.append("Apify 未配置 APIFY_TOKENS 或 APIFY_TOKEN，跳过")
            return []
        if self._pause:
            return []
        if not biz or not re.fullmatch(r"gh_[A-Za-z0-9_-]+", ghid):
            self.report.append("Apify 缺少已核实的公众号原始 ID 或 biz，跳过")
            return []
        # An Actor returns a capped window, not a real last page. Require overlap
        # with the archive so a long outage cannot silently skip older posts.
        known = set()
        for url in known_urls:
            query = parse_qs(urlsplit(url).query)
            if query.get("__biz") == [biz] and "mid" in query and "idx" in query:
                known.add((query["mid"][0], query["idx"][0]))
        if not known:
            self.report.append("Apify 缺少可用于增量比对的归档链接，跳过")
            return []
        for actor in ACTORS:
            label = f"Apify {actor.name} · {name}"
            cost = "未启动"
            try:
                self._reserve(actor.cap_usd)
                cost = f"费用待核对，单次上限 ${actor.cap_usd:.3f}"
                run = self._run(actor, ghid)
                if run.get("status") != "SUCCEEDED":
                    raise ApifyError("任务失败或超时，请核对平台运行记录")
                dataset = _resource_id(run.get("defaultDatasetId"))
                items = self._request(f"/datasets/{dataset}/items", {"limit": actor.limit + 1})
                # A trial can deliver a usable partial page. Never echo untrusted text.
                if not items:
                    message = str(run.get("statusMessage", "")).lower()
                    if "trial" in message or "paid plan" in message:
                        raise ApifyError("未返回文章，请检查供应商试用额度或套餐限制")
                rows = _articles(actor, items, ghid, biz)
                cost = actor.estimate(len(rows))
                for row in rows:
                    q = parse_qs(urlsplit(row["downloadUrl"]).query)
                    if (q["mid"][0], q["idx"][0]) in known:
                        self.report.append(f"{label} 取得 {len(rows)} 条有效记录，{cost}")
                        return rows
                raise ApifyError("本页未覆盖已归档文章，继续查找更早记录")
            except (ApifyError, ValueError, OverflowError, TypeError) as error:
                reason = str(error) if isinstance(error, ApifyError) else "响应字段无效"
                self.report.append(f"{label} {reason}，{cost}")
                if self._pause:
                    break
        return []
