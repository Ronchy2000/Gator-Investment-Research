"""Synchronize configured WeChat accounts into the shared article archive."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from .client import (
    AccountReference,
    PaidLookupDeferred,
    RapidAPIArticleUnavailable,
    RapidAPIClient,
    RapidAPIError,
    load_api_key_pool,
    load_apify_tokens,
    load_getone_key,
    load_justone_token,
)
from .downloader import ArticleSummary, WeChatArticleDownloader


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = Path(__file__).resolve().parent / "accounts.json"
INDEX_ROOT = Path(__file__).resolve().parent / "indexes"
SHANGHAI = ZoneInfo("Asia/Shanghai")
MAX_LIST_PAGES_PER_ACCOUNT = 40
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


@dataclass(frozen=True)
class AccountConfig:
    slug: str
    name: str
    seed_article_url: str
    biz: str
    wechat_data_wxid: str
    wechat_id: str
    earliest: date
    reported_count: Optional[int]


@dataclass(frozen=True)
class CollectionState:
    articles: list[ArticleSummary]
    backfill_complete: bool
    backfill_next_page: int
    backfill_offset: str


def _write_actions_outputs(
    succeeded: int, failed: int, failed_accounts: list[str], client: RapidAPIClient
) -> None:
    # Expose only validated slugs, counts and local messages to public issues.
    report = client.api_report()
    for line in report:
        print(line)
    for diagnostic in sorted(client.diagnostics):
        print(f"::warning title=公众号同步降级::{diagnostic}")
    output_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as output:
        output.write(f"articles_synced={succeeded}\n")
        output.write(f"articles_failed={failed}\n")
        output.write(f"accounts_failed={len(failed_accounts)}\n")
        output.write(f"failed_accounts={', '.join(failed_accounts)}\n")
        output.write(f"deferred_accounts={', '.join(client.deferred_accounts)}\n")
        output.write(f"diagnostics={' / '.join(sorted(client.diagnostics))}\n")
        output.write("api_report<<END_API_REPORT\n")
        for line in report:
            output.write(f"- {line}\n")
        output.write("END_API_REPORT\n")


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"配置文件不是 JSON 对象: {path}")
    return payload


def _load_accounts(selected_slugs: set[str]) -> list[AccountConfig]:
    payload = _load_json(CONFIG_PATH)
    raw_accounts = payload.get("accounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise ValueError("accounts.json 的 accounts 必须是非空数组")

    accounts: list[AccountConfig] = []
    seen_slugs: set[str] = set()
    for item in raw_accounts:
        if not isinstance(item, dict):
            raise ValueError("accounts.json 包含无效账号配置")
        slug = str(item.get("slug", "")).strip()
        name = str(item.get("name", "")).strip()
        seed_article_url = str(item.get("seed_article_url", "")).strip()
        biz = str(item.get("biz", "")).strip()
        wechat_data_wxid = str(item.get("wechat_data_wxid", "")).strip()
        wechat_id = str(item.get("wechat_id", "")).strip()
        earliest_value = str(item.get("earliest_date", "")).strip()
        raw_reported_count = item.get("reported_article_count")
        if (
            not SLUG_RE.fullmatch(slug)
            or not name
            or not seed_article_url.startswith("https://mp.weixin.qq.com/")
            or not earliest_value
        ):
            raise ValueError(
                "公众号配置缺少有效 slug、name、seed_article_url 或 "
                f"earliest_date: {item}"
            )
        if slug in seen_slugs:
            raise ValueError(f"公众号 slug 重复: {slug}")
        seen_slugs.add(slug)
        reported_count = None
        if raw_reported_count is not None:
            reported_count = int(raw_reported_count)
            if reported_count < 1:
                raise ValueError(f"公众号 reported_article_count 必须大于 0: {slug}")
        if not selected_slugs or slug in selected_slugs:
            accounts.append(
                AccountConfig(
                    slug=slug,
                    name=name,
                    seed_article_url=seed_article_url,
                    biz=biz,
                    wechat_data_wxid=wechat_data_wxid,
                    wechat_id=wechat_id,
                    earliest=date.fromisoformat(earliest_value),
                    reported_count=reported_count,
                )
            )

    unknown = selected_slugs - seen_slugs
    if unknown:
        raise ValueError(f"未找到公众号配置: {', '.join(sorted(unknown))}")
    return accounts


def _timestamp(value: Any) -> datetime:
    if isinstance(value, str):
        normalized = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=SHANGHAI)
            return parsed.astimezone(SHANGHAI)
    timestamp = float(value)
    if timestamp > 10_000_000_000:
        timestamp /= 1000
    return datetime.fromtimestamp(timestamp, tz=SHANGHAI)


def _first_string(item: dict[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _normalize_article(item: dict[str, Any]) -> ArticleSummary:
    article_id = _first_string(item, ("id", "articleId", "article_id"))
    url = _first_string(item, ("url", "link", "articleUrl", "article_url"))
    title = _first_string(item, ("title", "name"))
    cover_url = _first_string(item, ("picUrl", "cover", "coverUrl", "pic_url"))
    published_value = next(
        (
            item[key]
            for key in ("publishTime", "publish_time", "publishedAt", "createTime")
            if item.get(key) is not None
        ),
        None,
    )
    if not article_id or not url or published_value is None:
        raise ValueError(f"文章列表项缺少必要字段: {item}")
    return ArticleSummary(
        article_id=article_id,
        title=title or article_id,
        url=url,
        cover_url=cover_url,
        published_at=_timestamp(published_value),
        download_url=_first_string(item, ("downloadUrl",)),
    )


def _url_key(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.netloc.lower() == "mp.weixin.qq.com" and parsed.path.startswith("/s/"):
        return urlunsplit(("https", "mp.weixin.qq.com", parsed.path.rstrip("/"), "", ""))
    if parsed.netloc.lower() == "mp.weixin.qq.com" and parsed.path.rstrip("/") == "/s":
        allowed = {"__biz", "mid", "idx", "sn"}
        query = [
            (key, item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=False)
            if key in allowed
        ]
        return urlunsplit(
            ("https", "mp.weixin.qq.com", "/s", urlencode(sorted(query)), "")
        )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _is_indexed(
    article: ArticleSummary,
    indexed_ids: set[str],
    indexed_urls: set[str],
    indexed_title_dates: set[tuple[str, date]],
) -> bool:
    return (
        article.article_id in indexed_ids
        or _url_key(article.url) in indexed_urls
        or (article.title, article.published_at.date()) in indexed_title_dates
    )


def _pending_record(article: ArticleSummary) -> dict[str, str]:
    return {
        "articleId": article.article_id,
        "title": article.title,
        "url": article.url,
        "coverUrl": article.cover_url,
        "publishedAt": article.published_at.isoformat(),
    }


def _save_index(path: Path, index: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(".json.tmp")
    temporary_path.write_text(
        json.dumps(index, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def _collection_state(
    articles: Iterable[ArticleSummary],
    backfill_complete: bool,
    backfill_next_page: int,
    backfill_offset: str,
) -> CollectionState:
    unique = {_url_key(article.url): article for article in articles}
    return CollectionState(
        articles=sorted(unique.values(), key=lambda article: article.published_at),
        backfill_complete=backfill_complete,
        backfill_next_page=backfill_next_page,
        backfill_offset=backfill_offset,
    )


def _account_reference(
    account: AccountConfig,
    archived: Iterable[dict[str, Any]] = (),
    known_urls: frozenset[str] = frozenset(),
    *,
    history_v2: bool = False,
    allow_paid: bool = True,
) -> AccountReference:
    # The archive is newest first. Only use published articles from this biz,
    # never pending downloads or removed posts, to look up account metadata.
    recent: list[str] = []
    for entry in archived:
        if not isinstance(entry, dict) or not account.biz:
            continue
        url = str(entry.get("sourceUrl", "")).strip()
        if not url.startswith("https://mp.weixin.qq.com/s?"):
            continue
        query = parse_qs(urlsplit(url).query)
        if query.get("__biz") != [account.biz] or not query.get("mid"):
            continue
        if url not in recent:
            recent.append(url)
        if len(recent) == 2:
            break
    return AccountReference(
        name=account.name,
        article_url=account.seed_article_url,
        biz=account.biz,
        wechat_data_wxid=account.wechat_data_wxid,
        wechat_id=account.wechat_id,
        recent_urls=tuple(recent),
        history_v2=history_v2,
        known_urls=known_urls,
        allow_paid=allow_paid,
    )


def _collect_articles(
    client: RapidAPIClient,
    account: AccountConfig,
    reference: AccountReference,
    indexed_ids: set[str],
    indexed_urls: set[str],
    indexed_title_dates: set[tuple[str, date]],
    backfill_complete: bool,
    backfill_next_page: int,
    backfill_offset: str,
    max_pages: int,
    delay_seconds: float,
) -> CollectionState:
    collected: dict[str, ArticleSummary] = {}
    offset = ""
    prior_urls: set[str] = set()
    reached_incremental_boundary = False

    # Incremental sync starts at the selected product's newest page; persisted
    # V2 cursors remain reserved for explicit historical backfills.
    for page_position in range(1, max_pages + 1):
        history_page = client.fetch_history_page(reference, offset)
        page_articles = [_normalize_article(row) for row in history_page.rows]
        if not page_articles:
            reached_incremental_boundary = True
            break

        page_urls = {_url_key(article.url) for article in page_articles}
        if page_urls and page_urls.issubset(prior_urls):
            reached_incremental_boundary = True
            break
        prior_urls.update(page_urls)

        for article in page_articles:
            if (
                article.published_at.date() >= account.earliest
                and not _is_indexed(
                    article, indexed_ids, indexed_urls, indexed_title_dates
                )
            ):
                collected[_url_key(article.url)] = article

        if (
            any(
                article.published_at.date() < account.earliest
                for article in page_articles
            )
            or any(
                _is_indexed(
                    article, indexed_ids, indexed_urls, indexed_title_dates
                )
                for article in page_articles
            )
            or history_page.is_end
            or not history_page.next_offset
        ):
            reached_incremental_boundary = True
            break

        offset = history_page.next_offset
        if page_position < max_pages:
            time.sleep(delay_seconds)

    if not reached_incremental_boundary:
        raise RapidAPIError(
            f"{account.name} 连续 {max_pages} 页仍未遇到已入库文章，"
            "为避免增量漏文已停止，请提高 --max-pages 后重试"
        )

    return _collection_state(
        collected.values(),
        backfill_complete,
        backfill_next_page,
        backfill_offset,
    )


def _collect_history_articles(
    client: RapidAPIClient,
    account: AccountConfig,
    indexed_ids: set[str],
    indexed_urls: set[str],
    indexed_title_dates: set[tuple[str, date]],
    backfill_offset: str,
    backfill_next_page: int,
    max_pages: int,
    delay_seconds: float,
) -> CollectionState:
    collected: dict[str, ArticleSummary] = {}
    offset = backfill_offset
    page_number = backfill_next_page if offset else 1
    backfill_complete = False

    for page_position in range(1, max_pages + 1):
        try:
            history_page = client.fetch_history_page(
                _account_reference(account, history_v2=True),
                offset,
                preferred_provider="justone",
            )
        except RapidAPIError:
            if page_position == 1:
                raise
            print(
                f"[{account.name}] V2 历史列表额度已停止本批回补，"
                f"断点保留在第 {page_number} 页"
            )
            break

        page_articles = [_normalize_article(row) for row in history_page.rows]
        for article in page_articles:
            if (
                article.published_at.date() >= account.earliest
                and not _is_indexed(
                    article,
                    indexed_ids,
                    indexed_urls,
                    indexed_title_dates,
                )
            ):
                collected[_url_key(article.url)] = article

        reached_boundary = any(
            article.published_at.date() < account.earliest
            for article in page_articles
        )
        if reached_boundary or history_page.is_end or not history_page.next_offset:
            backfill_complete = True
            offset = ""
            page_number += 1
            break

        offset = history_page.next_offset
        page_number += 1
        if page_position < max_pages:
            time.sleep(delay_seconds)

    return CollectionState(
        articles=sorted(collected.values(), key=lambda article: article.published_at),
        backfill_complete=backfill_complete,
        backfill_next_page=page_number,
        backfill_offset=offset,
    )


def _synchronize_account(
    account: AccountConfig,
    client: RapidAPIClient,
    downloader: WeChatArticleDownloader,
    max_pages: int,
    delay_seconds: float,
    history_v2: bool,
    allow_paid: bool = True,
) -> tuple[int, int, str]:
    index_path = INDEX_ROOT / f"{account.slug}.json"
    index = _load_json(index_path)
    client.restore_ids(account.biz, index.get("verifiedAccountIds"))
    existing_entries = index.get("articles", [])
    if not isinstance(existing_entries, list):
        raise ValueError(f"{index_path.name} 的 articles 字段不是数组")

    indexed_ids = {
        str(entry.get("articleId", "")).strip()
        for entry in existing_entries
        if isinstance(entry, dict) and str(entry.get("articleId", "")).strip()
    }
    indexed_urls = {
        _url_key(str(entry.get("sourceUrl", "")))
        for entry in existing_entries
        if isinstance(entry, dict) and str(entry.get("sourceUrl", "")).strip()
    }
    indexed_title_dates = {
        (
            str(entry.get("title", "")).strip(),
            _timestamp(entry.get("publishedAt")).date(),
        )
        for entry in existing_entries
        if isinstance(entry, dict)
        and str(entry.get("title", "")).strip()
        and entry.get("publishedAt") is not None
    }

    raw_unavailable = index.get("unavailableArticles", [])
    if not isinstance(raw_unavailable, list):
        raise ValueError(f"{index_path.name} 的 unavailableArticles 字段不是数组")
    unavailable_articles = list(raw_unavailable)
    for item in unavailable_articles:
        if not isinstance(item, dict):
            raise ValueError(f"{index_path.name} 的 unavailableArticles 包含无效记录")
        article = _normalize_article(item)
        indexed_ids.add(article.article_id)
        indexed_urls.add(_url_key(article.url))

    raw_pending = index.get("pendingArticles", [])
    if not isinstance(raw_pending, list):
        raise ValueError(f"{index_path.name} 的 pendingArticles 字段不是数组")
    pending_by_id: dict[str, ArticleSummary] = {}
    for item in raw_pending:
        if not isinstance(item, dict):
            continue
        article = _normalize_article(item)
        if not _is_indexed(
            article, indexed_ids, indexed_urls, indexed_title_dates
        ):
            pending_by_id[article.article_id] = article

    migrated_complete_default = bool(existing_entries) and "backfillComplete" not in index
    backfill_complete = bool(
        index.get("backfillComplete", migrated_complete_default)
    )
    known_history_remaining = (
        account.reported_count is not None
        and len(existing_entries) < account.reported_count
    )
    backfill_next_page = max(1, int(index.get("backfillNextPage", 1)))
    backfill_offset = str(index.get("backfillOffset") or "").strip()
    if history_v2 and not backfill_offset:
        # Legacy page numbers cannot be reused as V2 opaque cursors.
        backfill_next_page = 1
    if history_v2 and known_history_remaining and backfill_complete:
        backfill_complete = False
        print(
            f"[{account.name}] 已归档 {len(existing_entries)}/"
            f"{account.reported_count} 篇，继续探测可能延迟开放的历史分页"
        )
    list_error = ""
    if history_v2:
        collection = _collect_history_articles(
            client=client,
            account=account,
            indexed_ids=indexed_ids,
            indexed_urls=indexed_urls,
            indexed_title_dates=indexed_title_dates,
            backfill_offset=backfill_offset,
            backfill_next_page=backfill_next_page,
            max_pages=max_pages,
            delay_seconds=delay_seconds,
        )
    else:
        try:
            collection = _collect_articles(
                client=client,
                account=account,
                reference=_account_reference(
                    account, existing_entries, frozenset(indexed_urls), allow_paid=allow_paid
                ),
                indexed_ids=indexed_ids,
                indexed_urls=indexed_urls,
                indexed_title_dates=indexed_title_dates,
                backfill_complete=backfill_complete,
                backfill_next_page=backfill_next_page,
                backfill_offset=backfill_offset,
                max_pages=max_pages,
                delay_seconds=delay_seconds,
            )
        except RapidAPIError as error:
            # A list outage must not starve previously discovered articles.
            if isinstance(error, PaidLookupDeferred):
                client.deferred_accounts.append(account.slug)
            else:
                list_error = str(error)
            print(f"[{account.name}] 列表失败，保留断点并处理重试队列: {error}")
            collection = CollectionState(
                [], backfill_complete, backfill_next_page, backfill_offset
            )
    for article in collection.articles:
        if not _is_indexed(
            article, indexed_ids, indexed_urls, indexed_title_dates
        ):
            pending_by_id[article.article_id] = article

    entries = list(existing_entries)

    def save_state() -> None:
        next_index = {
            "version": 6,
            "account": {
                "slug": account.slug,
                "name": account.name,
                "seedArticleUrl": account.seed_article_url,
            },
            "earliestDate": account.earliest.isoformat(),
            "backfillComplete": collection.backfill_complete,
            "backfillNextPage": collection.backfill_next_page,
            "backfillOffset": collection.backfill_offset,
            "pendingArticles": [
                _pending_record(article)
                for article in sorted(
                    pending_by_id.values(),
                    key=lambda item: item.published_at,
                    reverse=True,
                )
            ],
            "unavailableArticles": unavailable_articles,
            "articles": entries,
        }
        verified = client.verified_ids(account.biz)
        if verified:
            next_index["verifiedAccountIds"] = verified
        current_without_timestamp = {
            key: value for key, value in index.items() if key != "updatedAt"
        }
        if current_without_timestamp == next_index:
            return
        next_index["updatedAt"] = datetime.now(tz=SHANGHAI).isoformat()
        _save_index(index_path, next_index)
        index.clear()
        index.update(next_index)

    save_state()
    pending = sorted(pending_by_id.values(), key=lambda article: article.published_at)
    backfill_label = "历史回补完成" if collection.backfill_complete else (
        f"历史回补待续（下次从第 {collection.backfill_next_page} 页附近继续）"
    )
    print(
        f"[{account.name}] 发现 {len(collection.articles)} 篇未入库文章，"
        f"本次需处理 {len(pending)} 篇（含失败重试）；{backfill_label}"
    )

    succeeded = 0
    unavailable_count = 0
    failures: list[tuple[ArticleSummary, str]] = []
    for position, article in enumerate(pending, start=1):
        print(f"[{account.name} {position}/{len(pending)}] 下载 {article.title}")
        try:
            try:
                # The public WeChat DOM is authoritative for text/image order.
                downloaded = downloader.download(article, account.name)
                print("  已从微信原文保留正文结构")
            except Exception as direct_error:
                print(f"  微信原文不可用（{direct_error}），切换详情接口")
                detail = client.fetch_article_detail(article.url, account.name, account.biz)
                downloaded = downloader.download_detail(
                    article, account.name, detail
                )
        except RapidAPIArticleUnavailable as error:
            unavailable_articles.append(
                {
                    **_pending_record(article),
                    "reason": str(error),
                    "unavailableAt": datetime.now(tz=SHANGHAI).isoformat(),
                }
            )
            pending_by_id.pop(article.article_id, None)
            indexed_ids.add(article.article_id)
            indexed_urls.add(_url_key(article.url))
            unavailable_count += 1
            print(f"  已记录下架，停止自动重试: {error}")
        except Exception as error:
            failures.append((article, str(error)))
            print(f"  失败: {error}", file=sys.stderr)
        else:
            relative_path = downloaded.markdown_path.relative_to(PROJECT_ROOT).as_posix()
            entries.append(
                {
                    "articleId": downloaded.article_id,
                    "title": downloaded.title,
                    "publishedAt": downloaded.published_at.isoformat(),
                    "sourceUrl": downloaded.source_url,
                    "markdownPath": relative_path,
                    "cover": downloaded.cover_path,
                    "assetCount": downloaded.asset_count,
                }
            )
            entries.sort(key=lambda entry: str(entry.get("publishedAt", "")), reverse=True)
            indexed_ids.add(downloaded.article_id)
            indexed_urls.add(_url_key(downloaded.source_url))
            indexed_title_dates.add(
                (downloaded.title, downloaded.published_at.date())
            )
            pending_by_id.pop(article.article_id, None)
            succeeded += 1
            print(f"  已保存 {relative_path}，本地资源 {downloaded.asset_count} 个")
        save_state()
        if position < len(pending):
            time.sleep(delay_seconds)

    if unavailable_articles:
        print(
            f"[{account.name}] 已记录下架 {len(unavailable_articles)} 篇"
            f"（本次新标记 {unavailable_count} 篇），元数据和原因已保留"
        )
    if failures:
        print(f"[{account.name}] 以下文章保留到下次同步重试：", file=sys.stderr)
        for article, message in failures:
            print(f"- {article.title}: {message}", file=sys.stderr)
    return succeeded, len(failures), list_error


def synchronize(
    max_pages: int,
    delay_seconds: float,
    selected_slugs: set[str],
    history_v2: bool,
) -> tuple[int, int, list[str]]:
    accounts = _load_accounts(selected_slugs)
    paid_account = (
        os.environ.get("WECHAT_PAID_ACCOUNT", "").strip()
        or os.environ.get("JUSTONEAPI_SCHEDULED_ACCOUNT", "").strip()
    )
    if paid_account and not history_v2:
        if not any(account.slug == paid_account for account in accounts):
            raise ValueError("定时任务的付费公众号不在同步列表中，请检查工作流配置")
        # Give the scheduled account first use of any remaining free quota.
        accounts.sort(key=lambda account: account.slug != paid_account)
    key_pool = load_api_key_pool()
    apify_tokens = () if history_v2 else load_apify_tokens()
    client = RapidAPIClient(
        key_pool,
        apify_tokens=apify_tokens,
        getone_key="" if history_v2 else load_getone_key(),
        justone_token="" if history_v2 else load_justone_token(),
    )
    print(
        f"已加载 {client.key_count} 个 RapidAPI Key、{client.provider_count} 套产品，"
        "按产品和 Key 分别轮换并自动故障转移"
    )
    if not history_v2:
        print(f"已加载 {len(apify_tokens)} 个 Apify Key")
        print("增量首屏按 RapidAPI → Apify → GetOneAPI V2 → JustOneAPI V1 查询")
    downloader = WeChatArticleDownloader()
    succeeded = 0
    failed = 0
    account_errors: list[str] = []
    failed_accounts: list[str] = []

    for position, account in enumerate(accounts, start=1):
        print(f"=== 同步公众号：{account.name} ({account.slug}) ===")
        try:
            account_succeeded, account_failed, list_error = _synchronize_account(
                account=account,
                client=client,
                downloader=downloader,
                max_pages=max_pages,
                delay_seconds=delay_seconds,
                history_v2=history_v2,
                allow_paid=not paid_account or account.slug == paid_account,
            )
        except (OSError, ValueError, RapidAPIError) as error:
            list_error = str(error) or type(error).__name__
            print(f"[{account.name}] 同步失败: {error}", file=sys.stderr)
        else:
            succeeded += account_succeeded
            failed += account_failed
        if list_error:
            account_errors.append(f"{account.name}: {list_error}")
            failed_accounts.append(account.slug)
        if position < len(accounts):
            time.sleep(delay_seconds)

    _write_actions_outputs(succeeded, failed, failed_accounts, client)
    return succeeded, failed, account_errors


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="同步已配置的微信公众号文章")
    parser.add_argument(
        "--account",
        action="append",
        default=[],
        help="只同步指定账号 slug；可重复使用，默认同步全部账号",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=1,
        help="每个公众号最多读取的列表页数（默认 1）",
    )
    parser.add_argument("--delay", type=float, default=2.0, help="请求间隔秒数")
    parser.add_argument(
        "--history-v2",
        action="store_true",
        help="使用带 offset 游标的 V2 接口回补历史；会消耗 Pro 月度额度",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.max_pages < 1:
        print("--max-pages 必须大于 0", file=sys.stderr)
        return 2
    if args.max_pages > MAX_LIST_PAGES_PER_ACCOUNT:
        print(
            f"--max-pages 不能超过 {MAX_LIST_PAGES_PER_ACCOUNT}，"
            "避免单次任务过度消耗 RapidAPI 月度额度",
            file=sys.stderr,
        )
        return 2
    if args.delay < 0:
        print("--delay 不能小于 0", file=sys.stderr)
        return 2
    try:
        succeeded, failed, account_errors = synchronize(
            max_pages=args.max_pages,
            delay_seconds=args.delay,
            selected_slugs=set(args.account),
            history_v2=args.history_v2,
        )
    except (OSError, ValueError, RapidAPIError) as error:
        print(f"同步失败: {error}", file=sys.stderr)
        return 1

    for message in account_errors:
        print(f"- {message}", file=sys.stderr)
    print(
        f"同步完成：新增 {succeeded} 篇，文章失败 {failed} 篇，"
        f"账号失败 {len(account_errors)} 个"
    )
    return 1 if failed or account_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
