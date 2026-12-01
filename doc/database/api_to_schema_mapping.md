# API 与 DuckDB 字段映射

目前采集范围限定为显式指定的一只 A 股。正文、市场全量榜单和扩展端点需要独立验证账号授权、数据保存许可、唯一键及分页契约。客户端专用与未核验端点留在采集允许列表之外。

| 端点 | 请求范围 | 已映射字段与数据时间 | 业务键及落库 |
|---|---|---|---|
| `calendar` | 官方固定近一年，无参数 | `date_ms` 与 `date` 交叉校验，交易日采用北京时间 | A 股市场与交易日，`trading_calendar` |
| `daily` | 目标股、按自然年切片、日线，`none` 与 `forward` | `date_ms`、OHLC、成交量及成交额，保留来源和复权 | 股票、日期、复权，版本化规范记录 |
| `valuation` | 单股最新快照，无历史分页 | 上游 `timestamp` 可空，保存 PE TTM/MRQ、PB MRQ、PS TTM、PCF TTM | 股票与实际快照时点，`valuation_snapshots` |
| `income-statement`、`balance-sheet`、`cash-flow-statement` | 单股季度报告期区间，省略 `limit` | `period_end_ms` 为期末，`report_date_ms` 为披露日，分别保存。科目保留精度，CNY 元或原文声明单位 | 股票、报表类型、报告期与内容版本，`financial_statements` |
| `financial-indicators` | 单股逐报告期请求 | 展开能力组和指标 ID，保留原始指标字符串或 NULL。接口不提供披露时点 | 股票、报告期、能力、指标 ID |
| `corporate-actions` | 单股公司行动日期区间 | `ex_date_ms`、每股分红、每股送股比例 | 股票与除权除息日。发现同日冲突时保留原文并停止该页规范化 |
| `index-daily` | 显式指定的板块或指数与日期窗口 | OHLC、成交量、成交额和日线时间戳，指数无复权 | 板块或指数、日期与内容版本 |
| `sector-members` | 显式指定的板块或指数 | 观察时间与成分股票代码 | 板块、观察时间、成分股票 |
| `stock-news` | 目标股，从 `first` 按原始游标分页，每次最多 20 页。接口不接受历史日期 | 新闻 ID、标题、来源、发布时间。正文缺失保留原状 | 股票与新闻 ID，真实首屏已回读，续传用离线用例验证 |
| `quote`、`auction` | 目标股最新行情和最终竞价快照 | 实际快照时间、CNY 行情、集合竞价阶段 | 股票、快照时间及内容版本 |

原始信封与 HTTP 状态统一写入 `api_raw_responses`。规范化表保存可筛选的日期、披露时间、复权及币种维度，来源科目明细通过 `fields` 回读。十进制科目以原精度字符串保存，数值计算按各字段确认的精度与单位显式转换。端点依据见 [同花顺接口参考](../../skill/hithink-finance/references/api/README.md)。
