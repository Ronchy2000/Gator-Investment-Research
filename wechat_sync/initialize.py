"""Add or update non-secret configuration for a WeChat account."""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ACCOUNT_FILE = PROJECT_ROOT / "wechat_sync" / "accounts.json"
DEFAULT_INDEX_ROOT = PROJECT_ROOT / "wechat_sync" / "indexes"
DEFAULT_ACCOUNT_SLUG = "huode-xinxicha"
DEFAULT_ACCOUNT_NAME = "获得信息差"
DEFAULT_SEED_URL = "https://mp.weixin.qq.com/s/zmDm_g8Jh9M6gEI1R8xq7g"
DEFAULT_EARLIEST_DATE = "2026-06-15"


def _save_account(
    path: Path,
    slug: str,
    name: str,
    seed_url: str,
    earliest_date: str,
    biz: str,
    wechat_data_wxid: str,
    wechat_id: str,
) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = {"version": 3, "accounts": []}
    if not isinstance(payload, dict) or not isinstance(payload.get("accounts"), list):
        raise ValueError("accounts.json 结构无效")

    existing = next(
        (
            item
            for item in payload["accounts"]
            if isinstance(item, dict) and str(item.get("slug", "")) == slug
        ),
        {},
    )
    configured_account = {
        "slug": slug,
        "name": name,
        "intro": str(existing.get("intro", "")).strip(),
        "seed_article_url": seed_url,
        "earliest_date": earliest_date,
    }
    for key, value in (
        ("biz", biz),
        ("identity_article_url", ""),
        ("wechat_data_wxid", wechat_data_wxid),
        ("wechat_id", wechat_id),
    ):
        configured_value = value.strip() or str(existing.get(key, "")).strip()
        if configured_value:
            configured_account[key] = configured_value
    if existing.get("reported_article_count") is not None:
        configured_account["reported_article_count"] = int(
            existing["reported_article_count"]
        )
    if existing.get("history_note"):
        configured_account["history_note"] = str(existing["history_note"])

    accounts = [
        item
        for item in payload["accounts"]
        if not isinstance(item, dict) or str(item.get("slug", "")) != slug
    ]
    accounts.append(configured_account)
    updated = {"version": 3, "accounts": accounts}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = path.with_suffix(path.suffix + ".tmp")
    temporary_path.write_text(
        json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temporary_path.replace(path)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="新增或更新微信公众号同步配置")
    parser.add_argument("--slug", default=DEFAULT_ACCOUNT_SLUG)
    parser.add_argument("--name", default=DEFAULT_ACCOUNT_NAME)
    parser.add_argument("--seed-url", default=DEFAULT_SEED_URL)
    parser.add_argument("--earliest-date", default=DEFAULT_EARLIEST_DATE)
    parser.add_argument("--biz", default="", help="公众号文章长链接中的 __biz")
    parser.add_argument(
        "--wechat-data-wxid",
        default="",
        help="可选，WeChat Data 使用的 gh_* 原始 ID",
    )
    parser.add_argument(
        "--wechat-id",
        default="",
        help="可选，SIAN user-posts 使用的公众号微信号",
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_ACCOUNT_FILE)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", args.slug):
        raise SystemExit("slug 只能包含小写字母、数字和单个连字符")
    parsed_url = urlparse(args.seed_url)
    if parsed_url.scheme != "https" or parsed_url.netloc != "mp.weixin.qq.com":
        raise SystemExit("种子链接必须是 https://mp.weixin.qq.com/ 公开文章链接")
    try:
        datetime.strptime(args.earliest_date, "%Y-%m-%d")
    except ValueError as error:
        raise SystemExit("earliest-date 必须使用 YYYY-MM-DD 格式") from error

    try:
        _save_account(
            args.output.resolve(),
            args.slug,
            args.name,
            args.seed_url,
            args.earliest_date,
            args.biz,
            args.wechat_data_wxid,
            args.wechat_id,
        )
        index_path = DEFAULT_INDEX_ROOT / f"{args.slug}.json"
        if not index_path.exists():
            index_path.parent.mkdir(parents=True, exist_ok=True)
            index_path.write_text(
                json.dumps(
                    {
                        "version": 4,
                        "account": {
                            "slug": args.slug,
                            "name": args.name,
                            "seedArticleUrl": args.seed_url,
                        },
                        "earliestDate": args.earliest_date,
                        "updatedAt": datetime.now().astimezone().isoformat(),
                        "backfillComplete": False,
                        "backfillNextPage": 1,
                        "pendingArticles": [],
                        "articles": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    except (OSError, ValueError) as error:
        print(f"初始化失败：{error}")
        return 1

    print(f"公众号配置成功：{args.name}")
    print(f"非敏感配置已更新：{args.output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
