# 微信公众号同步器

同步器先用三套 RapidAPI 产品查文章列表，全部失败后依次尝试 Apify、GetOneAPI V2 和 JustOneAPI V1。正文优先读取微信原文，受限时再从两套 RapidAPI 详情接口获取 HTML。随后下载封面与正文图片，生成 Astro 使用的 Markdown 内容。

## 当前来源

| slug | 公众号 | 栏目 | 收录范围 |
| --- | --- | --- | --- |
| `huode-xinxicha` | 获得信息差 | 每日信息 | 自 `2026-06-15` 起 |
| `like-a-gator` | 像鳄鱼一样思考 | 每日复盘 | `2023-07-22` 至今，V2 历史补录已完成 |

非敏感配置位于 `accounts.json`。每天从公众号的最新列表中发现新文章，按列表中的各篇原文地址下载。账号归属通过 `biz` 核对，无需每天更新配置中的文章链接。

## Key 池

本地追加 Key：

```bash
python -m wechat_sync.rapidapi_secrets --add
```

重复执行可建立 Key 池。文件保存于被 Git 忽略的 `data/wechat/rapidapi-keys.json`。上传 GitHub：

```bash
python -m wechat_sync.rapidapi_secrets \
  --upload \
  --repo Ronchy2000/Gator-Investment-Research
```

生成的 Repository Secret 名称固定为 `RAPIDAPI_KEYS`，值为 JSON 字符串数组。也可通过 `--copy` 复制后在 GitHub 网页手动配置。

多个 Key 必须合并在这一个 Secret 中，不要创建 `RAPIDAPI_KEY_1`、`RAPIDAPI_KEY_2` 等独立名称。截至 `2026-08-11` 当前生产池包含 15 个 Key；同步器支持任意非空数量并自动去重。Key 不要求订阅完全相同的产品，运行时会自动识别每个“Key × 产品”组合是否可用。

## API 使用说明

日常增量会轮询三套产品，成功后下一次请求从下一套产品开始，以利用彼此独立的套餐额度。正文优先使用微信原文，仅在原文受限时轮询前两套详情产品：

| 产品 | 文章列表 | 正文详情 | 账号标识 |
| --- | --- | --- | --- |
| [Weixin/Wechat Official Accounts Platform](https://rapidapi.com/dataapiman/api/weixin-wechat-official-accounts-platform) | `POST /api/weixin/get-account-history-articles/v2` | `GET /api/weixin/get-article-detail/v4` | 优先使用原始 ID，也支持该账号的公开文章链接 |
| [WeChat Data](https://rapidapi.com/masxcn/api/wechat-data) | `POST /weixin/getps` | `POST /weixin/artinfo` | 优先使用已知原始 ID，必要时通过 `/weixin/getinfo` 解析 `biz` |
| [WeChat Official Accounts Data API](https://rapidapi.com/venturessian/api/wechat-Wei-Xin-Gong-Zhong-Hao-official-accounts-data-api) | `GET /wechat-accounts/user-posts` | 仅提取账号元数据，禁用正文归档 | 微信号、已核实标识、账号搜索、文章元数据 |

### Apify

通过 `APIFY_TOKENS` 或本地 `data/wechat/apify-tokens.json` 配置 JSON 字符串数组，兼容原有的 `APIFY_TOKEN` 和 `data/wechat/apify-token`。仅在启动前读取用量返回 HTTP 401 或 403 时，才依次尝试备用 Key。

只对 RapidAPI 首屏失败的公众号依次查询 ToolzerHub、AgentFlow、SocialDataX、DataXAPI。每次只传一个已核实的 `gh_` ID，核对文章链接的 `__biz`、`mid`、`idx`、`sn` 和临时签名 `chksm`。签名只用于当次下载，微信原文可提供更准确的发文时间。

供应商返回最近若干条，列表需覆盖至少一条本地已知记录。没有重叠、缺少可核实的归档或供应商试用受限时，继续尝试其他来源。Apify 不处理历史断点。详见[用量限制与配置](../AUTOMATION.md#apify)。

### 付费列表

免费首屏都失败后，先用 `GETONEAPI_KEY` 请求 [GetOneAPI V2](https://doc.getoneapi.com/473206277e0) 原始列表。未配置、请求失败或列表校验失败时，再用 `JUSTONEAPI_TOKEN` 请求 [JustOneAPI V1](https://docs.justoneapi.com/en/api/wechat-official-accounts/account-historical-articles-v1)。有效列表中没有新文章也会停止切换。

定时运行时，早间仅允许「获得信息差」付费，下午仅允许「像鳄鱼一样思考」付费。另一账号仍查询免费来源并重试已有文章。手动运行默认允许两个账号分别兜底。配置与预算见[自动化说明](../AUTOMATION.md#付费列表)。

返回的 `biz_username` 必须与已知 `gh_` 原始 ID 一致，文章链接的 `__biz` 必须与账号配置一致。直连只用于增量列表，翻页时传回原样的 `next_offset`，受 `--max-pages` 限制。

下载微信原文时使用列表给出的完整链接。归档和重试队列只保留稳定的原文地址，临时链接参数不写入索引。GetOneAPI 原始列表优先取 `sendTime` 作为实际发文时间。翻页沿用返回游标的服务，防止跨平台错页。

Actions 摘要分别列出各平台的调用结果和预估费用。[GetOneAPI](https://doc.getoneapi.com/7319273m0) 的余额不足和 Key 额度不足分别为 `301`、`302`。[JustOneAPI](https://docs.justoneapi.com/zh/usage) 的余额不足和令牌上限分别为 `601`、`602`。这些错误只暂停本轮对应平台的请求。

### 账号识别与缓存

配置中的 `wechat_id` 供 SIAN 使用，`wechat_data_wxid` 是以 `gh_` 开头的公众号原始 ID。SIAN 优先使用配置的微信号和上次成功的标识，再尝试原始 ID。失效时重新搜索，按 `biz` 或去掉高亮标签和空白后的名称唯一匹配。同名结果有歧义时不取第一条。

日常同步优先使用公众号原始 ID 调用 [V2 列表接口](https://docs.justoneapi.com/zh/api/wechat-official-accounts/account-historical-articles-v2)，传空 `offset` 获取最新列表。若缺少原始 ID 或列表无法核实，则从已归档的 `articles` 中选取最近两条与 `biz` 一致的原文长链接，跳过待下载和下架记录。文章失效时可改用另一条，翻页时沿用首次成功的账号参数。原有 `seed_article_url` 保留给缺少可用归档的账号和显式历史回补，以兼容已有断点。

搜索没有可用结果且缺少原始 ID 时，V4 可通过近期归档文章查询公开资料。只有返回的 `biz` 与配置一致才保存 `gh_id`。若原始 ID 无法查列表，还会尝试从 SIAN 的文章元数据提取微信号。上述请求均按需执行。日常 V2 列表的 `AccountInfo.UserName` 和 V4 详情的 `gh_id` 也能补充原始 ID。

每个账号的 `indexes/<slug>.json` 可包含 `verifiedAccountIds`，按 `biz` 绑定公开标识。首次通过 WeChat Data 或 SIAN 获取列表时，需要文章链接的 `__biz` 或已归档链接佐证。空首页、链接归属冲突会触发重新识别或切换产品。翻页期间固定账号和产品，显式历史回补继续使用原 V2 断点。

每套产品使用自己的 `x-rapidapi-host`，但共用同一个 `RAPIDAPI_KEYS` Key 池。以下是历史回补固定使用的 Official Accounts Platform 请求头：

```text
Host: weixin-wechat-official-accounts-platform.p.rapidapi.com
Headers:
  x-rapidapi-host: weixin-wechat-official-accounts-platform.p.rapidapi.com
  x-rapidapi-key: <你的 RapidAPI Key>
```

不要把真实 Key 写入脚本或命令历史；以下示例从环境变量读取单个 Key，仅用于理解接口。项目正式运行时使用 `RAPIDAPI_KEYS` JSON Key 池和内置故障转移。

### Official Accounts Platform 四个端点

| 名称 | 方法与参数 | 主要返回 | 适用场景 |
| --- | --- | --- | --- |
| Convert article link V1 | `GET /api/weixin/convert-article-link/v1`，查询参数 `link` | 规范化后的完整微信文章链接 | 手里只有短链接或中间链接时转换；不是文章下载接口 |
| Account history V1 | `POST /api/weixin/get-account-history-articles/v1`，查询参数 `url`、`page` | 旧版历史文章列表 | 提供方已标记过期；生产代码不再调用 |
| Account history V2 | `POST /api/weixin/get-account-history-articles/v2`，表单传 `offset` 和 `ghid`、`url` 二者之一 | `MsgList` 和下一页 `PagingInfo.Offset` | 日常增量候选之一，显式历史回补固定使用 |
| Article detail V4 | `GET /api/weixin/get-article-detail/v4`，查询参数 `articleUrl` | 标题、公众号、摘要、封面和完整正文 HTML | 将列表中的每篇文章下载为可归档正文 |

RapidAPI 的旧 V1 以 `url` 和 `page` 查询，已停用。官网直连 V1 使用 `username` 和 `offset`，两者分页参数不同。V2 从空游标读取最新页时负责日常增量，使用持久化游标时负责历史补录。V4 是单篇文章**详情**接口。名称相似的 Convert article link V1 是独立的链接转换工具，仍可使用，但不能列文章或下载正文。

对应的接口提供方说明：

- [文章链接转换 V1](https://docs.justoneapi.com/zh/api/wechat-official-accounts/article-link-conversion-v1)
- [公众号历史文章 V1（已弃用）](https://docs.justoneapi.com/zh/api/wechat-official-accounts/account-historical-articles-v1-deprecated)
- [公众号历史文章 V2](https://docs.justoneapi.com/zh/api/wechat-official-accounts/account-historical-articles-v2)
- [文章详情 V4](https://docs.justoneapi.com/zh/api/wechat-official-accounts/article-details-v4)

### 独立调用示例

```python
import os

import requests

host = "weixin-wechat-official-accounts-platform.p.rapidapi.com"
base_url = f"https://{host}"
article_url = "https://mp.weixin.qq.com/s/example"
headers = {
    "Accept": "application/json",
    "x-rapidapi-host": host,
    "x-rapidapi-key": os.environ["RAPIDAPI_KEY"],
}

# 可选：把短链接转换为完整链接。
converted = requests.get(
    f"{base_url}/api/weixin/convert-article-link/v1",
    headers=headers,
    params={"link": article_url},
    timeout=120,
)
converted.raise_for_status()

# 日常增量直接从 V2 最新页开始。
history = requests.post(
    f"{base_url}/api/weixin/get-account-history-articles/v2",
    headers={**headers, "Content-Type": "application/x-www-form-urlencoded"},
    data={"url": article_url, "offset": ""},
    timeout=120,
)
history.raise_for_status()

# 以列表中第一篇文章为例。实际同步器会遍历各组消息并跳过已归档文章。
messages = history.json()["data"]["MsgList"]["Msg"]
latest_url = messages[0]["AppMsg"]["DetailInfo"][0]["ContentUrl"]
detail = requests.get(
    f"{base_url}/api/weixin/get-article-detail/v4",
    headers=headers,
    params={"articleUrl": latest_url},
    timeout=120,
)
detail.raise_for_status()
```

实际使用应同时检查 HTTP 状态、JSON 的业务状态和返回结构，不能把 HTTP 200 直接视为成功。日常分页游标会编码产品名，避免把一种产品的 cursor/page/offset 误传给另一种产品；显式 `--history-v2` 回补仍固定使用 V2 原始 offset。本项目已经封装这些校验、产品切换、Key 切换、断点保存、去重、正文下载和图片本地化逻辑。

## 增量同步

常规本地运行：

```bash
python -m wechat_sync.sync --max-pages 1 --delay 3
```

仅同步指定公众号：

```bash
python -m wechat_sync.sync \
  --account like-a-gator \
  --max-pages 1 \
  --delay 3
```

同步器执行以下步骤：

1. 轮询三套 RapidAPI 产品获取最新文章页，均失败时尝试 Apify，最后按时段补查付费列表。
2. 使用文章 ID、规范化链接和“标题 + 发布日期”与现有索引去重。
3. 新文章加入 `pendingArticles`，下载失败时保留到下一次。
4. 优先按微信原始 DOM 归档；原文受限时轮询两套可信详情接口，再从微信 CDN 下载封面和正文图片。
5. 正文与媒体全部成功后写入 `src/content/articles` 和 `public/article-assets`。
6. 每完成一篇即原子更新 `indexes/<slug>.json`。

若 WeChat Data 详情接口返回业务码 `1004`，并明确提示内容违规或被发布者删除，同步器仍先尝试其他可信详情产品；都无法恢复时，将文章元数据、原因及时间保存至 `unavailableArticles`，停止自动重试，不计入成功归档或任务失败。临时故障仍保留在 `pendingArticles` 并触发失败告警。即使本次没有新增文章，Action 也会提交变化的索引状态。

RapidAPI 返回完整长链接，而旧数据大量使用微信短链接，因此“标题 + 发布日期”去重是数据源迁移期间避免重复文章的必要保护。

## 历史补录

完整历史使用 V2 游标接口。V2 要把上一页返回的 `PagingInfo.Offset` 作为下一次请求的 `offset` 表单字段：

```bash
python -m wechat_sync.sync \
  --account like-a-gator \
  --history-v2 \
  --max-pages 8 \
  --delay 3
```

每页通常有 10 组群发消息。V2 在 RapidAPI 免费套餐中同时消耗普通月额度和独立的 Pro 月额度；实测每个 Key 的 Pro 月额度为 10 次，因此应分批执行。同步器把不透明游标保存在对应索引的 `backfillOffset` 中，下次从断点继续；`backfillNextPage` 仅用于显示进度。

GitHub Action 的 cron 为 `23:30 UTC` 和 `03:17 UTC`，两次都从空游标轮询三套产品。两个公众号每天检查两次，30 天共需 120 次成功的首页请求，另计账号解析、故障切换和正文请求。只有使用 V2 获取列表时才消耗该产品的 Pro 额度。显式 `--history-v2` 只用于本地历史回补。

每批结束后检查状态：

```bash
jq '{
  articleCount: (.articles | length),
  pendingCount: ((.pendingArticles // []) | length),
  backfillComplete,
  backfillNextPage,
  backfillOffset
}' wechat_sync/indexes/like-a-gator.json
```

继续重复同一条 `--history-v2` 命令，直到同时满足：

1. `backfillComplete` 为 `true`。
2. `backfillOffset` 为空字符串。
3. `pendingCount` 为 `0`。

这三项分别表示 V2 已返回末页、没有未使用的下一页游标、没有待重试文章。还应检查 `unavailableArticles`，其中的下架文章没有归档正文。不要依赖页面显示的固定文章总数；“像鳄鱼一样思考”原先显示 562 篇，但 V2 到达 `IsEnd` 并清理 7 份旧编码损坏的重复归档后，实际有 581 篇唯一文章。截至 `2026-08-05`，该公众号历史补录已经完成，最早文章为 `2023-07-22`。以后只需让 GitHub Action 通过三套产品完成日常增量与正文下载。

## Key 故障转移

同步器分别轮询产品和 Key，均衡消耗各产品互不相通的月度额度。可用性按“产品 × Key”记录：旧 Key 没订阅某个产品时，只会在该产品中跳过，仍可继续调用它已经订阅的另外两套产品。以下情况会禁用当前运行中的单个组合并尝试该产品的下一个 Key：

- HTTP `401`、`403`、`429`。若 V2 的 `429` 只确认 Pro 额度耗尽，仅暂停该 Key 的 V2，保留 V4。普通请求额度也耗尽时，跳过该产品的当前 Key。
- 业务码 `100`、`302`、`303`、`500`、`600`、`601`、`602`。

HTTP `5xx`、网络超时、连接失败和业务码 `301` 通常是产品或上游故障，与 Key 无关，因此不会把同一失败请求盲目重复到整个 Key 池，而是直接尝试下一套产品。所有已配置的列表来源均失败时报告任务错误。正文在微信原文和两套可信详情产品都失败时，除明确下架的文章外均保留 pending。所有请求都会记录产品、端点、Key 序号及 RapidAPI 返回的额度头，但不会打印 Key 内容。

下架记录参与 ID 和链接去重，避免再次被列表加入重试队列。需要重试时，将记录从 `unavailableArticles` 移回 `pendingArticles`；原始链接、标题、日期和封面均已保留。

HTTP `429` 可能由短时间限流引起。只有额度响应头或服务商明确说明额度用尽时，日志才会记录「额度耗尽」。下次运行会重新尝试各产品和 Key。更多处理方法见[常见故障](../AUTOMATION.md#7-常见故障)。

## 纯图片文章

正文只有图片时仍视为有效文章，但至少要成功解析并保存一张正文图片。正文图片或封面下载失败时，不会把文章写入完成索引；临时目录会被清理，文章留在 pending 队列等待重试。

## 乱码文章修复

旧版直接请求微信页面时，HTTP 编码误判可能把 UTF-8 中文保存为 `Õ`、`Ķ`、`ń`、`µ` 等高密度乱码。当前原文优先流程固定按 UTF-8 解码，不再使用该旧编码判断。若历史索引中同时存在损坏的短链接条目和正常 V2 规范条目，可执行：

```bash
python -m wechat_sync.repair_mojibake \
  --account like-a-gator \
  --delay 2
```

命令会扫描该公众号的全部本地 Markdown，为乱码条目匹配同日且发布时间接近的正常规范条目，再通过微信原文或可信详情产品重新下载正文和图片；只有全部重新下载成功后，才删除损坏的重复 Markdown、资源目录和索引项。无法唯一匹配时会停止，不会猜测删除。发布完整性检查也会阻止高密度乱码文章进入后续构建。

## 手动导入链接

已知原文链接可以绕过列表接口：

```bash
python -m wechat_sync.import_urls \
  --account like-a-gator \
  --url 'https://mp.weixin.qq.com/s/example'
```

链接较多时：

```bash
python -m wechat_sync.import_urls \
  --account like-a-gator \
  --input data/wechat/legacy-urls.md
```

导入器会验证公众号名称，并复用相同的正文和图片完整性规则。

## 添加公众号

准备一篇公开文章链接：

```bash
python -m wechat_sync.initialize \
  --slug example-account \
  --name "公众号名称" \
  --seed-url "https://mp.weixin.qq.com/s/example" \
  --biz "长链接中的__biz" \
  --earliest-date 2026-01-01
```

`biz` 不是密钥，可从该公众号任意完整文章链接的 `__biz` 查询参数取得，供 WeChat Data 自动换取 `gh_*` 原始 ID。若已知第三套产品使用的公众号微信号，可额外传 `--wechat-id`；不填写时同步器会按公众号名称尝试唯一匹配。命令只更新非敏感配置，并在缺少时创建空索引。新增栏目还需要在 `src/lib/articles.ts` 中补充前端定义。

## 输出目录

```text
src/content/articles/       文章 Markdown
public/article-assets/      本地化封面和正文图片
wechat_sync/indexes/        每个公众号的完成与 pending 索引
data/wechat/                被 Git 忽略的本地 Key 和临时输入
```

完整 GitHub Actions 配置与错误处理见 [`../AUTOMATION.md`](../AUTOMATION.md)。微信读书旧实现保存在 `legacy/weread-sync` 分支。
