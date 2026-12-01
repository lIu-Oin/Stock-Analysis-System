# DuckDB 采集与迁移设计

版本 2 沿用 `market_schema_version`，记录迁移名称和 SQL 校验值。四张基础表及既有研究证据表继续可用。新表职责如下。

| 表 | 职责 |
|---|---|
| `api_sync_runs` | 单股采集任务与执行状态 |
| `api_sync_checkpoints` | 响应页、固定日期切片或财报报告期的状态与原文关联 |
| `api_raw_responses` | 原始信封、脱敏请求、状态码、采集时点和原文 SHA-256 |
| `api_normalized_records` | 按来源、端点、股票、业务键与内容哈希保存规范化版本 |

关闭数据库写入进程后备份文件，在副本上运行迁移。检查版本号、旧表关键查询及数据行数，再重复运行迁移。迁移自身有事务边界。部署失败时保留故障副本，并用已验收的备份恢复。当前命令均按解析后的数据库路径工作，已有数据库只能显式迁移。新库通过 init 直接初始化至 V5。

```powershell
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb migrate-db --allow-existing --backup data/dev_acceptance/persistence-v2-backup.duckdb
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb collect-stock 002938.SZ --start 2025-12-01 --end 2025-12-31 --endpoint calendar --endpoint daily --endpoint valuation --endpoint income-statement
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb collected-data valuation 002938.SZ
```

续传使用相同请求参数和 `--resume 任务ID`。成功及明确空页跳过，失败页重新请求。新任务可保留新的原始响应，规范化记录按内容去重。任务状态 `COMPLETE_REQUESTS` 只表示计划请求完成，数据覆盖范围另见 `database_coverage`。日历超出来源窗口时不可判定完整。

通过 `collection-status` 查看原文 ID，通过 `collection-raw` 回读原始信封。日 K 可用 `collected-data daily 002938.SZ --adjust forward --limit 2000` 筛选同一复权口径。新闻按游标和 `--news-pages` 限制取数，达到上限或发现重复游标时任务记为部分完成。

日 K 统一查询优先选用同来源、同复权的单次采集观察，并回读相应的规范化行。没有匹配采集观察时可读取旧行情表。旧同步继续兼容旧数据，V2 同花顺库的显式范围刷新写入采集链路。日 K 的独立正式验收使用 V3 覆盖和发布证据；旧库和旧记录仍可用于回读及数据排查。详见 [数据质量与时点口径](data_quality.md)。

## V4 采集任务

V4 新增 `collection_task_definitions` 与 `collection_attempts`。任务定义保存原始日期、证券、端点、复权、报表口径、版本、计划哈希和预算。原文和阶段状态 `RAW_SAVED` 在同一事务提交，恢复时优先规范化原文。复用既有历史请求时记录原验收观察，复用不增加当次观测行数。

```powershell
.\bin\run.bat --mode offline --db data/dev_acceptance/sandbox.duckdb collect-stock 002938.SZ --end 2025-12-31 --endpoint daily --endpoint valuation --request-budget 30 --dry-run
```

实际采集前由操作者依据已核验的使用及保存许可，在本地环境设置 `STOCK_ANALYSIS_PERSIST_ENDPOINTS`，值为获许可的逗号分隔注册端点 ID。权限声明不会被当成线上授权测试。SDK Key 沿用现有凭据来源。预算统计真实 HTTP 尝试（含重试），新闻另有每次 1 至 20 个新增页限制。续传允许修改这两类预算，日期、端点、复权、报表口径和刷新配置保持原样。早于 V4 且无法还原原始窗口的快照、日历和新闻任务应创建新任务，旧原文仍可读。

同任务重复、无记录却返回下一游标及续页被拒均保留停机原因。续页被拒时使用新的任务从首屏重新观察，规范化内容继续去重。新闻无历史日期请求参数，结果覆盖需要另行核验。

不复权优先复用已核验前缀，再请求新增日期尾段。前复权仍按单次完整窗口获取，新的公司行动证据使旧窗口停止复用。按 `--refresh` 可显式刷新所选窗口。日历和相关同一指数可跨证券共享，快照严格按其真实时点和有效期判断。年度三表支持 `--statement-period annual`。

[逐路径能力矩阵](api_capability_matrix.md)

V5 研判任务与归档索引见 [正式研判工作流](research_workflow.md)。

S6 在 V5 上复用证据表保存 watchlist_result 和 stock_plan_evaluation。运维与备份校验见 [运行与恢复手册](operations.md)。
