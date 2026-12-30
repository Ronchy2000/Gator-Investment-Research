"""WeChat sources with RapidAPI rotation, Apify and paid list fallbacks."""

from __future__ import annotations

import hashlib
import html as html_module
import json
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence, TypeVar
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import requests

from .apify import ApifyHistory


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KEY_FILE = PROJECT_ROOT / "data" / "wechat" / "rapidapi-keys.json"
APIFY_TOKENS_FILE = DEFAULT_KEY_FILE.with_name("apify-tokens.json")
APIFY_TOKEN_FILE = DEFAULT_KEY_FILE.with_name("apify-token")
GETONE_KEY_FILE = DEFAULT_KEY_FILE.with_name("getoneapi-key")
GETONE_HISTORY_URL = "https://api.getoneapi.com/api/wechat-mp-v2/fetch_mp_article_list"
GETONE_CURSOR_PREFIX = "getoneapi:v2:"
JUSTONE_TOKEN_FILE = DEFAULT_KEY_FILE.with_name("justoneapi-token")
JUSTONE_HISTORY_URL = "https://api.justoneapi.com/api/weixin/get-account-history-articles/v1"
JUSTONE_CURSOR_PREFIX = "justoneapi:v1:"
# Fen per successful response as of 2026-12-29. Reporting only.
GETONE_V2_PRICE_FEN = 15
JUSTONE_V1_PRICE_FEN = 30
DEFAULT_API_HOST = "weixin-wechat-official-accounts-platform.p.rapidapi.com"
DEFAULT_API_URL = f"https://{DEFAULT_API_HOST}"
HISTORY_PATH = "/api/weixin/get-account-history-articles/v2"
DETAIL_PATH = "/api/weixin/get-article-detail/v4"
WECHAT_DATA_HOST = "wechat-data.p.rapidapi.com"
WECHAT_DATA_INFO_PATH = "/weixin/getinfo"
WECHAT_DATA_HISTORY_PATH = "/weixin/getps"
WECHAT_DATA_DETAIL_PATH = "/weixin/artinfo"
SIAN_HOST = (
    "wechat-Wei-Xin-Gong-Zhong-Hao-official-accounts-data-api.p.rapidapi.com"
)
SIAN_ACCOUNT_SEARCH_PATH = "/wechat-accounts/keyword-search"
SIAN_HISTORY_PATH = "/wechat-accounts/user-posts"
SIAN_DETAIL_PATH = "/wechat-accounts/article-detail"
# RapidAPI's Official Accounts Platform and the direct endpoint can return
# the same code. Only the direct endpoint can diagnose our paid balance.
RAPIDAPI_KEY_ERRORS = {
    100: "Key 无效或未激活",
    302: "请求过快，稍后重试",
    303: "当日额度耗尽，等待重置",
    500: "服务商内部错误",
    600: "套餐无接口权限",
    601: "RapidAPI 上游账户余额不足，请核对该产品订阅",
    602: "RapidAPI 上游令牌达到消费上限",
}
GETONE_ERRORS = {
    0: "请求失败，请检查参数或稍后重试",
    301: "账户余额不足，请给 GetOneAPI 账户充值",
    302: "当前 Key 额度不足，请调整 GetOneAPI 密钥额度或更换 Key",
    401: "密钥无效或已停用，请检查 GETONEAPI_KEY",
    403: "账户已停用，请联系 GetOneAPI 支持",
    404: "接口不存在或暂不可用，请检查接口状态",
    429: "请求限速，稍后重试",
}
JUSTONE_ERRORS = {
    100: "令牌无效或失效，请更新 JUSTONEAPI_TOKEN",
    101: "白名单校验失败，请检查来源限制",
    202: "当前版本不支持请求参数，请核对接口版本",
    300: "接口不存在或已停用，请核对版本",
    301: "上游采集失败，稍后重试",
    302: "请求过快，稍后重试",
    303: "当日额度耗尽，次日再试",
    400: "参数错误，请核对公众号 ID 和分页参数",
    404: "接口或资源不存在，请核对请求地址和公众号 ID",
    500: "服务商内部错误，稍后重试",
    503: "服务暂不可用，稍后重试",
    600: "无接口权限，请检查官网授权",
    601: "账户余额不足，请给 JustOneAPI 账户充值",
    602: "令牌消费上限已达到，请检查令牌预算，充值不会提高此上限",
}
CURSOR_PREFIX = "rapidapi:"
ResponseValue = TypeVar("ResponseValue")


class RapidAPIError(RuntimeError):
    """No configured RapidAPI product could return usable data."""


class RapidAPIKeyError(RapidAPIError):
    """One API key cannot use one specific RapidAPI product."""


class HistoryQuotaError(RapidAPIKeyError):
    """V2 Pro quota is exhausted. Keep V4 eligible for ordinary requests."""


class RapidAPINetworkError(RapidAPIError):
    """A RapidAPI product failed before returning usable data."""


class RapidAPIProviderUnavailable(RapidAPIError):
    """A product lacks a usable key or required account identifier."""


class PaidLookupDeferred(RapidAPIError):
    """Free sources failed outside this account's paid schedule."""


class RapidAPIArticleUnavailable(RapidAPIError):
    """An article-detail provider explicitly reports removal or blocking."""


@dataclass(frozen=True)
class APIKeyPool:
    keys: tuple[str, ...]

    @property
    def size(self) -> int:
        return len(self.keys)


@dataclass(frozen=True)
class AccountReference:
    name: str
    article_url: str
    biz: str = ""
    wechat_data_wxid: str = ""
    wechat_id: str = ""
    recent_urls: tuple[str, ...] = ()
    history_v2: bool = False
    known_urls: frozenset[str] = frozenset()
    allow_paid: bool = True


@dataclass(frozen=True)
class HistoryPage:
    rows: list[dict[str, Any]]
    next_offset: str
    is_end: bool


@dataclass
class _PaidSource:
    """Per-run state. A quota failure on one service never blocks the other."""

    label: str
    secret_name: str
    credential: str = field(repr=False)
    cursor_prefix: str
    success_code: int
    price_fen: int
    errors: dict[int, str]
    pause_codes: frozenset[int]
    prefer_send_time: bool = False
    pause: str = ""
    calls: int = 0
    successes: int = 0
    unknown: int = 0
    pages: int = 0
    failures: set[str] = field(default_factory=set)

    def report(self) -> str:
        summary = "未调用"
        if self.calls:
            cost = self.successes * self.price_fen / 100
            summary = (
                f"请求 {self.calls} 次，业务码 {self.success_code} 共 {self.successes} 次，"
                f"有效列表 {self.pages} 页，估算 {cost:.2f} 元（未抵扣试用额度）"
            )
            if self.unknown:
                summary += f"。另有 {self.unknown} 次未确认计费结果，请查后台账单"
        if self.failures:
            summary += "。" + "。".join(sorted(self.failures))
        return f"{self.label} · {summary}"


@dataclass(frozen=True)
class _Provider:
    name: str
    label: str
    host: str
    base_url: str


PROVIDERS = (
    _Provider("justone", "Official Accounts Platform", DEFAULT_API_HOST, DEFAULT_API_URL),
    _Provider(
        "wechat-data",
        "WeChat Data",
        WECHAT_DATA_HOST,
        f"https://{WECHAT_DATA_HOST}",
    ),
    _Provider("sian", "SIAN WeChat Data", SIAN_HOST, f"https://{SIAN_HOST}"),
)
DETAIL_PROVIDER_NAMES = ("justone", "wechat-data")
PROVIDER_BY_NAME = {provider.name: provider for provider in PROVIDERS}
KEY_ERROR_TERMS = (
    "not subscribed",
    "not subscribe",
    "subscription",
    "invalid api key",
    "invalid key",
    "unauthorized",
    "forbidden",
    "quota",
    "rate limit",
    "too many requests",
    "exceeded",
    "订阅",
    "套餐",
    "额度",
    "限流",
    "鉴权",
    "无权限",
)
URL_FIELDS = (
    "url",
    "link",
    "art_url",
    "article_url",
    "article_link",
    "content_url",
)
TITLE_FIELDS = ("title", "name", "article_title")
COVER_FIELDS = (
    "cover",
    "cover_url",
    "cover_img_url",
    "pic",
    "pic_url",
    "image",
    "image_url",
)
PUBLISHED_FIELDS = (
    "publish_time",
    "publish_timestamp",
    "pub_time",
    "post_time",
    "post_date",
    "published_at",
    "published",
    "create_time",
    "create_timestamp",
    "update_time",
    "datetime",
    "timestamp",
    "date",
    "time",
)
ARTICLE_ID_FIELDS = ("appmsgid", "article_id", "msg_id", "id")
POSITION_FIELDS = ("position", "item_index", "idx")
HTML_FIELDS = (
    "html",
    "content_html",
    "article_html",
    "content",
    "article_content",
)
SOURCE_NAME_FIELDS = (
    "nickname",
    "source_name",
    "account_name",
    "wx_name",
)
DESCRIPTION_FIELDS = ("description", "desc", "digest", "summary")
ACCOUNT_ID_FIELDS = (
    "wxid",
    "wechat_id",
    "weixin_id",
    "alias",
    "original_id",
    "gh_id",
    "username",
    "account_id",
)
WECHAT_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,63}")


def _deduplicate_keys(values: Sequence[Any]) -> tuple[str, ...]:
    keys: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = str(value).strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    if not keys:
        raise RapidAPIKeyError("RapidAPI Key 池为空")
    return tuple(keys)


def _parse_key_pool(value: str) -> APIKeyPool:
    raw = value.strip()
    if not raw:
        raise RapidAPIKeyError("RapidAPI Key 池为空")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = [item for line in raw.splitlines() for item in line.split(",")]

    if isinstance(payload, dict):
        payload = payload.get("keys")
    if isinstance(payload, str):
        payload = [payload]
    if not isinstance(payload, list):
        raise RapidAPIKeyError("RAPIDAPI_KEYS 必须是 JSON 数组或包含 keys 的对象")
    return APIKeyPool(keys=_deduplicate_keys(payload))


def load_api_key_pool(path: Path = DEFAULT_KEY_FILE) -> APIKeyPool:
    """Load keys from Actions secrets or an ignored local file."""
    env_pool = os.environ.get("RAPIDAPI_KEYS", "").strip()
    if env_pool:
        return _parse_key_pool(env_pool)

    env_key = os.environ.get("RAPIDAPI_KEY", "").strip()
    if env_key:
        return APIKeyPool(keys=(env_key,))

    if not path.exists():
        raise RapidAPIKeyError(
            "未找到 RapidAPI Key；请配置 RAPIDAPI_KEYS，或运行 "
            "python -m wechat_sync.rapidapi_secrets --add"
        )
    try:
        return _parse_key_pool(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise RapidAPIKeyError(f"无法读取本地 RapidAPI Key 池: {error}") from error


def _load_credential(name: str, path: Path) -> str:
    token = os.environ.get(name, "").strip()
    if token:
        return token
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError):
        print(f"无法读取本地 {name} 凭据，本次跳过该来源")
        return ""


def load_apify_tokens() -> tuple[str, ...]:
    """Explicit environment credentials take precedence over local files."""
    pool = os.environ.get("APIFY_TOKENS", "").strip()
    if not pool and not os.environ.get("APIFY_TOKEN", "").strip():
        pool = _load_credential("APIFY_TOKENS", APIFY_TOKENS_FILE)
    if pool:
        try:
            values = json.loads(pool)
        except json.JSONDecodeError:
            values = None
        if isinstance(values, list) and values and all(
            isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._~-]+", value.strip())
            for value in values
        ):
            tokens = tuple(dict.fromkeys(value.strip() for value in values))
            # Actions masks the entire JSON secret, not necessarily each member.
            if os.environ.get("GITHUB_ACTIONS") == "true":
                for token in tokens:
                    print(f"::add-mask::{token}")
            return tokens
        print("APIFY_TOKENS 应为非空的令牌字符串数组，尝试读取 APIFY_TOKEN")
    single = _load_credential("APIFY_TOKEN", APIFY_TOKEN_FILE)
    return (single,) if single else ()


def load_getone_key() -> str:
    return _load_credential("GETONEAPI_KEY", GETONE_KEY_FILE)


def load_justone_token() -> str:
    return _load_credential("JUSTONEAPI_TOKEN", JUSTONE_TOKEN_FILE)


def _field_name(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _direct_value(item: dict[str, Any], names: Iterable[str]) -> Any:
    normalized = {_field_name(key): value for key, value in item.items()}
    for name in names:
        key = _field_name(name)
        if key in normalized and normalized[key] is not None:
            return normalized[key]
    return None


def _recursive_dicts(value: Any) -> Iterable[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _recursive_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _recursive_dicts(child)


def _deep_value(value: Any, names: Iterable[str]) -> Any:
    for item in _recursive_dicts(value):
        candidate = _direct_value(item, names)
        if candidate is not None:
            return candidate
    return None


def _text(value: Any) -> str:
    if isinstance(value, (dict, list)) or value is None:
        return ""
    return str(value).strip()


def _business_code(payload: Any) -> Optional[int]:
    if not isinstance(payload, dict):
        return None
    try:
        return int(payload.get("code"))
    except (TypeError, ValueError):
        return None


def _error_message(payload: Any) -> str:
    if not isinstance(payload, dict):
        return "未知错误"
    error = payload.get("error")
    values = [payload.get("message"), payload.get("msg"), payload.get("detail")]
    if isinstance(error, dict):
        values.extend((error.get("message"), error.get("code")))
    else:
        values.append(error)
    return next((_text(value) for value in values if _text(value)), "未知错误")


def _is_key_error(message: str) -> bool:
    normalized = message.casefold()
    return any(term in normalized for term in KEY_ERROR_TERMS)


def _key_failure_reason(message: str, status: int = 0) -> str:
    """Classify gateway errors without publishing the upstream response."""
    text = message.casefold()
    if "blocked user" in text or "user is blocked" in text:
        return "账号被服务商限制，请检查账号状态"
    if "not subscribe" in text or "未订阅" in text:
        return "未订阅该产品"
    if "月额度耗尽" in text:
        return "月额度耗尽，等待重置"
    if "日额度耗尽" in text:
        return "当日额度耗尽，等待重置"
    if re.search(
        r"(?:exceeded|exhausted|reached) (?:your |the )?(?:monthly |daily )?quota"
        r"|quota (?:has been |is )?(?:exceeded|exhausted|reached)",
        text,
    ):
        if "monthly" in text:
            return "月额度耗尽，等待重置"
        if "daily" in text:
            return "当日额度耗尽，等待重置"
        return "套餐额度耗尽，等待重置"
    if "rate limit" in text or "too many requests" in text or "限流" in text:
        return "请求限流，稍后重试"
    if status == 429:
        return "请求受限，未确认额度耗尽，请检查限速和配额"
    if status == 401 or any(
        term in text for term in ("invalid key", "invalid api key", "unauthorized", "鉴权")
    ):
        return "认证失败，请检查 Key"
    if status == 403 or "forbidden" in text or "权限" in text or "无权" in text:
        return "无接口权限，请检查订阅和套餐"
    return "调用受限，请核对该产品的 Key、权限和额度"


def _validate_payload(
    provider: _Provider, payload: Any, *, article_detail: bool = False
) -> None:
    if not isinstance(payload, dict):
        return
    if (
        article_detail
        and provider.name == "wechat-data"
        and _business_code(payload) == 1004
        and any(
            term in _error_message(payload)
            for term in (
                "此内容因违规无法查看",
                "该内容因违规无法查看",
                "此内容已被发布者删除",
                "该内容已被发布者删除",
            )
        )
    ):
        raise RapidAPIArticleUnavailable(
            f"{provider.label} 业务错误 1004: {_error_message(payload)}"
        )
    if provider.name == "justone":
        code = _business_code(payload)
        if code == 0:
            return
        message = _error_message(payload)
        if code == 301:
            raise RapidAPINetworkError(f"业务错误 {code}: {message}")
        if code in RAPIDAPI_KEY_ERRORS:
            raise RapidAPIKeyError(f"业务码 {code}，{RAPIDAPI_KEY_ERRORS[code]}")
        raise RapidAPIError(f"业务错误 {code}: {message}")

    success = _direct_value(payload, ("ok", "success"))
    code_value = _direct_value(payload, ("code", "status_code"))
    message = _error_message(payload)
    if provider.name == "sian" and (
        payload.get("sample") is True or "example only" in message.casefold()
    ):
        raise RapidAPIKeyError("当前订阅只返回示例数据")
    if _is_key_error(message):
        raise RapidAPIKeyError(_key_failure_reason(message))
    if success is False or str(success).strip().lower() == "false":
        raise RapidAPIError(message)
    if code_value is not None:
        normalized_code = str(code_value).strip().lower()
        has_data = _direct_value(payload, ("data", "result", "results")) is not None
        if normalized_code not in {"0", "200", "ok", "success"} and not has_data:
            raise RapidAPIError(f"业务错误 {code_value}: {message}")


def _https_url(value: Any) -> str:
    url = _text(value)
    if url.startswith("http://"):
        return "https://" + url.removeprefix("http://")
    if url.startswith("//"):
        return "https:" + url
    return url


def _stable_article_id(url: str, item: dict[str, Any]) -> str:
    parsed = urlsplit(url)
    query = parse_qs(parsed.query)
    message_id = _text(query.get("mid", [""])[0] or item.get("appmsgid"))
    position = _text(query.get("idx", [""])[0] or item.get("position") or "1")
    if message_id:
        account_id = _text(query.get("__biz", [""])[0])
        account_basis = account_id or parsed.path
        account_hash = hashlib.sha256(account_basis.encode("utf-8")).hexdigest()[:8]
        return f"wx-{account_hash}-{message_id}-{position or '1'}"
    return "wx-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]


def _canonical_article_url(value: Any) -> str:
    url = html_module.unescape(_https_url(value))
    parsed = urlsplit(url)
    if parsed.netloc.lower() != "mp.weixin.qq.com":
        return url
    allowed = {"__biz", "mid", "idx", "sn"}
    query = [
        (key, item)
        for key, values in parse_qs(parsed.query).items()
        if key in allowed
        for item in values
    ]
    if parsed.path.rstrip("/") == "/s" and query:
        return urlunsplit(("https", "mp.weixin.qq.com", "/s", urlencode(query), ""))
    return urlunsplit(("https", "mp.weixin.qq.com", parsed.path, "", ""))


def _deep_article_url(value: Any) -> str:
    for item in _recursive_dicts(value):
        url = _canonical_article_url(_direct_value(item, URL_FIELDS))
        parsed = urlsplit(url)
        if parsed.netloc.lower() == "mp.weixin.qq.com" and parsed.path.startswith("/s"):
            return url
    return ""


def _extract_history_page(payload: Any) -> HistoryPage:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise RapidAPIError("历史文章响应缺少 data 对象")

    data = payload["data"]
    message_list = data.get("MsgList")
    messages = message_list.get("Msg", []) if isinstance(message_list, dict) else []
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, list):
        raise RapidAPIError("历史文章响应缺少 MsgList.Msg 数组")

    rows: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        base_info = message.get("BaseInfo")
        app_message = message.get("AppMsg")
        if not isinstance(base_info, dict) or not isinstance(app_message, dict):
            continue
        published = base_info.get("DateTime")
        details = app_message.get("DetailInfo", [])
        if isinstance(details, dict):
            details = [details]
        if not isinstance(details, list):
            continue
        for position, detail in enumerate(details, start=1):
            if not isinstance(detail, dict):
                continue
            raw_url = detail.get("ContentUrl")
            url = _canonical_article_url(raw_url)
            if not url or published is None:
                continue
            identity = {
                "appmsgid": base_info.get("MsgId"),
                "position": detail.get("ItemIndex") or position,
            }
            rows.append(
                {
                    "id": _stable_article_id(url, identity),
                    "title": _text(detail.get("Title")),
                    "url": url,
                    "downloadUrl": html_module.unescape(_https_url(raw_url)),
                    "coverUrl": _https_url(detail.get("CoverImgUrl")),
                    "publishTime": published,
                }
            )

    paging_info = data.get("PagingInfo")
    if not isinstance(paging_info, dict) and isinstance(message_list, dict):
        paging_info = message_list.get("PagingInfo")
    if not isinstance(paging_info, dict):
        paging_info = {}
    next_offset = _text(paging_info.get("Offset"))
    is_end = _text(paging_info.get("IsEnd") or "0").lower() in {"1", "true"}
    return HistoryPage(rows=rows, next_offset=next_offset, is_end=is_end)


def _paid_history_page(
    data: Any, ghid: str, biz: str, offset: str, source: _PaidSource
) -> HistoryPage:
    """GetOneAPI raw messages and JustOneAPI V1 share this WeChat structure."""
    if not isinstance(data, dict) or data.get("biz_username") != ghid:
        raise RapidAPIError("返回的公众号原始 ID 不符")
    messages = data.get("articles")
    if not isinstance(messages, list) or (not messages and not offset):
        raise RapidAPIError("未返回有效的文章列表")

    rows = []
    for message in messages:
        if not isinstance(message, dict):
            raise RapidAPIError("文章记录格式错误")
        base = message.get("baseInfo")
        app = message.get("appMsg")
        published = base.get("dateTime") if isinstance(base, dict) else None
        details = app.get("detailInfo") if isinstance(app, dict) else None
        if not isinstance(details, list) or not details:
            raise RapidAPIError("文章分组缺少详情")
        for item in details:
            if not isinstance(item, dict):
                raise RapidAPIError("文章详情格式错误")
            # GetOneAPI's base time can precede publication by several minutes.
            sent = item.get("sendTime")
            times = (sent, published) if source.prefer_send_time else (published, sent)
            timestamp = next(
                (t for t in times if re.fullmatch(r"[1-9]\d{9}", _text(t))), None
            )
            if timestamp is None:
                raise RapidAPIError("缺少有效发布时间")
            # Keep the signed WeChat URL in memory only. Published URLs and
            # retry records use the stable four-parameter article identity.
            download_url = html_module.unescape(_https_url(item.get("contentUrl")))
            parsed = urlsplit(download_url)
            query = parse_qs(parsed.query)
            if (
                parsed.scheme != "https"
                or parsed.netloc.lower() != "mp.weixin.qq.com"
                or parsed.path != "/s"
                or query.get("__biz") != [biz]
                or any(len(query.get(key, [])) != 1 for key in ("mid", "idx", "sn"))
                or not query["mid"][0].isdigit()
                or not query["idx"][0].isdigit()
            ):
                raise RapidAPIError("文章链接无效或与目标公众号不符")
            url = _canonical_article_url(download_url)
            rows.append(
                {
                    "id": _stable_article_id(url, {}),
                    "title": _text(item.get("title")),
                    "url": url,
                    "downloadUrl": download_url,
                    "coverUrl": _https_url(item.get("coverImgUrl")),
                    "publishTime": timestamp,
                }
            )

    cursor = _text(data.get("next_offset"))
    end = _boolean_value(data.get("is_end"))
    if (end is False and not cursor) or (cursor and cursor == offset):
        raise RapidAPIError("分页游标缺失或重复")
    return HistoryPage(
        rows=rows,
        next_offset=source.cursor_prefix + cursor if cursor and not end else "",
        is_end=end is True or not cursor,
    )


def _article_rows(payload: Any) -> list[dict[str, Any]]:
    rows_by_url: dict[str, dict[str, Any]] = {}

    def visit(value: Any, context: dict[str, Any]) -> None:
        if isinstance(value, list):
            for child in value:
                visit(child, context)
            return
        if not isinstance(value, dict):
            return

        next_context = dict(context)
        for context_name, fields in (
            ("title", TITLE_FIELDS),
            ("cover", COVER_FIELDS),
            ("published", PUBLISHED_FIELDS),
            ("appmsgid", ARTICLE_ID_FIELDS),
            ("position", POSITION_FIELDS),
        ):
            candidate = _direct_value(value, fields)
            if candidate is not None and _text(candidate):
                next_context[context_name] = candidate

        direct_url = _direct_value(value, URL_FIELDS)
        url = _canonical_article_url(direct_url)
        parsed = urlsplit(url)
        published = next_context.get("published")
        if (
            parsed.netloc.lower() == "mp.weixin.qq.com"
            and parsed.path.startswith("/s")
            and published is not None
        ):
            identity = {
                "appmsgid": next_context.get("appmsgid"),
                "position": next_context.get("position"),
            }
            rows_by_url[url] = {
                "id": _stable_article_id(url, identity),
                "title": _text(next_context.get("title")),
                "url": url,
                "downloadUrl": html_module.unescape(_https_url(direct_url)),
                "coverUrl": _https_url(next_context.get("cover")),
                "publishTime": published,
            }

        for child in value.values():
            visit(child, next_context)

    visit(payload, {})
    return list(rows_by_url.values())


def _boolean_value(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    normalized = _text(value).lower()
    if normalized in {"1", "true", "yes"}:
        return True
    if normalized in {"0", "false", "no"}:
        return False
    return None


def _reported_row_count(payload: Any) -> int:
    for item in _recursive_dicts(payload):
        count = _direct_value(item, ("count", "total", "total_count"))
        try:
            if count is not None and int(count) > 0:
                return int(count)
        except (TypeError, ValueError):
            pass
        rows = _direct_value(item, ("list", "articles", "items", "rows"))
        if isinstance(rows, list) and rows:
            return len(rows)
    return 0


def _extract_generic_history_page(
    payload: Any,
    provider: _Provider,
    current_cursor: str,
) -> HistoryPage:
    rows = _article_rows(payload)
    reported_row_count = _reported_row_count(payload)
    if not rows and reported_row_count:
        raise RapidAPIError(
            f"{provider.label} 返回了 {reported_row_count} 条记录，但未能解析文章字段"
        )
    end_value = _boolean_value(_deep_value(payload, ("is_end", "isend", "end")))
    has_more = _boolean_value(
        _deep_value(payload, ("has_more", "hasmore", "more"))
    )

    if provider.name == "wechat-data":
        next_cursor = _text(
            _deep_value(
                payload,
                ("next_cursor", "nextcursor", "next_buffer", "buffer", "cursor"),
            )
        )
        if next_cursor == current_cursor:
            next_cursor = ""
        is_end = end_value is True or has_more is False or not next_cursor
        return HistoryPage(rows=rows, next_offset=next_cursor, is_end=is_end)

    current_page = int(current_cursor or "1")
    is_end = end_value is True or has_more is False or not rows
    next_page = "" if is_end else str(current_page + 1)
    return HistoryPage(rows=rows, next_offset=next_page, is_end=is_end)


def _detail_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise RapidAPIError("文章详情响应不是 JSON 对象")
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        raise RapidAPIError("文章详情缺少 data 对象")
    return data


def _extract_detail(data: dict[str, Any]) -> dict[str, Any]:
    detail = {
        "title": _text(data.get("title")),
        "sourceName": _text(data.get("nickname")),
        "sourceUrl": _canonical_article_url(data.get("article_url") or data.get("url")),
        "description": _text(data.get("desc")),
        "coverUrl": _https_url(data.get("cover_url")),
        "html": _text(data.get("html")),
    }
    missing = [key for key in ("title", "sourceName", "html") if not detail[key]]
    if missing:
        raise RapidAPIError("文章详情缺少必要字段: " + ", ".join(missing))
    return detail


def _extract_generic_detail(
    payload: Any,
    article_url: str,
    provider: _Provider,
    expected_source_name: str = "",
) -> dict[str, Any]:
    best_item: Optional[dict[str, Any]] = None
    best_html = ""
    best_score = -1
    for item in _recursive_dicts(payload):
        html_value = _text(_direct_value(item, HTML_FIELDS))
        if not html_value:
            continue
        score = len(html_value)
        if _text(_direct_value(item, TITLE_FIELDS)):
            score += 10_000
        if _text(_direct_value(item, SOURCE_NAME_FIELDS)):
            score += 10_000
        if score > best_score:
            best_item = item
            best_html = html_value
            best_score = score

    if best_item is None:
        raise RapidAPIError(f"{provider.label} 文章详情缺少正文 HTML")

    title = _text(_direct_value(best_item, TITLE_FIELDS)) or _text(
        _deep_value(payload, TITLE_FIELDS)
    )
    source_name = (
        _text(_direct_value(best_item, SOURCE_NAME_FIELDS))
        or _text(_deep_value(payload, SOURCE_NAME_FIELDS))
        or expected_source_name.strip()
    )
    if "<" not in best_html and ">" not in best_html:
        best_html = f"<p>{html_module.escape(best_html)}</p>"
    if "js_content" not in best_html and "rich_media_content" not in best_html:
        best_html = f'<div id="js_content">{best_html}</div>'
    source_url = _canonical_article_url(_direct_value(best_item, URL_FIELDS))
    parsed_source_url = urlsplit(source_url)
    if not (
        parsed_source_url.netloc.lower() == "mp.weixin.qq.com"
        and parsed_source_url.path.startswith("/s")
    ):
        source_url = _deep_article_url(payload) or article_url

    detail = {
        "title": title,
        "sourceName": source_name,
        "sourceUrl": _canonical_article_url(source_url),
        "description": _text(_direct_value(best_item, DESCRIPTION_FIELDS))
        or _text(_deep_value(payload, DESCRIPTION_FIELDS)),
        "coverUrl": _https_url(
            _direct_value(best_item, COVER_FIELDS)
            or _deep_value(payload, COVER_FIELDS)
        ),
        "html": best_html,
    }
    missing = [key for key in ("title", "sourceName", "html") if not detail[key]]
    if missing:
        raise RapidAPIError(
            f"{provider.label} 文章详情缺少必要字段: " + ", ".join(missing)
        )
    return detail


def _extract_original_id(payload: Any) -> str:
    candidates = {
        value
        for item in _recursive_dicts(payload)
        for value in _account_identifiers(item)
        if value.startswith("gh_")
    }
    return candidates.pop() if len(candidates) == 1 else ""


def _account_identifiers(item: dict[str, Any]) -> Iterable[str]:
    for field in ACCOUNT_ID_FIELDS:
        value = _text(_direct_value(item, (field,)))
        if WECHAT_ID_RE.fullmatch(value):
            yield value


def _normalized_name(value: Any) -> str:
    plain = re.sub(r"<[^>]*>", "", html_module.unescape(_text(value)))
    return "".join(plain.split()).casefold()


def _extract_account_id(payload: Any, reference: AccountReference) -> str:
    by_biz: set[str] = set()
    by_name: set[str] = set()
    name = _normalized_name(reference.name)
    for item in _recursive_dicts(payload):
        identifier = next(_account_identifiers(item), "")
        if not identifier:
            continue
        biz = _text(_direct_value(item, ("biz",)))
        if reference.biz and biz:
            if biz == reference.biz:
                by_biz.add(identifier)
            continue
        if name and any(
            _normalized_name(_direct_value(item, (field,))) == name
            for field in SOURCE_NAME_FIELDS + TITLE_FIELDS + ("wechat_name",)
        ):
            by_name.add(identifier)
    matches = by_biz or by_name
    return matches.pop() if len(matches) == 1 else ""


def _check_history_page(
    page: HistoryPage, reference: AccountReference, cursor: str
) -> bool:
    """Reject conflicting accounts and report whether the page proves ownership."""
    if not cursor and not page.rows:
        raise RapidAPIError("最新文章列表为空")
    verified = False
    for row in page.rows:
        url = row["url"]
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() != "mp.weixin.qq.com"
            or not (parsed.path == "/s" or parsed.path.startswith("/s/"))
        ):
            raise RapidAPIError("文章列表含非微信原文链接")
        identities = parse_qs(parsed.query).get("__biz", [])
        if reference.biz and identities:
            if set(identities) != {reference.biz}:
                raise RapidAPIError("文章链接的 __biz 与目标公众号不一致")
            verified = True
        if url.rstrip("/") in reference.known_urls:
            verified = True
    return verified


def _encode_cursor(provider_name: str, cursor: str) -> str:
    return f"{CURSOR_PREFIX}{provider_name}:{cursor}" if cursor else ""


def _decode_cursor(cursor: str) -> tuple[Optional[str], str]:
    value = cursor.strip()
    if not value:
        return None, ""
    if not value.startswith(CURSOR_PREFIX):
        return "justone", value
    provider_name, separator, provider_cursor = value.removeprefix(
        CURSOR_PREFIX
    ).partition(":")
    if not separator or provider_name not in PROVIDER_BY_NAME:
        raise RapidAPIError("RapidAPI 列表游标格式无效")
    return provider_name, provider_cursor


class RapidAPIClient:
    def __init__(
        self,
        key_pool: APIKeyPool,
        timeout_seconds: int = 120,
        api_url: str = DEFAULT_API_URL,
        *,
        apify_token: str = "",
        apify_tokens: tuple[str, ...] = (),
        getone_key: str = "",
        justone_token: str = "",
    ) -> None:
        self._keys = key_pool.keys
        self._apify = ApifyHistory(apify_tokens or apify_token)
        self._getone = _PaidSource(
            label="GetOneAPI V2",
            secret_name="GETONEAPI_KEY",
            credential=getone_key,
            cursor_prefix=GETONE_CURSOR_PREFIX,
            success_code=200,
            price_fen=GETONE_V2_PRICE_FEN,
            errors=GETONE_ERRORS,
            pause_codes=frozenset({301, 302, 401, 403, 404, 429}),
            prefer_send_time=True,
        )
        self._justone = _PaidSource(
            label="JustOneAPI V1",
            secret_name="JUSTONEAPI_TOKEN",
            credential=justone_token,
            cursor_prefix=JUSTONE_CURSOR_PREFIX,
            success_code=0,
            price_fen=JUSTONE_V1_PRICE_FEN,
            errors=JUSTONE_ERRORS,
            pause_codes=frozenset({100, 101, 302, 303, 600, 601, 602}),
        )
        self._paid_sources = (self._getone, self._justone)
        self.deferred_accounts: list[str] = []
        self._free_pages: Counter[str] = Counter()
        # Track free product/key failures separately from direct account balances.
        self._key_failures: dict[str, Counter[str]] = {}
        self._timeout_seconds = timeout_seconds
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Accept": "application/json",
                "User-Agent": "Gator-Investment-Research/rapidapi-sync",
            }
        )
        self._providers = tuple(
            _Provider(provider.name, provider.label, provider.host, api_url.rstrip("/"))
            if provider.name == "justone"
            else provider
            for provider in PROVIDERS
        )
        ordinal = date.today().toordinal()
        self._key_cursor = {
            provider.name: (ordinal + position) % len(self._keys)
            for position, provider in enumerate(self._providers)
        }
        self._provider_cursor = {
            "history": ordinal % len(self._providers),
            "detail": (ordinal + 1) % len(self._providers),
        }
        self._blocked_keys = {provider.name: set() for provider in self._providers}
        self._exhausted_v2: set[int] = set()
        self._verified_ids: dict[str, dict[str, str]] = {}
        self._active_ids: dict[tuple[str, str], str] = {}
        self._v2_lookup: dict[str, dict[str, str]] = {}
        self.diagnostics: set[str] = set()

    def restore_ids(self, biz: str, saved: Any) -> None:
        if not biz or not isinstance(saved, dict) or saved.get("biz") != biz:
            return
        for provider in ("wechat-data", "sian"):
            value = _text(saved.get(provider))
            if WECHAT_ID_RE.fullmatch(value) and (
                provider == "sian" or value.startswith("gh_")
            ):
                self._verified_ids.setdefault(biz, {})[provider] = value

    def verified_ids(self, biz: str) -> dict[str, str]:
        ids = self._verified_ids.get(biz)
        return {"biz": biz, **ids} if ids else {}

    @property
    def key_count(self) -> int:
        return len(self._keys)

    @property
    def provider_count(self) -> int:
        return len(self._providers)

    def api_report(self) -> list[str]:
        """Only counts and locally generated labels go to the Actions report."""
        free = f"RapidAPI 免费来源共取得 {sum(self._free_pages.values())} 页有效列表"
        if self._free_pages:
            free += "（" + "，".join(
                f"{product} {count} 页" for product, count in self._free_pages.items()
            ) + "）"
        lines = [free, *(self._apify.report or ["Apify 未调用"])]
        lines.extend(source.report() for source in self._paid_sources)
        if self.deferred_accounts:
            lines.append(
                f"免费列表不可用，等待下一轮检查（本轮不付费） {'、'.join(self.deferred_accounts)}"
            )
        for product, reasons in sorted(self._key_failures.items()):
            details = "；".join(
                f"{reason}（{count} 个 Key）" for reason, count in reasons.items()
            )
            lines.append(f"RapidAPI 免费来源 · {product} · {details}")
        return lines

    def _key_order(self, provider: _Provider) -> list[int]:
        start = self._key_cursor[provider.name]
        blocked = self._blocked_keys[provider.name]
        return [
            (start + offset) % self.key_count
            for offset in range(self.key_count)
            if (start + offset) % self.key_count not in blocked
        ]

    def _capability_providers(self, capability: str) -> tuple[_Provider, ...]:
        providers = self._providers
        if capability == "detail":
            # SIAN's detail endpoint can flatten WeChat's DOM and move images
            # into unrelated paragraphs. Keep it for article discovery only.
            providers = tuple(
                provider
                for provider in providers
                if provider.name in DETAIL_PROVIDER_NAMES
            )
        return providers

    def _provider_order(self, capability: str) -> list[_Provider]:
        providers = self._capability_providers(capability)
        start = self._provider_cursor[capability] % len(providers)
        return [
            providers[(start + offset) % len(providers)]
            for offset in range(len(providers))
        ]

    def _request_json(
        self,
        provider: _Provider,
        key_index: int,
        method: str,
        path: str,
        params: dict[str, Any],
        body_mode: str = "query",
    ) -> Any:
        request_arguments: dict[str, Any]
        if body_mode == "form":
            request_arguments = {"data": params}
            content_type = "application/x-www-form-urlencoded"
        elif body_mode == "json":
            request_arguments = {"json": params}
            content_type = "application/json"
        else:
            request_arguments = {"params": params}
            content_type = "application/json"

        try:
            response = self._session.request(
                method,
                f"{provider.base_url}{path}",
                **request_arguments,
                headers={
                    "Content-Type": content_type,
                    "x-rapidapi-host": provider.host,
                    "x-rapidapi-key": self._keys[key_index],
                },
                timeout=self._timeout_seconds,
            )
        except requests.Timeout as error:
            raise RapidAPINetworkError(f"{provider.label} 请求超时") from error
        except requests.RequestException as error:
            raise RapidAPINetworkError(
                f"{provider.label} 网络请求失败: {type(error).__name__}"
            ) from error

        quota_headers = [
            f"{name.removeprefix('x-ratelimit-')}={value}"
            for name, value in sorted(
                (header.lower(), header_value)
                for header, header_value in response.headers.items()
                if header.lower().startswith("x-ratelimit-")
                and (
                    header.lower().endswith("-limit")
                    or header.lower().endswith("-remaining")
                )
            )
        ]
        if quota_headers:
            endpoint = path.rsplit("/", 1)[-1]
            print(
                f"RapidAPI {provider.label}/{endpoint} 配额（Key {key_index + 1}/"
                f"{self.key_count}）：{', '.join(quota_headers)}"
            )

        response_text = (response.text or "").strip()
        # RapidAPI routes can differ by subscription version. A missing
        # endpoint for one SIAN key must not skip the remaining free keys.
        if provider.name == "sian" and response.status_code == 404:
            if f"Endpoint '{path}' does not exist" in response_text:
                raise RapidAPIKeyError("当前订阅版本缺少该接口")
        if response.status_code in {401, 403, 429}:
            status = response.status_code
            if status == 429:
                # Subscription quota is separate from the short rate window.
                def exhausted(bucket: str) -> bool:
                    raw = response.headers.get(f"x-ratelimit-{bucket}-remaining", "").strip()
                    return bool(re.fullmatch(r"-?\d+", raw)) and int(raw) <= 0

                if exhausted("requests"):
                    raise RapidAPIKeyError("HTTP 429，套餐请求额度耗尽，等待重置")
                if path == HISTORY_PATH and exhausted("pro"):
                    raise HistoryQuotaError("HTTP 429，V2 Pro 额度耗尽，等待重置")
            reason = _key_failure_reason(response_text, status)
            raise RapidAPIKeyError(f"HTTP {status}，{reason}")
        if 500 <= response.status_code < 600:
            raise RapidAPINetworkError(
                f"{provider.label} 返回 HTTP {response.status_code}"
            )
        if response.status_code != 200:
            raise RapidAPIError(f"{provider.label} 返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as error:
            raise RapidAPIError(f"{provider.label} 返回了无效 JSON") from error

        _validate_payload(
            provider, payload, article_detail=path == WECHAT_DATA_DETAIL_PATH
        )
        return payload

    def _with_key_failover(
        self,
        provider: _Provider,
        request: Callable[[int], ResponseValue],
        *,
        history_v2: bool = False,
    ) -> ResponseValue:
        key_order = self._key_order(provider)
        if history_v2:
            key_order = [key for key in key_order if key not in self._exhausted_v2]
        if not key_order:
            raise RapidAPIProviderUnavailable(
                f"{provider.label} 本轮没有可用 Key，见前面的 Key 记录"
            )

        last_error: Optional[RapidAPIKeyError] = None
        for key_index in key_order:
            try:
                result = request(key_index)
            except RapidAPIKeyError as error:
                last_error = error
                counts = self._key_failures.setdefault(provider.label, Counter())
                counts[str(error)] += 1
                if isinstance(error, HistoryQuotaError):
                    self._exhausted_v2.add(key_index)
                    print(f"RapidAPI {provider.label} Key {key_index + 1} 仅跳过 V2（{error}）")
                    continue
                self._blocked_keys[provider.name].add(key_index)
                print(
                    f"RapidAPI {provider.label} 的 Key {key_index + 1}/"
                    f"{self.key_count} 不可用（{error}），仅在该产品中跳过"
                )
                continue
            self._key_cursor[provider.name] = (key_index + 1) % self.key_count
            return result

        raise RapidAPIProviderUnavailable(
            f"{provider.label} 本轮没有可用 Key，详见免费来源汇总"
        ) from last_error

    def _with_provider_failover(
        self,
        capability: str,
        request: Callable[[_Provider], ResponseValue],
        provider_name: Optional[str] = None,
    ) -> tuple[_Provider, ResponseValue]:
        providers = self._provider_order(capability)
        if provider_name is not None:
            providers = [
                provider
                for provider in self._providers
                if provider.name == provider_name
            ]
        errors: list[str] = []
        unavailable_error: Optional[RapidAPIArticleUnavailable] = None
        for provider in providers:
            try:
                result = request(provider)
            except RapidAPIError as error:
                errors.append(f"{provider.label}: {error}")
                if capability == "history":
                    if isinstance(error, RapidAPINetworkError):
                        self.diagnostics.add(f"RapidAPI {provider.label} 网络或上游采集失败，稍后重试")
                    elif not isinstance(error, RapidAPIProviderUnavailable):
                        self.diagnostics.add(f"RapidAPI {provider.label} 列表不可用，请检查账号和返回格式")
                if isinstance(error, RapidAPIArticleUnavailable):
                    unavailable_error = error
                if provider_name is None:
                    print(f"RapidAPI {provider.label} 暂不可用（{error}），切换产品")
                continue

            if provider_name is None:
                active_providers = self._capability_providers(capability)
                provider_index = next(
                    index
                    for index, item in enumerate(active_providers)
                    if item.name == provider.name
                )
                self._provider_cursor[capability] = (
                    provider_index + 1
                ) % len(active_providers)
            return provider, result

        detail = "；".join(errors) if errors else "没有可用产品"
        if capability == "detail" and unavailable_error is not None:
            # A different provider may still have an archive, so only classify
            # removal after every trusted detail provider has failed.
            raise RapidAPIArticleUnavailable(
                str(unavailable_error)
            ) from unavailable_error
        scope = "列表" if capability == "history" else "正文"
        raise RapidAPIError(f"RapidAPI {scope}请求失败：{detail}")

    def _remember_original(self, biz: str, identifier: str) -> None:
        if biz and identifier.startswith("gh_") and WECHAT_ID_RE.fullmatch(identifier):
            self._verified_ids.setdefault(biz, {})["wechat-data"] = identifier

    def _v4_data(self, provider: _Provider, url: str, biz: str) -> dict[str, Any]:
        payload = self._with_key_failover(
            provider,
            lambda key: self._request_json(
                provider, key, "GET", DETAIL_PATH, {"articleUrl": url}
            ),
        )
        data = _detail_data(payload)
        if biz and _text(data.get("biz")):
            if _text(data.get("biz")) != biz:
                raise RapidAPIError("V4 文章资料与目标公众号 biz 不一致")
            self._remember_original(biz, _text(data.get("gh_id")))
        return data

    def _account_candidates(
        self, provider: _Provider, reference: AccountReference
    ) -> Iterable[str]:
        """Resolve lazily so a usable known ID costs only the list request."""
        saved = self._verified_ids.get(reference.biz, {})
        original = saved.get("wechat-data", "")
        if provider.name == "wechat-data":
            yield reference.wechat_data_wxid
            yield original
            if reference.biz:
                payload = self._with_key_failover(
                    provider,
                    lambda key: self._request_json(
                        provider, key, "POST", WECHAT_DATA_INFO_PATH,
                        {"biz": reference.biz}, body_mode="json",
                    ),
                )
                yield _extract_original_id(payload)
            return

        yield reference.wechat_id
        yield saved.get("sian", "")
        yield reference.wechat_data_wxid
        yield original
        if reference.name:
            try:
                payload = self._with_key_failover(
                    provider,
                    lambda key: self._request_json(
                        provider, key, "GET", SIAN_ACCOUNT_SEARCH_PATH,
                        {
                            "keyword": reference.name,
                            "searchType": "accounts",
                            "sortType": "_0",
                            "page": 1,
                        },
                    ),
                )
            except RapidAPIProviderUnavailable:
                raise
            except RapidAPIError as error:
                self.diagnostics.add("SIAN 账号搜索请求失败")
                print(f"SIAN 账号搜索失败（{error}）")
            else:
                identifier = _extract_account_id(payload, reference)
                if identifier:
                    yield identifier
                else:
                    self.diagnostics.add("SIAN 搜索未能唯一匹配公众号")

        if reference.recent_urls and not (original or reference.wechat_data_wxid):
            # V4 uses ordinary quota even when the V2 Pro bucket is empty.
            v4 = next(item for item in self._providers if item.name == "justone")
            for url in reference.recent_urls:
                try:
                    self._v4_data(v4, url, reference.biz)
                except (RapidAPIProviderUnavailable, RapidAPINetworkError) as error:
                    print(f"V4 账号资料暂不可用（{error}）")
                    break
                except RapidAPIError as error:
                    print(f"V4 无法从该篇归档核实公众号（{error}）")
                    continue
                identifier = self._verified_ids.get(reference.biz, {}).get(
                    "wechat-data", ""
                )
                if identifier:
                    yield identifier
                    break
            if not self._verified_ids.get(reference.biz, {}).get("wechat-data"):
                self.diagnostics.add("V4 未能从文章核实原始 ID")

        # SIAN article metadata may supply an alias when gh_* is unsupported.
        # Its HTML is never used for archival.
        for url in reference.recent_urls:
            try:
                payload = self._with_key_failover(
                    provider,
                    lambda key: self._request_json(
                        provider, key, "GET", SIAN_DETAIL_PATH, {"articleUrl": url}
                    ),
                )
            except (RapidAPIProviderUnavailable, RapidAPINetworkError):
                raise
            except RapidAPIError as error:
                print(f"SIAN 无法从该篇归档核实公众号（{error}）")
                continue
            yield _extract_account_id(payload, reference)

    def _fetch_v2_history(
        self, provider: _Provider, reference: AccountReference, cursor: str
    ) -> HistoryPage:
        # V2 accepts exactly one of ghid and url. Only the offset selects a page.
        # Explicit backfills retain their original seed and opaque cursor.
        cache_key = reference.biz or reference.article_url
        lookups: list[dict[str, str]] = []
        if reference.history_v2:
            lookups.append({"url": reference.article_url})
        elif cursor:
            lookups.append(self._v2_lookup.get(cache_key, {"url": reference.article_url}))
        else:
            saved = self._verified_ids.get(reference.biz, {})
            ghid = saved.get("wechat-data") or reference.wechat_data_wxid
            if reference.biz and ghid.startswith("gh_") and WECHAT_ID_RE.fullmatch(ghid):
                lookups.append({"ghid": ghid})
            urls = reference.recent_urls or (reference.article_url,)
            lookups.extend({"url": url} for url in urls)

        for lookup in lookups:
            try:
                payload = self._with_key_failover(
                    provider,
                    lambda key: self._request_json(
                        provider, key, "POST", HISTORY_PATH,
                        {**lookup, "offset": cursor},
                        body_mode="form",
                    ),
                    history_v2=True,
                )
                page = _extract_history_page(payload)
                verified = _check_history_page(page, reference, cursor)
                if "ghid" in lookup and not cursor and not verified:
                    raise RapidAPIError("V2 原始 ID 返回的列表缺少账号归属证据")
            except (RapidAPIProviderUnavailable, RapidAPINetworkError):
                raise
            except RapidAPIError as error:
                if lookup == lookups[-1]:
                    raise
                print(f"V2 账号列表异常（{error}），换用同一公众号的文章链接")
                continue
            self._v2_lookup[cache_key] = lookup
            info = payload["data"].get("AccountInfo")
            if verified and isinstance(info, dict):
                self._remember_original(reference.biz, _text(info.get("UserName")))
            return page
        raise RapidAPIError("V2 缺少公众号文章链接")

    def _fetch_history_from_provider(
        self,
        provider: _Provider,
        reference: AccountReference,
        cursor: str,
    ) -> HistoryPage:
        if provider.name == "justone":
            return self._fetch_v2_history(provider, reference, cursor)

        cache_key = (provider.name, reference.biz or reference.name)
        candidates: Iterable[str]
        if cursor:
            # Never change identity or product halfway through a pagination chain.
            candidates = (self._active_ids.get(cache_key, ""),)
        else:
            candidates = self._account_candidates(provider, reference)
        attempted: set[str] = set()
        for identifier in candidates:
            if not identifier or identifier in attempted:
                continue
            attempted.add(identifier)
            try:
                page = self._fetch_posts(provider, identifier, cursor)
                verified = _check_history_page(page, reference, cursor)
                if not cursor and reference.biz and not verified:
                    raise RapidAPIError("列表缺少可核对的 __biz 或已归档原文链接")
            except (RapidAPIProviderUnavailable, RapidAPINetworkError):
                raise
            except RapidAPIError as error:
                if cursor:
                    raise
                self.diagnostics.add(f"{provider.label} 账号列表异常，已尝试重新识别")
                print(f"{provider.label} 账号列表无效（{error}），尝试重新识别")
                continue
            self._active_ids[cache_key] = identifier
            if reference.biz and verified:
                if provider.name == "sian":
                    self._verified_ids.setdefault(reference.biz, {})["sian"] = identifier
                self._remember_original(reference.biz, identifier)
            return page

        self.diagnostics.add(f"{provider.label} 无法确认公众号标识或列表归属")
        raise RapidAPIError(f"未能为“{reference.name}”取得可核对的文章列表")

    def _fetch_posts(
        self, provider: _Provider, identifier: str, cursor: str
    ) -> HistoryPage:
        if provider.name == "wechat-data":
            payload = self._with_key_failover(
                provider,
                lambda key: self._request_json(
                    provider, key, "POST", WECHAT_DATA_HISTORY_PATH,
                    {"wxid": identifier, "cursor": cursor}, body_mode="json",
                ),
            )
        else:
            payload = self._with_key_failover(
                provider,
                lambda key: self._request_json(
                    provider, key, "GET", SIAN_HISTORY_PATH,
                    {"wxid": identifier, "page": int(cursor or "1")},
                ),
            )
        return _extract_generic_history_page(payload, provider, cursor)

    def _fetch_paid_page(
        self, source: _PaidSource, reference: AccountReference, offset: str
    ) -> HistoryPage:
        if not reference.allow_paid:
            raise PaidLookupDeferred("非本号的付费时段，本轮只处理待重试文章")
        if source.pause:
            raise RapidAPIProviderUnavailable(f"{source.label} 已暂停，{source.pause}")
        if not source.credential:
            reason = f"未配置 {source.secret_name}，请检查仓库 Secret 或本地凭据"
            source.failures.add(reason)
            raise RapidAPIProviderUnavailable(f"{source.label} {reason}")
        saved = self._verified_ids.get(reference.biz, {})
        ghid = saved.get("wechat-data") or reference.wechat_data_wxid
        if not reference.biz or not re.fullmatch(r"gh_[A-Za-z0-9_-]+", ghid):
            reason = "缺少可核对的公众号原始 ID 或 biz，请检查账号配置"
            source.failures.add(reason)
            raise RapidAPIProviderUnavailable(f"{source.label} {reason}")

        print(f"[{reference.name}] 使用 {source.label} 查询一页文章")
        source.calls += 1
        try:
            data = self._request_paid(source, ghid, offset)
            page = _paid_history_page(data, ghid, reference.biz, offset, source)
        except (RapidAPIError, ValueError) as error:
            # URL parsing errors can include untrusted input. Only report local labels.
            reason = str(error) if isinstance(error, RapidAPIError) else "文章链接解析失败"
            source.failures.add(reason)
            raise RapidAPIError(f"{source.label} {reason}") from None
        source.pages += 1
        print(f"[{reference.name}] {source.label} 获取 {len(page.rows)} 篇列表记录")
        return page

    def _request_paid(self, source: _PaidSource, ghid: str, offset: str) -> Any:
        # Scope credentials to one request. No redirects, retries or raw response logs.
        try:
            if source is self._getone:
                response = self._session.post(
                    GETONE_HISTORY_URL,
                    headers={"Authorization": f"Bearer {source.credential}"},
                    json={"username": ghid, "page_size": 10, "offset": offset, "raw": True},
                    allow_redirects=False,
                    timeout=self._timeout_seconds,
                )
            else:
                response = self._session.post(
                    JUSTONE_HISTORY_URL,
                    data={
                        "token": source.credential,
                        "username": ghid,
                        "itemShowType": "ARTICLE",
                        "offset": offset,
                    },
                    allow_redirects=False,
                    timeout=self._timeout_seconds,
                )
        except requests.RequestException as error:
            source.unknown += 1
            raise RapidAPINetworkError(f"请求失败（{type(error).__name__}）") from None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        # Do not interpret false or a fractional code as a billable success.
        raw_code = payload.get("code") if isinstance(payload, dict) else None
        code = int(raw_code) if re.fullmatch(r"[0-9]{1,6}", _text(raw_code)) else None
        # A successful business code can be billed even if validation fails later.
        if code == source.success_code:
            source.successes += 1
        elif code is None:
            source.unknown += 1
        if code in source.errors:
            reason = f"业务码 {code}，{source.errors[code]}"
            if code in source.pause_codes:
                source.pause = reason
            raise RapidAPIError(reason)
        if response.status_code != 200:
            reason = {
                401: f"认证失败，请检查 {source.secret_name}",
                403: "请求被拒绝，请检查接口权限和白名单",
                429: "请求受限，请检查限速和配额",
            }.get(response.status_code, "请检查服务状态")
            raise RapidAPIError(f"HTTP {response.status_code}，{reason}，未确认余额不足")
        if code is None:
            raise RapidAPIError("未返回有效业务码，请检查服务状态")
        if code != source.success_code:
            raise RapidAPIError(f"未知业务码 {code}，请核对接口文档")
        return payload.get("data")

    def fetch_history_page(
        self,
        reference: AccountReference | str,
        offset: str = "",
        preferred_provider: Optional[str] = None,
    ) -> HistoryPage:
        """Fetch one list page while preserving provider-specific cursors."""
        account_reference = (
            reference
            if isinstance(reference, AccountReference)
            else AccountReference(name="", article_url=reference)
        )
        for source in self._paid_sources:
            if offset.startswith(source.cursor_prefix):
                cursor = offset.removeprefix(source.cursor_prefix)
                if preferred_provider or account_reference.history_v2 or not cursor:
                    raise RapidAPIError(f"{source.label} 游标不能用于其他来源")
                # Subsequent pages must stay on the source that issued the cursor.
                return self._fetch_paid_page(source, account_reference, cursor)
        cursor_provider, provider_cursor = _decode_cursor(offset)
        provider_name = preferred_provider or cursor_provider
        try:
            provider, page = self._with_provider_failover(
                "history",
                lambda item: self._fetch_history_from_provider(
                    item, account_reference, provider_cursor
                ),
                provider_name=provider_name,
            )
        except RapidAPIError:
            if provider_name or offset or account_reference.history_v2:
                raise
            print(f"[{account_reference.name}] 三套 RapidAPI 免费来源均未取得有效列表")
        else:
            self._free_pages[provider.label] += 1
            next_offset = page.next_offset
            if preferred_provider is None:
                next_offset = _encode_cursor(provider.name, next_offset)
            return HistoryPage(
                rows=page.rows,
                next_offset=next_offset,
                is_end=page.is_end,
            )

        saved = self._verified_ids.get(account_reference.biz, {})
        ghid = saved.get("wechat-data") or account_reference.wechat_data_wxid
        rows = self._apify.fetch(
            account_reference.name, ghid, account_reference.biz, account_reference.known_urls
        )
        if rows:
            for row in rows:
                row["url"] = _canonical_article_url(row["downloadUrl"])
                row["id"] = _stable_article_id(row["url"], {})
                row["coverUrl"] = _https_url(row["coverUrl"])
            # Apify accepts a window only when it overlaps the local archive.
            return HistoryPage(rows=rows, next_offset="", is_end=True)

        failures = []
        for source in self._paid_sources:
            try:
                return self._fetch_paid_page(source, account_reference, "")
            except PaidLookupDeferred:
                raise
            except RapidAPIError as error:
                print(f"[{account_reference.name}] {error}")
                failures.append(str(error))
        raise RapidAPIError("付费补查失败，" + "。".join(failures))

    def _fetch_detail_from_provider(
        self,
        provider: _Provider,
        article_url: str,
        expected_source_name: str = "",
        biz: str = "",
    ) -> dict[str, Any]:
        if provider.name == "justone":
            return _extract_detail(self._v4_data(provider, article_url, biz))
        if provider.name == "wechat-data":
            return self._with_key_failover(
                provider,
                lambda key_index: _extract_generic_detail(
                    self._request_json(
                        provider,
                        key_index,
                        "POST",
                        WECHAT_DATA_DETAIL_PATH,
                        {"url": article_url},
                        body_mode="json",
                    ),
                    article_url,
                    provider,
                    expected_source_name,
                ),
            )
        raise RapidAPIProviderUnavailable(f"{provider.label} 不能用于正文归档")

    def fetch_article_detail(
        self,
        article_url: str,
        expected_source_name: str = "",
        biz: str = "",
    ) -> dict[str, Any]:
        """Fetch archive-ready HTML from providers that preserve WeChat DOM order."""
        _, detail = self._with_provider_failover(
            "detail",
            lambda provider: self._fetch_detail_from_provider(
                provider,
                article_url,
                expected_source_name,
                biz,
            ),
        )
        return detail
