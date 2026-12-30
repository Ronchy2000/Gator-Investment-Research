# GitHub Actions 自动同步与统计备份

两个公众号分别查询文章列表，先用 RapidAPI，三套产品都失败后再查 Apify。仍未取得有效列表时，定时任务仅为本轮指定的公众号调用 GetOneAPI V2，最后尝试 JustOneAPI V1。正文从微信原文下载，原文受限时再尝试两套 RapidAPI 详情接口。

## 当前生产基线

- 生产分支：`master`。
- 工作流：`.github/workflows/wechat-sync.yml`。
- 日常列表优先用 RapidAPI，JustOneAPI 直连只作最后兜底。显式历史回补固定使用 RapidAPI Official Accounts Platform V2。
- 公众号：“获得信息差”和“像鳄鱼一样思考”。
- 仓库必须配置 `RAPIDAPI_KEYS`（兼容 `RAPIDAPI_KEY`）。`APIFY_TOKENS`（兼容 `APIFY_TOKEN`）、`GETONEAPI_KEY` 和 `JUSTONEAPI_TOKEN` 分别配置，缺少哪个就跳过哪个。
- 调度：每天配置 `23:30 UTC`、`03:17 UTC`（北京时间次日 `07:30`、当日 `11:17`），用于抵消 GitHub 调度延迟，目标实际启动窗口约为北京时间 `09:00`、`16:15–17:00`；也可手动运行。
- 部署：Action 只提交完整文章；EdgeOne Pages 监听 `master` 并发布 `dist/`。

RapidAPI Key 不属于 EdgeOne 构建环境。EdgeOne 无需、也不应配置任何公众号同步凭据。

## 自动化流程

```text
RAPIDAPI_KEYS
  -> 按日期轮询产品与 Key
  -> 分别查询两个公众号的最新文章页
  -> Key 未订阅当前产品、限流或额度耗尽时仅跳过该组合
  -> 产品上游失败时自动切换另一套产品
  -> 三套列表均失败时，在 Apify 月预算内依次尝试四家供应商
  -> 仍未取得有效列表且本轮允许付费时，用 GETONEAPI_KEY 请求 GetOneAPI V2
  -> 仍未取得有效列表时，用 JUSTONEAPI_TOKEN 请求 JustOneAPI V1
  -> 与已归档文章按 ID、链接及“标题 + 日期”去重
  -> 优先读取微信原文，失败时轮询两套可信正文详情接口
  -> 下载并本地化封面和正文图片
  -> 完整性检查与 Astro 构建
  -> commit 并 push master
  -> EdgeOne Pages 自动部署
```

工作流文件为 `.github/workflows/wechat-sync.yml`，每天使用纯 UTC cron 各触发一次，也支持手动执行。GitHub 定时任务不保证准点：任务的 `createdAt` 与 `startedAt` 基本相同，延迟通常发生在任务创建前，而不是 runner 排队。早间 `23:30 UTC` 近期通常在北京时间 `09:27–09:57` 启动，因此保持不变。下午原 `07:57 UTC` 在 2026-08-29 至 2026-09-01 实际延迟约 `4小时56分–7小时43分`，运行时间落到北京时间 `20:52–23:40`；现提前到 `03:17 UTC`，按近期中位延迟预计约北京时间 `16:46` 启动，通常目标窗口为 `16:15–17:00`。不要增加 `timezone` 字段；调度时间统一按 UTC 计算，避免工作流重新注册后发生 8 小时时区偏移。

## API 职责

下面三套产品共用 `RAPIDAPI_KEYS`。某个公众号的免费列表查询成功后，即使没有新文章，也不再为它调用付费接口。正文和历史回补不会触发直连。

| 产品 | Host | 列表 | 正文 |
| --- | --- | --- | --- |
| Official Accounts Platform | `weixin-wechat-official-accounts-platform.p.rapidapi.com` | 历史文章 V2（offset） | 文章详情 V4 |
| WeChat Data | `wechat-data.p.rapidapi.com` | `/weixin/getps`（cursor） | `/weixin/artinfo` |
| SIAN WeChat Data | `wechat-Wei-Xin-Gong-Zhong-Hao-official-accounts-data-api.p.rapidapi.com` | `/wechat-accounts/user-posts`（page） | 不用于归档；实测会重排正文图片 |

Official Accounts Platform 中几个名称相近的端点用途不同：

| 端点 | 请求 | 用途 | 本项目使用方式 |
| --- | --- | --- | --- |
| `/api/weixin/convert-article-link/v1` | `GET`，查询参数 `link` | 把微信短链接或中间链接转换为完整文章链接 | 可选工具，不负责列出或下载文章 |
| `/api/weixin/get-account-history-articles/v1` | `POST`，查询参数 `url`、`page` | 旧版历史文章列表 | 提供方已明确标记过期，生产代码不再调用 |
| `/api/weixin/get-account-history-articles/v2` | `POST`，表单传 `offset` 和 `ghid`、`url` 二者之一 | 日常优先传公众号原始 ID，首页游标留空 | 日常轮询候选之一，本地历史补录沿用原有链接和游标 |
| `/api/weixin/get-article-detail/v4` | `GET`，查询参数 `articleUrl` | 返回标题、公众号、摘要和完整正文 HTML | 微信原文受限时的可信正文候选之一 |

### Apify

两轮都可以使用 Apify。每次只查 RapidAPI 首屏失败的那个号，供应商依次尝试，拿到可用列表即停止。只取新文章列表，关闭阅读量、全文等附加项。原文和插图通过返回的微信链接直接下载。

同步器按配置顺序使用 Key。启动任务前，若用量接口返回 HTTP 401 或 403，就换下一个 Key 读取用量，日志只标明序号。预算不足、限流或超时都不会触发换 Key。提交任务后，查询进度和读取结果始终使用提交时的 Key。

| 按调用顺序排列 | 每号最多取 | 取满时估算（美元） | 单次上限（美元） |
| --- | ---: | ---: | ---: |
| [ToolzerHub](https://apify.com/toolzerhub/wechat-official-account-articles-scraper) | 3 篇 | 0.01205 | 0.013 |
| [AgentFlow](https://apify.com/agentflow/wechat-mp-scraper) | 5 篇 | 0.02000 | 0.021 |
| [SocialDataX](https://apify.com/socialdatax/socialdatax-wechat-mp-data-api) | 5 篇 | 0.02500 | 0.026 |
| [DataXAPI](https://apify.com/dataxapi/wechat-official-account-articles) | 10 篇 | 0.04005 | 0.041 |

按 2026-12-29 账户价格估算，假设每天两轮、每轮两个号都要查 ToolzerHub 且各取满 3 篇，30 天约用 1.446 美元。其他供应商、其他任务或手动重跑也会占用同一账户的[每月额度](https://apify.com/pricing)。各供应商还可能有单独的免费试用限制。

每次[启动任务](https://docs.apify.com/api/v2/actors-runs-post)前读取[账户用量](https://docs.apify.com/api/v2/users-me-limits-get)，按平台月上限与 5 美元中较小者控制预算。本轮已启动的任务按单次上限预留。查询不到额度或预算不足时跳过，避免盲目消费。任务带 `maxTotalChargeUsd`，超时不重复提交。平台账单可能延迟，其他并行任务也会消费额度，最终以平台结算为准。

列表中的公众号原始 ID 和微信链接必须一致，并且至少有一篇能与本地已知文章匹配。连续多天未同步时，小列表可能没有覆盖旧文章，此时会继续尝试其他来源。不要将 Apify 结果条数视为历史末页。

### 付费列表

[GetOneAPI V2](https://doc.getoneapi.com/473206277e0) 使用 Bearer 密钥，POST JSON 传入 `username`、`offset`、`page_size=10` 和 `raw=true`。取原始数据可以拿到微信原文完整链接和实际发送时间。请求失败、凭据不可用或首屏数据无法通过校验时再尝试 [JustOneAPI V1](https://docs.justoneapi.com/en/api/wechat-official-accounts/account-historical-articles-v1)。后者使用独立的表单令牌。两者都核对公众号原始 ID 和文章的 `__biz`。一旦取得有效列表，即使文章全部入库也停止切换。翻页只用原服务，不跨平台传游标。

两轮都检查两个号的免费来源。工作流按触发规则设置 `WECHAT_PAID_ACCOUNT`，优先查本轮最可能发文的号。即使 GitHub 延迟启动，两个时段也不会重复指定同一个号。

| 触发规则（UTC） | 免费列表失败后允许付费的号 | 2026-10-01 至 12-28 的归档发文时间（北京时间） |
| --- | --- | --- |
| `30 23 * * *` | 获得信息差 | 59 篇，07:37 至 09:44 |
| `17 3 * * *` | 像鳄鱼一样思考 | 58 篇，15:25 至 17:07 |

另一账号的免费查询失败时，日志会标明延后检查，已有待下载文章仍会重试。延后本身不触发失败，也不会关闭旧告警。若任务早于发文或遇到临时加发，可能到下一轮或次日才入库。手动运行和本地默认允许两个号各自兜底，增加 `max_pages` 或重跑会增加费用。调整 cron 时同步更新工作流中的账号映射。

#### 费用估算

按 2026-12-29 的 GetOneAPI 账户实扣和 JustOneAPI 账户价格表估算，费用为 GetOneAPI 成功次数 × 0.15 元 + JustOneAPI 成功次数 × 0.30 元。两家成功码不同，分别是 [GetOneAPI 的 `200`](https://doc.getoneapi.com/7319273m0) 和 [JustOneAPI 的 `0`](https://docs.justoneapi.com/zh/usage)。接口成功但列表校验未通过时仍可能扣款。若此时再用另一家补查，两笔都要计算。超时等未确认费用另列，实际扣款以各平台账单为准。

按 30 天、每天两轮、每轮允许一个号付费查一页计算，下表假设每次补查仅一家计费，不含手动重跑和翻页。

| 60 次允许补查的时段中，免费来源已覆盖 | 需补查 | 全由 GetOneAPI 完成 | 全由 JustOneAPI 完成 |
| --- | --- | --- | --- |
| 60 次 | 0 次 | 0 元 | 0 元 |
| 50 次 | 10 次 | 1.50 元 | 3 元 |
| 20 次 | 40 次 | 6 元 | 12 元 |
| 0 次 | 60 次 | 9 元 | 18 元 |

2026-11-29 至 12-28 的 59 次定时任务共有 118 次账号检查，99 次由免费来源完成。缺口集中在 [12 月 24 日首轮](https://github.com/Ronchy2000/Gator-Investment-Research/actions/runs/51501496079)至 [12 月 28 日第二轮](https://github.com/Ronchy2000/Gator-Investment-Research/actions/runs/52285616703)。按新时段规则回算，这 10 轮最多有 10 次需要付费补查。若均由 GetOneAPI 完成，约需 1.50 元。

12 月 28 日第二轮加载了 22 个 Key。Official Accounts Platform 有 20 个返回 HTTP 401，另 2 个没有剩余 Pro 额度。WeChat Data 有剩余额度的 Key 也返回 HTTP 403。若次月仅两个 Key 能用 V2，每个 Key 有 10 次 Pro 额度，且都用在允许付费的时段，其余免费产品始终不可用，则还有 40 次需要补查。

[V3](https://docs.justoneapi.com/zh/api/wechat-official-accounts/account-historical-articles-v3) 的标价为每次 0.15 元。2026-12-29 两个公众号各有 3 次请求返回业务码 `301`，均未取得真实列表，暂不用于定时同步。

#### 本地与 GitHub 配置

本地先读取环境变量，再读取项目内的凭据文件。文件权限为 `600`，由 Git 忽略。GitHub Actions 只向文章同步步骤提供以下凭据。

Apify 的所有 Key 按优先顺序保存为一个 JSON 字符串数组，重复项只保留第一条。更新时保留仍需使用的 Key，从项目根目录上传整个文件。旧版单 Key 配置 `APIFY_TOKEN` 和 `data/wechat/apify-token` 仍可用。

```bash
gh secret set APIFY_TOKENS --repo Ronchy2000/Gator-Investment-Research < data/wechat/apify-tokens.json
gh secret set GETONEAPI_KEY --repo Ronchy2000/Gator-Investment-Research < data/wechat/getoneapi-key
gh secret set JUSTONEAPI_TOKEN --repo Ronchy2000/Gator-Investment-Research < data/wechat/justoneapi-token
```

删除对应 Secret 可在云端停用该平台。停用 Apify 时需同时移除 `APIFY_TOKENS` 和 `APIFY_TOKEN`。本地则移除相应文件并清除环境变量。不要把付费凭据放入 RapidAPI Key 池。

## 1. 准备 RapidAPI Key

1. 登录 [RapidAPI](https://rapidapi.com/)。
2. 按需要订阅三套产品中的一套或多套；不同 Key 可以拥有不同订阅组合。
3. 在接口页面复制 `X-RapidAPI-Key`。
4. 多个 RapidAPI 账号分别取得 Key；不需要事先记录每个 Key 开通了哪套产品。

各产品的套餐和额度彼此独立，并可能随提供方调整，以 Action 日志中的产品名、响应头及 RapidAPI 页面为准。当前调度为：

```text
23:30 UTC（北京时间次日 07:30）：计划触发，目标实际在北京时间 09:00 左右检查两个公众号
03:17 UTC（北京时间 11:17）：计划触发，目标实际在北京时间 16:15–17:00 再次检查两个公众号
2 个公众号 × 2 次/日 × 30 天 = 约 120 次首页检查（先用免费来源）
2 个公众号 × 每天约 1 篇新文章 × 30 天 = 最多约 60 次详情请求（仅在微信原文受限时由两套可信详情产品承担）
```

可用额度受各套餐的接口权限限制。SIAN 仅返回示例或当前版本缺少对应接口时，同步器会跳过该 Key，继续检查其他订阅。

Key 池只应包含你有权使用的 Key。多个账号共享使用是否符合免费套餐规则，以 RapidAPI 和接口提供方的最新条款为准；若条款不允许通过多账号叠加免费额度，应改用付费套餐或降低执行频率。

## 2. 安全维护本地 Key 池

仓库提供隐藏输入工具。Key 只写入被 Git 忽略的 `data/wechat/rapidapi-keys.json`，文件权限设置为仅当前用户可读写。

每获得一个 Key，执行一次：

```bash
python -m wechat_sync.rapidapi_secrets --add
```

输入不会回显。重复执行可继续追加，重复 Key 会自动忽略。只检查数量：

```bash
python -m wechat_sync.rapidapi_secrets --count
```

移除已经泄露或废弃的 Key：

```bash
python -m wechat_sync.rapidapi_secrets --remove
```

不要把 Key 写进命令行参数、README、Issue、聊天、截图或提交记录。已经公开过的 Key 应在 RapidAPI 的应用 Security 页面创建新 Key，并删除旧 Key。

## 3. 上传 GitHub Repository Secret

推荐使用 GitHub CLI，从标准输入上传，Key 不会出现在命令参数中：

```bash
python -m wechat_sync.rapidapi_secrets \
  --upload \
  --repo Ronchy2000/Gator-Investment-Research
```

如果不使用 GitHub CLI，可复制到剪贴板：

```bash
python -m wechat_sync.rapidapi_secrets --copy
```

然后打开：

```text
GitHub 仓库
-> Settings
-> Secrets and variables
-> Actions
-> New repository secret
```

多个 Key 不要分别创建多个 Secret。名称只填写：

```text
RAPIDAPI_KEYS
```

值是工具生成的 JSON 字符串数组，例如 `[` 开头、`]` 结尾。不要粘贴 `curl` 命令、Markdown 代码块、Secret 名称或说明文字。工作流也兼容单个 `RAPIDAPI_KEY`，但生产环境应使用 `RAPIDAPI_KEYS`；当 Key 池存在时，兼容 Secret 不参与请求。

GitHub 不允许读取已保存 Secret 的值，只能查看名称和更新时间。上传后可确认：

```bash
gh secret list --repo Ronchy2000/Gator-Investment-Research
```

输出中应存在 `RAPIDAPI_KEYS`。如需确认池内数量，应在上传前执行本地 `--count`；GitHub 页面无法反查内容。

旧的 `WEREAD_ACCOUNTS`、`WEREAD_VID`、`WEREAD_TOKEN` 和 `WEREAD_PLATFORM_URL` 不再读取，确认新工作流成功后可以从 Repository Secrets 删除。

## 4. 首次验证

1. 打开 `Actions -> WeChat Article Sync`。
2. 点击 `Run workflow`，分支选择 `master`。
3. `max_pages` 保持 `1`，只检查每个公众号最新一页。
4. 确认 `Check synchronization credentials` 和 `Synchronize articles` 成功。
5. 有新文章时，工作流按北京时间提交 `content: sync N WeChat article(s) (YYYY-MM-DD)`；只有重试队列或下架记录等索引状态发生变化时，执行归档完整性检查并单独提交状态，不运行网站构建。没有任何变化时不创建提交。同步恢复后会关闭已有告警 Issue。

正文详情与媒体下载仍包含纯图片文章保护：文章没有可见文字时，必须成功解析并保存至少一张正文图片，否则保留到下一次同步重试。

## 5. Key 池行为

`RAPIDAPI_KEYS` 支持以下两种格式：

```json
["key-1", "key-2", "key-3"]
```

```json
{"keys":["key-1","key-2","key-3"]}
```

同步器不会输出 Key。产品和 Key 都使用轮询顺序：一次请求成功后，下一次从下一套产品、该产品的下一个 Key 开始。可用性按“产品 × Key”隔离；例如 Key 1 未订阅 WeChat Data，不会影响 Key 1 继续调用另外两套产品。下一次 Action 会重新探测，不需要在仓库中保存订阅矩阵或额度状态。

RapidAPI 负责记录每个账号的实际剩余额度。遇到以下情况会尝试下一个 Key：

- HTTP `401`、`403`：Key 无效、未订阅或无权限。
- HTTP `429`：RapidAPI 套餐额度或速率限制。
- 业务码 `100`、`302`、`303`、`600`、`601`、`602`：鉴权、限流、额度或权限问题。
- 业务码 `500`：提供方定义的可切换错误。

业务码 `300/301`、HTTP `5xx`、网络超时或连接失败属于产品/上游故障，不再对全部 Key 重复同一请求，而是尝试下一套产品。HTTP `429` 是当前“产品 × Key”额度用完或限速后的主要切换信号。

## 6. 历史补录

日常定时任务轮询三套产品检查最新 `1` 页，付费兜底按发文时段分配。增量请求总是从各产品的第一页读取，不会覆盖 V2 历史补录断点。

历史补录必须在本地显式使用 V2：

```bash
python -m wechat_sync.sync \
  --account like-a-gator \
  --history-v2 \
  --max-pages 8 \
  --delay 3
```

V2 以 `PagingInfo.Offset` 游标翻页。同步器将下一页游标保存到 `backfillOffset`，下次从该断点继续；已存在的短链接文章仍会通过“标题 + 发布日期”识别，避免重复归档。

截至 `2026-08-08`，免费套餐响应头显示每个 Key 有 50 次普通月额度，V2 另受每月 10 次的 Pro 子额度限制。日常任务轮询三套免费来源，只有请求 V2 时才使用 Pro 额度。历史补录请按剩余额度分批运行，为日常增量和重试预留容量。

每批执行后可检查断点：

```bash
jq '{
  articleCount: (.articles | length),
  pendingCount: ((.pendingArticles // []) | length),
  backfillComplete,
  backfillNextPage,
  backfillOffset
}' wechat_sync/indexes/like-a-gator.json
```

只有 `backfillComplete` 为 `true`、`backfillOffset` 为空字符串、`pendingCount` 为 `0` 时，才表示列表已到达接口末页且没有待重试文章；还应检查 `unavailableArticles`，其中是已明确下架、未归档正文的文章。不要用公众号页面显示的固定文章总数判断完成：清理 7 份旧编码损坏的重复归档后，本次 V2 末页对应 581 篇唯一文章，仍多于此前显示的 562 篇。截至 `2026-08-05`，“像鳄鱼一样思考”已满足以上三项条件，最早文章为 `2023-07-22`，不需要继续运行 V2；今后的新文章完全交给每天两次的 Action。

## 7. 常见故障

先看 Actions 摘要或失败 Issue 中的「接口调用与处理建议」。免费来源按产品列出有效页数、失败原因和受影响的 Key 数量。两家付费服务分别列出请求次数、业务成功次数、有效页数和估算费用。显示「未调用」时，本轮没有请求该平台。标价调整后更新 `wechat_sync/client.py` 中以分为单位的 `GETONE_V2_PRICE_FEN` 或 `JUSTONE_V1_PRICE_FEN`。

| 日志 | 原因 | 处理 |
| --- | --- | --- |
| 缺少 `RAPIDAPI_KEYS` | Secret 名称错误或尚未上传 | 按第 3 节重新上传 |
| Key 池不是有效 JSON | 网页粘贴内容被修改 | 使用工具重新 `--copy` 或 `--upload` |
| 某产品 HTTP 401/403 | Key 无效或该 Key 未订阅当前产品 | 正常情况下自动跳过该组合；三套都失败再检查订阅 |
| RapidAPI 提示额度耗尽 | 该产品的套餐额度或 V2 Pro 额度已用完 | 等额度重置。仅 Pro 用尽时，V4 仍可尝试 |
| RapidAPI HTTP 429，限流或未确认额度耗尽 | 请求太快，或服务商未说明具体限制 | 等下次运行，必要时查看该产品的额度响应头 |
| 当前订阅只返回示例数据 | SIAN 未返回真实文章 | 检查该 Key 的订阅权限 |
| SIAN 搜索未能唯一匹配公众号 | 缺少明确的账号匹配 | 自动从同一公众号的近期归档核实标识。持续失败时核对 `accounts.json` 的 `biz` 和微信号，无需每天更换文章链接 |
| 列表缺少可核对的链接或归属冲突 | 账号标识失效或服务返回异常 | 检查最近的 `verifiedAccountIds` 与原文链接，保留已有归档，禁止按同名结果强制入库 |
| RapidAPI 旧版列表 V1 的业务码 300 `API INVALID` | 调用了已弃用端点 | RapidAPI 使用 V2，官网直连使用独立的 V1 |
| Apify 月预算不足 | 剩余额度无法覆盖本次上限 | 查看 Apify 月用量，等待重置 |
| Apify 无法确认剩余额度 | 平台、网络或权限问题 | 按日志序号核对 `APIFY_TOKENS` 中的 Key 及读取用量的权限 |
| Apify 空列表或试用限制 | 供应商无数据或试用受限 | 查看对应 Actor 运行记录，系统继续尝试下一家 |
| GetOneAPI 业务码 301 | 账户余额不足 | 给 GetOneAPI 账户充值 |
| GetOneAPI 业务码 302 | 当前 Key 额度不足 | 调整该密钥的额度或更换密钥 |
| GetOneAPI 业务码 401 / 403 | 密钥不可用或账户已停用 | 分别检查 `GETONEAPI_KEY` 和账户状态 |
| GetOneAPI 业务码 0 / 404 / 429 | 请求失败、接口不可用或限速 | 检查接口状态，当前首屏自动改用 JustOneAPI |
| JustOneAPI 付费兜底，业务码 601 | 官网账户余额不足 | 给 JustOneAPI 账户充值 |
| JustOneAPI 付费兜底，业务码 602 | 当前令牌达到消费上限 | 检查令牌预算。充值不会提高令牌上限 |
| JustOneAPI 付费兜底，业务码 100 / 101 / 600 | 令牌失效、白名单限制或接口权限不足 | 分别检查 `JUSTONEAPI_TOKEN`、白名单和接口授权 |
| RapidAPI 免费来源，业务码 601 或 602 | RapidAPI 上游账户或令牌受限 | 检查该产品订阅，无法据此判断 JustOneAPI 官网账户余额 |
| RapidAPI 或 JustOneAPI 业务码 301 | 上游采集失败 | 稍后再试，不能据此判断账户余额 |
| HTTP 5xx / 网络超时 | 服务临时故障，扣款结果可能未知 | 查看对应平台账单，避免立即重复付费请求 |
| 连续多页未遇到已入库文章 | 两次同步之间新增量超过检查范围 | 临时提高 `max_pages`，让 V2 游标继续查到已入库文章 |
| 文章详情缺少必要字段 | 当前详情产品暂未采集到完整 HTML | 自动尝试下一套可信详情产品；都失败则等待重试 |
| WeChat Data 详情业务码 `1004` 且明确提示内容违规或被发布者删除 | 单篇文章已下架 | 仍尝试其他可信详情产品；无法恢复时保留到 `unavailableArticles`，停止自动重试，不计为任务失败 |
| 图片下载失败 | 微信 CDN 资源暂时不可访问 | 文章保留在 pending，下一次重试 |
| 纯图片正文没有图片 | 图片资源暂时不可用 | 文章保留在 pending，下一次重试 |

日志会同时显示产品名、端点、Key 序号和可用额度响应头。出现“仅在该产品中跳过”或“切换产品”后同步成功属于正常故障转移。在所有已配置的列表来源都失败时，或正文在微信原文及两套可信详情产品都失败时，仍会触发失败告警；明确下架的文章单独记录。已成功归档的文章会继续提交，因此“有新文章但 Action 失败”也可能表示另一篇文章或另一个账号尚未同步成功。

2026-11-26 的 [第 271 次运行](https://github.com/Ronchy2000/Gator-Investment-Research/actions/runs/45820675674/job/139911798727#step:6:50) 就属于这种情况：新增 2 篇成功，但《11.17开始绝地反击！》返回 `1004：此内容因违规无法查看`，旧实现每天重试该文章并返回退出码 1。该条记录现已保留原始元数据、下架原因和日志链接，移入 `unavailableArticles`。临时超时、额度不足、详情字段缺失或图片下载失败不会触发下架判定。

如需重新尝试下架文章，将对应记录从 `unavailableArticles` 移回 `pendingArticles`；同步器会在下一次运行时重试。无需删除已归档文章或重置历史游标。

### 公众号值守

[Issue #13](https://github.com/Ronchy2000/Gator-Investment-Research/issues/13) 的 [12 月 24 日下午运行](https://github.com/Ronchy2000/Gator-Investment-Research/actions/runs/51564783382) 中，V2 的 Pro 额度已用完，WeChat Data 没有可用的订阅额度，SIAN 仍有额度但无法唯一匹配两个公众号。以后先看运行摘要中的失败账号、文章失败数和降级原因。

- 列表切换成功后，摘要仍保留降级提示。若连续看到仅剩一个可用来源，提前检查套餐续期、月度配额和[账号识别配置](wechat_sync/README.md#账号识别与缓存)。
- 所有列表来源都失败时，继续处理历史重试队列，保留列表失败状态。已发现的有效账号标识会随索引提交。
- 失败时更新同名机器人 Issue 的正文，保留评论。只有所有账号成功，且本轮需要的完整性检查、构建和推送均成功，才会自动关闭。公开摘要只使用本地诊断文案、账号 slug 和计数，不包含服务响应正文。

## 8. 本地运行

本地运行只需 Python 依赖和本地 Key 池：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-wechat.txt
python -m wechat_sync.rapidapi_secrets --add
python -m wechat_sync.sync --max-pages 1 --delay 3
```

本地 Key 文件、虚拟环境和临时状态均被 Git 忽略。EdgeOne Pages 只构建静态站点，不需要配置任何 RapidAPI Secret。

## 9. 历史实现

微信读书扫码、中转接口和账号池实现冻结在 `legacy/weread-sync` 分支。旧版 Docsify 网站保存在 `legacy/docsify-archive` 分支。生产 `master` 不再依赖这两套历史实现。

## 10. 每日访问统计备份

统计备份独立于公众号同步，由 `.github/workflows/visit-statistics.yml` 运行：

| 项目 | 配置 |
| --- | --- |
| Actions 名称 | `Daily Visit Statistics Backup` |
| 计划时间 | 每天 `15:43 UTC`，即北京时间／台北时间 `23:43`；GitHub 调度可能延迟 |
| 分支 | `master` |
| 统计来源 | 原有 `cdn.busuanzi.cc/api.php`，固定正式站点 `https://gator.ronchy2000.top/` |
| 最新有效计数 | `statistics/visit-statistics.json` |
| 历史与故障记录 | `statistics/visit-history/YYYY-MM.jsonl`，按 UTC+8 月份分文件，每次执行追加一行 |
| 额外备份 | 每次运行上传 artifact，保留 90 天；Git 历史长期保存 |
| 所需凭据 | 工作流自带 `GITHUB_TOKEN`，需要 `contents: write`，无需新增 Secret |

初始记录采用用户在 `2026-11-04` 提供的累计访客 **12778**、累计浏览 **30166**，来源标记 `manual`。每日成功采集后，来源改为 `api`，并更新数字与保存时间。

采集器最多尝试 3 次，每次超时 30 秒。网络错误、超时、HTTP 408/425/429 与 5xx 会重试，两次等待分别约 30、60 秒，附加不足 5 秒的随机延迟；有效 `Retry-After` 要求更长等待时，以该值为准。若服务要求等待超过 120 秒，则停止本轮，留待下次调度，不提前重试。其余 HTTP 错误、无效 JSON、归零与计数倒退立即留档，避免重复发送无效上报。

UV/PV 必须是正安全整数、PV ≥ UV，且两项都不能低于上次有效记录。任何失败都不能覆盖有效计数或刷新其保存时间；`lastCheck` 记录最后采集结果、故障类别、备份年龄、是否已过期和运行链接。历史行额外记录每次请求的 HTTP 状态、耗时、`CF-Ray`、响应服务标识、内容类型及下次重试间隔，便于向服务提供方追查。备份超过 48 小时没有成功刷新时，在 Actions 摘要和警告中明确提示。

页面直接展示构建时保存的数字，再请求实时计数。接口异常或 12 秒内未返回时，页脚会显示“实时统计暂不可用／异常 · 显示 YYYY-MM-DD 保存记录”；超过 48 小时未刷新时附加“已 N 天未更新”，接口恢复后自动切换为实时数字。页面还会请求同站点 `/visit-statistics.json` 刷新备份；该请求也失败时仍保留构建时备份。

查看记录时，先进入 `Actions -> Daily Visit Statistics Backup`，打开运行摘要，其中分别列出远端采集、本地记录、Git 推送与 artifact 上传结果。采集失败但两种保存成功时，明确报告“远端统计采集失败，原有有效计数及故障记录已保存”，工作流仍标红。若采集器崩溃、尚未生成本次记录，artifact 可能只有运行前备份，摘要会区别标注。若 Git 推送失败，可以下载该运行的 `visit-statistics-<run_id>-<run_attempt>` artifact，再与仓库历史对照。Git fetch 和 push 的临时失败均可重试，rebase 冲突则中止并保留 artifact，不进行强制推送。artifact 上传使用 Node.js 24 运行时的 `actions/upload-artifact@v7.0.2`，缺少备份文件时直接报错。

手动采集可在该工作流点击 `Run workflow` 并选择 `master`。本地有 Node.js `>=22.12.0` 时，也可运行 `npm run stats:snapshot`，无需安装依赖；它会请求真实接口并改写统计记录。原接口同时承担访问上报，自动采集也可能计入流量，每天最多发出 3 次请求，不会从计数中人为扣减。

将代码推送到 `master` 后，定时任务和页面回退才会在生产环境生效。若仓库分支保护不允许 `GITHUB_TOKEN` 直接写入，需要按现有仓库规则允许机器人提交，否则以 artifact 保留本次数据；EdgeOne 仍需保持监听 `master` 的自动部署。更换正式域名时，应同时修改 `astro.config.mjs`、`src/lib/visit-statistics.ts` 与统计快照中的 `siteUrl`，避免读取到其他站点的计数。

### 2026-12-12 故障分析与后续建议

[运行 48949068364](https://github.com/Ronchy2000/Gator-Investment-Research/actions/runs/48949068364) 的三次采集均返回 HTTP 522，与 12 月 10 日、11 日历史记录一致。artifact 上传和提交推送均成功，最终红色状态由采集失败触发。最后一次成功采集时间是 `2026-12-09 09:27:02`（UTC+8），有效计数为 UV **22111**、PV **51594**；故障期间没有用异常响应覆盖这份记录。

[Cloudflare 的 522 文档](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-522/) 说明，该错误表示 CDN 联系源站超时。现有证据能定位到统计服务上游不可用，但不能从客户端日志进一步断定服务端是宕机、防火墙限制还是回源配置故障。已收到的 HTTP 522 不能靠增大客户端超时消除。修复后的退避重试用于抵御短时故障；持续故障仍需提供方处理。

后续提升建议：

- 将故障时间、正式域名、接口地址及新记录中的 `CF-Ray` 交给统计服务提供方，优先恢复原服务及其历史数据。若提供方给出备用接口，应先确认它连接同一计数数据库，再接入；不能直接用其他不蒜子服务的独立数字替换累计。
- 若短时不可用经常恰好覆盖每日采集窗口，可增加相隔数小时的恢复采集窗口，并仅在备份过旧时发起请求。当前代码保留每日一次调度，没有增加额外访问上报。
- 若需要发现工作流未触发、而不仅是已运行后的失败，应由独立监控检查 `/visit-statistics.json` 的 `updatedAt`，以超过 48 小时未更新为告警依据，避免只看 Action 是否执行。
- 长期若要求故障期间仍持续计数，需要增加自有统计存储，并保存事件或可恢复的聚合数据。每日快照只能保住已知数字，不能重建原服务宕机时未成功统计的访问，也无法消除第三方源站故障。

本次只读取已有运行日志、仓库记录和服务说明，并审阅代码；遵守仓库政策，未运行测试、采集器试跑、Action 手动重跑或浏览器验证。
