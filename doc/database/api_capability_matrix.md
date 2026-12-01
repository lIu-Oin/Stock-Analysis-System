# A 股 API 能力矩阵

依据仓库固定接口参考。公开是文档可见性。所有路径的真实权限、保存许可与线上合同本轮均为 BLOCKED 或未验证。采集执行仅允许注册的单股及显式关联板块范围。

| 方法与真实路径 | 文档访问 | 查询 | 采集及口径 | 分析 | 固定契约与验收证据 |
|---|---|---|---|---|---|
| `GET /api/a-share-index/baseinfo/new-concepts` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/index/baseinfo-new-concepts.md) |
| `GET /api/a-share-index/capital-flow/intraday` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/index/capital-flow-intraday.md) |
| `GET /api/a-share-index/catalog/ths-index-list` | 公开 | sectors | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/index/a-share-index.md) |
| `GET /api/a-share-index/constituents/ths-stock-list` | 公开 | sector-members | `sector-members`，index；latest；分页 none；键 index/time/member | 待核验 | [固定契约](../../skill/hithink-finance/references/api/index/a-share-index.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share-index/prices/historical` | 公开 | index-daily | `index-daily`，index；five_year_target；分页 none；键 index/date | 待核验 | [固定契约](../../skill/hithink-finance/references/api/index/a-share-index.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share-index/prices/historical-batch` | 公开 | — | 复用 `index-daily`；等价入口不重复落库 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/index/a-share-index.md) |
| `GET /api/a-share-index/prices/snapshot` | 公开 | index-quote | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/index/a-share-index.md) |
| `GET /api/a-share/auction/short-term-benchmark` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/auction.md) |
| `GET /api/a-share/auction/snapshot` | 公开 | auction | `auction`，security；latest；分页 none；键 symbol/time | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/auction.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/calendar/trading-days` | 公开 | — | `calendar`，market；fixed_one_year；分页 none；键 trade_date | 按 S2 质量门禁 | [固定契约](../../skill/hithink-finance/references/api/a-share/calendar-trading-days.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/capital-flow/historical` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/capital-flow.md) |
| `GET /api/a-share/capital-flow/intraday` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/capital-flow.md) |
| `GET /api/a-share/capital-flow/snapshot` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/capital-flow.md) |
| `GET /api/a-share/corporate-actions/adjustment-factors` | 公开 | — | `corporate-actions`，security；five_year_target；分页 none；键 symbol/ex_date | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/corporate-actions-adjustment-factors.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/financials/balance-sheets` | 公开 | balance-sheet | `balance-sheet`，security；five_year_reporting_periods；分页 none；键 symbol/period/report_type | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/financials/balance-sheets-batch` | 公开 | — | 复用 `balance-sheet`；等价入口不重复落库 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md) |
| `GET /api/a-share/financials/cash-flow-statements` | 公开 | cash-flow-statement | `cash-flow-statement`，security；five_year_reporting_periods；分页 none；键 symbol/period/report_type | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/financials/cash-flow-statements-batch` | 公开 | — | 复用 `cash-flow-statement`；等价入口不重复落库 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md) |
| `GET /api/a-share/financials/income-statements` | 公开 | income-statement | `income-statement`，security；five_year_reporting_periods；分页 none；键 symbol/period/report_type | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/financials/income-statements-batch` | 公开 | — | 复用 `income-statement`；等价入口不重复落库 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials.md) |
| `GET /api/a-share/financials/indicators` | 公开 | financial-indicators | `financial-indicators`，security；quarter_by_quarter；分页 none；键 symbol/period/ability/indicator | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/financials-indicators.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/high-frequency/historical` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/high-frequency.md) |
| `GET /api/a-share/high-frequency/intraday` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/high-frequency.md) |
| `GET /api/a-share/ipo/calendar-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/ipo-calendar-list.md) |
| `GET /api/a-share/prices/historical` | 公开 | — | 复用 `daily`；等价入口不重复落库 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/prices.md) |
| `GET /api/a-share/prices/historical-batch` | 公开 | — | `daily`，security；five_year_target；分页 none；键 symbol/date/adjustment | 按 S2 质量门禁 | [固定契约](../../skill/hithink-finance/references/api/a-share/prices.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/prices/snapshot` | 公开 | market-quotes | `quote`，security；latest；分页 none；键 symbol/time | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/prices.md)，采集隔离测试或现有规范化实现 |
| `GET /api/a-share/special-data/abnormal-monitor-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/special-data-abnormal-monitor-list.md) |
| `GET /api/a-share/special-data/anomaly-analysis-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/anomaly-analysis.md) |
| `GET /api/a-share/special-data/anomaly-analysis-stock` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/anomaly-analysis.md) |
| `GET /api/a-share/special-data/auction-opportunity-dates` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/auction-opportunities.md) |
| `GET /api/a-share/special-data/auction-stock-opportunities` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/auction-opportunities.md) |
| `GET /api/a-share/special-data/chip-shape-dates` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/chip-shape.md) |
| `GET /api/a-share/special-data/chip-shape-stocks` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/chip-shape.md) |
| `GET /api/a-share/special-data/dragon-tiger-department-classic-record` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/dragon-tiger-department.md) |
| `GET /api/a-share/special-data/dragon-tiger-department-history` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/dragon-tiger-department.md) |
| `GET /api/a-share/special-data/dragon-tiger-list` | 公开 | dragon-tiger | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/special-data-dragon-tiger-list.md) |
| `GET /api/a-share/special-data/dragon-tiger-stock-institution` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/special-data-dragon-tiger-stock-institution.md) |
| `GET /api/a-share/special-data/hot-stock-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/hot-list-data.md) |
| `GET /api/a-share/special-data/hot-stock-list-history` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/hot-list-data.md) |
| `GET /api/a-share/special-data/hot-stock-rank-trend` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/hot-list-data.md) |
| `GET /api/a-share/special-data/limit-break-pool` | 公开 | limit-break-pool | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/limit-up-data.md) |
| `GET /api/a-share/special-data/limit-down-pool` | 公开 | limit-down-pool | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/limit-up-data.md) |
| `GET /api/a-share/special-data/limit-up-ladder` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/limit-up-data.md) |
| `GET /api/a-share/special-data/limit-up-pool` | 公开 | limit-up-pool | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/limit-up-data.md) |
| `GET /api/a-share/special-data/limit-up-statistics` | 公开 | limit-up-stats | 仅查询；保存许可、边界及唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/special-data-limit-up-statistics.md) |
| `GET /api/a-share/special-data/skyrocket-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/hot-list-data.md) |
| `GET /api/a-share/special-data/turnover-prediction-snapshot` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/a-share/special-data-turnover-prediction-snapshot.md) |
| `GET /api/a-share/valuations/snapshot` | 公开 | valuation | `valuation`，security；latest；分页 none；键 symbol/time | 待核验 | [固定契约](../../skill/hithink-finance/references/api/a-share/valuations-snapshot.md)，采集隔离测试或现有规范化实现 |
| `GET /api/meta/tickers/list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/meta/tickers-list.md) |
| `GET /api/meta/tickers/search` | 公开 | search | 旧证券身份缓存；未接入 RAW 批处理 | 按观察时点 | [固定契约](../../skill/hithink-finance/references/api/meta/tickers-search.md) |
| `GET /api/news/anomaly/analysis` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/anomaly-analysis.md) |
| `GET /api/news/article/detail` | 公开 | news-article | 正文或公告解读需要单独授权，非自动采集任务 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/article-detail.md) |
| `GET /api/news/events/search` | 客户端专用 | 阻断 | 禁止普通 REST 采集 | 不可用 | [固定契约](../../skill/hithink-finance/references/api/news/events-search.md) |
| `GET /api/news/flash/list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/news-flash.md) |
| `GET /api/news/flash/refresh` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/news-flash.md) |
| `GET /api/news/notice/detail` | 公开 | notice-detail | 正文或公告解读需要单独授权，非自动采集任务 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/notice-detail.md) |
| `GET /api/news/stock/timeline-list` | 公开 | stock-news | `stock-news`，security；available_timeline；分页 opaque_cursor；键 symbol/news_id | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/stock-timeline-list.md)，采集隔离测试或现有规范化实现 |
| `GET /api/news/topic/hot-list` | 公开 | — | 未接入；授权、分页、限额与落库唯一键待核验 | 待核验 | [固定契约](../../skill/hithink-finance/references/api/news/topic-hot-list.md) |

## 策略与边界

- 所有自动采集注册项为 GET。价格持久化为 1d、不复权及前复权。上游另支持周/月和后复权，当前只作契约记录，技术周线继续由日线计算。
- 首采默认五年目标。三表用 `--statement-period` 区分年度及季度。财务指标按季度请求，估值和成分为最新快照。
- 目录、全市场榜单、机会筛选、营业部、正文和资讯扩展尚未取得可用保存授权。能力矩阵里的查询功能不表示已验证可持久化。
- 公共日历、同一指数和板块范围可跨目标股共享。快照必须通过实际时点与本地观察时效检查。

S6 批量共用已核验的市场日历和同一指数范围缓存。实际合同验收仍使用显式 `doctor --online` 及已授权的小范围端点，离线 CI 不发真实 API 请求。
