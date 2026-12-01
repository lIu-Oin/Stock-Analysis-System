# Stock Analysis System

本地 A 股数据查询与研判准备工具。CLI 通过同花顺 SDK 连接公开接口，核心行情保存在 DuckDB，盘后报告按仓库的 V3.0 规范交付。

## Windows 安装

1. 安装 64 位 CPython。项目最低版本为 3.11，本轮 Windows 入口在 3.14.6 AMD64 上验证。
2. 首次运行 `bin/setup.bat` 安装依赖与固定版本 SDK，并初始化本地数据库。需要双击后查看结果时，使用 `bin/setup-interactive.bat`。已有本地 Python 项目环境时，可用 `bin/setup.bat --mode offline` 初始化本地库。
3. 需要联网查询时，运行 `bin/SetApiKey.cmd` 配置有效的同花顺 API Key。当前会话也可使用 `HITHINK_FINANCE_API_KEY`。凭据优先级见 [API Key 配置](skill/hithink-finance/references/api-key-onboarding.md)。

从项目根目录运行以下命令。双击 `bin/run-interactive.bat` 可保留帮助窗口。自动化使用 `bin/run.bat`，成功、业务失败和参数错误通常分别返回 0、1、2。

```powershell
.\bin\run.bat doctor
.\bin\run.bat status
.\bin\run.bat sync 002938.SZ --start 2025-01-02 --end 2025-12-31 --adjust forward
.\bin\run.bat technical-indicators 002938.SZ --start 2025-01-02 --end 2025-12-31 --verify-calendar --latest
.\bin\run.bat prepare-research 002938.SZ --start 2025-01-02 --end 2025-12-31 --sync
```

默认数据库为 `data/market.duckdb`。使用 `--db` 指定其他路径，参数放在子命令之前。同步按指定证券和日期范围获取数据。当前交易日的正式日 K 发布状态未经确认时，日历校验会阻断当日指标计算。

`prepare-research` 核验并冻结个股核心数据，输出输入版本和分模块状态。D 级只用于数据核验。`prepare-sector` 用当前板块成分名单和本地前复权日线比较同一窗口的表现。运行 `prepare-sector --help` 可查看参数。历史区间的板块输出仍使用当前成分名单，不能用于重建历史成分或回测。

新库由 `init` 显式初始化至 V5。已有库在升级前应关闭写入进程，确认无 WAL，并备份到独立路径。先在隔离副本演练。执行升级须使用 `migrate-db --allow-existing --backup <独立备份路径>`，程序会比对一致性和摘要。V0 可继续查询旧行情，采集及证据冻结分别需要 V2 和 V1。已处于 V5 时重复执行只回读迁移记录。

`doctor` 和 `status` 只读，`doctor --online` 才探测鉴权。全局选项 `--mode offline|auto|refresh` 和 `--db` 放在子命令之前。优先级为显式 CLI 参数、项目配置、安全默认值。默认项目配置文件为 `stock-analysis.toml`，也可以通过 `--config` 指定。示例内容如下。

```toml
version = 1
database = "data/market.duckdb"
mode = "auto"
```

`offline` 禁止网络调用，依据本地行情、日历和证券信息降级。它仍可按显式命令初始化库或冻结研判证据。`auto` 优先读取本地缓存，`prepare-research --sync` 允许在缓存不足时尝试同步。刷新日 K 时，将全局 `--mode refresh` 放在 `sync` 之前。V2 同花顺库仅采集指定证券、日期窗口及复权口径。显式联网查询及采集命令仍按其参数访问数据源。

```powershell
.in
un.bat --mode offline data query daily 002938.SZ --adjust forward --start 2025-01-02 --end 2025-12-31
.in
un.bat --mode offline data coverage daily 002938.SZ --adjust forward
.in
un.bat --mode offline data freshness quote 002938.SZ
.in
un.bat --mode offline data conflicts daily 002938.SZ --adjust forward
```

日 K 优先读取同来源、同复权的单次采集版本。可通过 `--version` 重读固定任务。需要核验单条记录版本时，`data query --versions` 支持 `latest`、`as_of`、`all_versions` 和 `by_run`。历史可见性查询须提供带时区的 `--as-of`。没有披露或有效时点的财务和快照字段在时点查询中缺失，原始数据仍可用于排查。

`prepare-research` 省略 `--end` 时选择范围内最近有发布证据的有效交易日。指定早于今天的 `--end` 时，默认采用该日北京时间日终。也可用 `--as-of` 指定可见时点。正式数据要求交易日历、证券状态、日 K 发布证据和所需的前复权序列一致性。仅有近一年日历时，五年窗口显示 `SOURCE_LIMITED`。技术数据排查可继续读旧行情，`technical-indicators --formal` 只输出通过门禁的指标。

详见 [数据质量与时点口径](doc/database/data_quality.md) 和 [量化分析与研判证据](doc/database/analysis_metrics.md)。

## 冻结、校验和归档

使用 `workflow start` 创建固定观察时点的正式盘后任务，`workflow packet` 回读 AI 所需证据。由用户或代理按现有 V3.0 模版生成 Markdown 和 JSON 清单，再使用 `workflow validate-report` 检查。归档时明确选择项目或私有范围。已有报告按原文件保留，修订使用独立任务和递增后缀。失败后可回读状态并继续原冻结报告。

完整命令、事实清单和恢复流程见 [正式研判工作流](doc/database/research_workflow.md)。

## 批量研究与运维

配置关注列表后，可使用 `batch --dry-run` 检查任务范围、网络预算和授权。手动运行或由外部调度器调用既有入口，调度默认关闭。使用 `backup-db`、`restore-drill` 和 `disk-space` 做本地运维。默认备份位置为数据库旁的 `backups/`，恢复只写新文件。固定窗口的预案实际价位观察通过 `workflow evaluate-plan` 执行。

见 [运行与恢复手册](doc/database/operations.md) 和 [变更记录](CHANGELOG.md)。

## 离线测试

```text
python -m pip install -e .
python -m unittest discover -s tests -v
python -m compileall -q src tests
```

测试使用临时 DuckDB。真实历史报告用例需要本地核验材料，缺失时会说明原因并跳过。联网失败时，可使用 `doctor --online` 区分 SDK、数据库和鉴权问题。客户端专用接口会直接返回权限说明。
