<p align="center">
  <img src="./public/brand/readme-hero.svg" width="100%" alt="鳄鱼派投资档案：每日信息与市场复盘的长期资料库" />
</p>

<h1 align="center">鳄鱼派投资档案</h1>

<p align="center">
  <strong>每日信息与市场复盘，双刊归档，原文直达。</strong>
  <br />
  让值得保存的内容离开信息流，重新成为可以检索、回看和沉淀的资料。
</p>

<p align="center">
  <a href="https://gator.ronchy2000.top/"><img alt="Website" src="https://img.shields.io/website?url=https%3A%2F%2Fgator.ronchy2000.top%2F&up_message=online&down_message=offline&style=flat-square&label=website&color=16845b" /></a>
  <a href="https://github.com/Ronchy2000/Gator-Investment-Research/actions/workflows/wechat-sync.yml"><img alt="WeChat Article Sync" src="https://github.com/Ronchy2000/Gator-Investment-Research/actions/workflows/wechat-sync.yml/badge.svg?branch=master" /></a>
  <img alt="Astro" src="https://img.shields.io/badge/Astro-7.1-BC52EE?style=flat-square&logo=astro&logoColor=white" />
  <a href="https://pages.edgeone.ai/"><img alt="EdgeOne Pages" src="https://img.shields.io/badge/EdgeOne-Pages-006EFF?style=flat-square" /></a>
  <a href="./LICENSE"><img alt="MIT License" src="https://img.shields.io/badge/license-MIT-111111?style=flat-square" /></a>
</p>

<p align="center">
  <a href="https://gator.ronchy2000.top/"><strong>进入资料库</strong></a>
  ·
  <a href="https://gator.ronchy2000.top/archive/">公众号归档</a>
  ·
  <a href="https://gator.ronchy2000.top/archive/like-a-gator/">每日复盘</a>
  ·
  <a href="https://gator.ronchy2000.top/reports/">历史研报</a>
  ·
  <a href="https://gator.ronchy2000.top/rss.xml">RSS</a>
  ·
  <a href="https://gator0.ronchy2000.top/">旧版站点</a>
</p>

---

## 关于这个项目

市场从不缺信息，缺的是整理、检索与再次阅读。

**鳄鱼派投资档案**是一个面向长期阅读的静态资料库。它把同一创作者运营的两个公众号放在一处：“获得信息差”负责每日信息整理，“像鳄鱼一样思考”负责每日市场复盘；同时保留旧站积累的 **913 篇公开研报**。截至 `2026-08-05` 已归档 **632 篇公众号文章**，正文和图片随站点一同保存，不必在聊天记录、收藏夹和失效链接之间反复寻找。

这不是一个追求无限信息流的平台。它更像一张安静的书桌：把每天值得留下的内容放好，让搜索、回看和独立判断变得简单。

## 内容版图

| 每日信息 | 每日复盘 | 历史研报资料库 |
| --- | --- | --- |
| “获得信息差”筛选公开渠道的市场信息、行业变化与研究线索。 | “像鳄鱼一样思考”记录交易日市场结构、情绪变化与操作思考。 | 收录 913 篇公开研报，覆盖宏观、行业与其他研究主题。 |
| 自 `2026-06-15` 起已归档 51 篇，支持图文与纯图片文章。 | 截至 `2026-08-05` 已归档 581 篇，最早至 `2023-07-22`，历史补录已到达接口末页。 | 支持分类、年份筛选和全文检索，历史内容冻结保存。 |

## 为阅读而做

- **按日归档**：从时间线进入内容，而不是被推荐算法决定下一篇读什么。
- **双刊与研报统一搜索**：每日信息、每日复盘和历史研报可以独立筛选，也可以跨库定位关键词。
- **原文可追溯**：保留微信公众号原文地址和来源信息，不切断内容上下文。
- **图片本地保存**：封面与正文媒体随文章归档，降低远程图片失效对阅读的影响。
- **轻量而完整**：明暗主题、阅读时间、前后文章、图片放大、RSS 与 sitemap 一应俱全。
- **静态优先**：每篇文章构建为真实 HTML，页面打开快，内容不依赖客户端接口临时加载。

## 它如何运转

```text
公众号发文列表与微信原文
        ↓
每日增量归档与媒体本地化
        ↓
GitHub 保存 Markdown、索引与图片
        ↓
Astro 生成静态页面
        ↓
EdgeOne Pages 自动发布
```

网站每天检查两次「获得信息差」和「像鳄鱼一样思考」的更新。先用 RapidAPI 查新文章，查不到有效列表时使用 Apify 的月度额度。仍未查到时，按发文时段依次用 GetOneAPI 和 JustOneAPI 补查。原文下架后，已存档的正文和图片仍会保留。

正文优先从微信原文下载，保留原来的图文顺序。遇到原文访问限制时，再尝试 Official Accounts Platform 或 WeChat Data。封面和正文图片保存完整后，文章才会入库。下载失败的文章会留到下次重试。

## 项目文档

README 只负责介绍项目。实现、部署与运维细节分别放在以下文档中：

| 文档 | 内容 |
| --- | --- |
| [DEVELOPMENT.md](DEVELOPMENT.md) | 本地开发、构建命令、目录结构与分支约定 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 数据流、同步器、内容模型与前端架构 |
| [AUTOMATION.md](AUTOMATION.md) | RapidAPI Key 池、GitHub Secrets、每日 Action、访问统计备份与故障处理 |
| [DEPLOYMENT.md](DEPLOYMENT.md) | EdgeOne Pages、生产分支、自定义域名与部署排查 |
| [wechat_sync/README.md](wechat_sync/README.md) | 微信公众号同步器的参数与行为 |
| [CHANGELOG.md](CHANGELOG.md) | 主要版本与迁移记录 |

## 致谢

公众号下载能力参考并受益于 [x554960766/wechat-mp-tools](https://github.com/x554960766/wechat-mp-tools)，在此向作者 **xuyi** 表示感谢。

本仓库在此基础上实现了面向双公众号的独立增量索引、失败重试、正文与媒体完整性保护、Astro 内容归档及 GitHub Actions 自动发布。具体参考版本、提交与 MIT 许可证全文见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

同时感谢 [Astro](https://astro.build/)、[EdgeOne Pages](https://pages.edgeone.ai/) 与 GitHub Actions 提供的开放工具和基础设施。

## 说明

本站仅用于公开信息整理、学习和阅读，不构成任何投资建议。文章版权归原作者所有；投资有风险，请独立判断并承担相应责任。

项目代码采用 [MIT License](LICENSE)。旧版 Docsify 站点继续以只读形式保存在 [`legacy/docsify-archive`](https://github.com/Ronchy2000/Gator-Investment-Research/tree/legacy/docsify-archive) 分支，并部署于 [gator0.ronchy2000.top](https://gator0.ronchy2000.top/)；微信读书同步实现冻结在 [`legacy/weread-sync`](https://github.com/Ronchy2000/Gator-Investment-Research/tree/legacy/weread-sync) 分支。
