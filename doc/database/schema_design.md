# DuckDB 采集与迁移设计

版本 2 沿用 `market_schema_version`，记录迁移名称和 SQL 校验值。四张基础表及既有研究证据表继续可用。新表职责如下。

| 表 | 职责 |
|---|---|
| `api_sync_runs` | 单股采集任务与执行状态 |
| `api_sync_checkpoints` | 响应页、固定日期切片或财报报告期的状态与原文关联 |
| `api_raw_responses` | 原始信封、脱敏请求、状态码、采集时点和原文 SHA-256 |
| `api_normalized_records` | 按来源、端点、股票、业务键与内容哈希保存规范化版本 |

关闭数据库写入进程后备份文件，在副本上运行迁移。检查版本号、旧表关键查询及数据行数，再重复运行迁移。迁移自身有事务边界。部署失败时保留故障副本，并用已验收的备份恢复。默认生产路径不会由采集命令隐式迁移。

```powershell
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb migrate-db
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb collect-stock 002938.SZ --start 2025-12-01 --end 2025-12-31 --endpoint calendar --endpoint daily --endpoint valuation --endpoint income-statement
.\bin\run.bat --db data/dev_acceptance/persistence-v2.duckdb collected-data valuation 002938.SZ
```

续传使用相同请求参数和 `--resume 任务ID`。成功及明确空页跳过，失败页重新请求。新任务可保留新的原始响应，规范化记录按内容去重。任务状态 `COMPLETE_REQUESTS` 只表示计划请求完成，数据覆盖范围另见 `database_coverage`。日历超出来源窗口时不可判定完整。

通过 `collection-status` 查看原文 ID，通过 `collection-raw` 回读原始信封。日 K 可用 `collected-data daily 002938.SZ --adjust forward --limit 2000` 筛选同一复权口径。新闻按游标和 `--news-pages` 限制取数，达到上限或发现重复游标时任务记为部分完成。

已有 `daily_prices` 与报告用同步入口继续承担常规行情读写。当前采集实现将历史修订放入规范化版本表，正式指标不会自动混用不同任务采集的前复权结果。
