# 运行与恢复手册

## 本地配置与批量

项目根目录的 `stock-analysis.toml` 是本地配置，Git 忽略。配置示例中的证券与日期只用于说明。线上调用仍需端点授权及保存许可。

```toml
version = 1
database = "data/market.duckdb"
mode = "offline"
watchlist = [
  { symbol = "002938.SZ", sector = "886042.TI", benchmark = "000001.SH" },
  "000001.SZ",
]
evaluation_windows = [1, 5, 10, 20]
log_level = "INFO"
log_file = "data/logs/stock-analysis.log"

[schedule]
enabled = false
after = "16:00"
```

```powershell
.\bin\run.bat batch --start 2025-12-01 --end 2025-12-31 --endpoint calendar --endpoint daily --request-budget 30 --dry-run
.\bin\run.bat --mode offline batch --start 2025-12-01 --end 2025-12-31 --as-of '2025-12-31T18:00:00+08:00'
```

关注项按规范化代码去重，板块与基准成对填写。单轮至多 30 项。预演显示共享页面、端点声明及预算上界。显式添加端点再运行时，可以用 `--collection-only` 关闭研判。身份、缓存和访问窗口沿用 S3，批量调用单证券端点与共享市场/指数请求。任何新扩展的市场目录或榜单都需另核验接入策略。单证券失败后重试同一任务时，已完成证券复用已保存的结果。手动批量如需稳定的恢复任务 ID，请使用相同 `--as-of`。

`--scheduled` 供用户自行配置的 Windows 任务计划程序或其他外部工具调用。设置 enabled、证据覆盖当前日期且到达北京时间 after 后才进入；休市、日历未知或正式发布未就绪时返回明确状态。同一数据库以进程锁防重叠。安装与运行不会自动注册后台任务。退出码 0 代表完成或配置禁用、未到时点、休市等可预期跳过，部分失败或交易日未知返回 1，命令参数错误返回 2。

## 固定窗口预案评价

```powershell
.\bin\run.bat --mode offline workflow evaluate-plan <任务ID> --plan-version <原始预案版本> --end 2026-01-30 --as-of '2026-01-30T18:00:00+08:00'
```

从实际冻结后的日期起选取连续可核验的有效交易日。明确停牌日期排除。未知、缺失或待确认日期会截断窗口。跨公司行动且没有证据可换算时，窗口标记 INCOMPARABLE。固定窗口可通过 `evaluation_windows` 配置，样本数随结果输出。观察证据可用 `workflow evidence --kind stock_plan_evaluation --version <版本> --date <评价截止日>` 回读。

预案需在冻结时附客观规则才能进行对应评价。可选 `evaluation_rules.trend=close_vs_initial`、`scenario=close_vs_levels`、`risk=close_below_support`。预测值由可选的 `evaluation_predictions` 保存。趋势使用 up/down/flat；情景用 strong/neutral/weak，以收盘价严格高于压力或低于支撑为强弱；风险用布尔值，任一有效日收盘低于支撑时触发。未记录事前规则或预测值的对应评价返回 UNDEFINED。触及、突破、跌破、反弹和受阻是 OHLC 区间与收盘条件，不能证明同日先后或成交；同时触及的日线标记 UNKNOWN。评价保存于 DuckDB。关联已归档报告时，仅更新跟踪档案，原报告不改写。

## 健康检查、日志与备份

```powershell
.\bin\run.bat --mode offline status
.\bin\run.bat --mode offline doctor
.\bin\run.bat disk-space
.\bin\run.bat backup-db
.\bin\run.bat restore-drill data/backups/<已核验备份>.duckdb --to data/dev_acceptance/restore.duckdb
```

健康检查展示 schema、依赖、端点时效、未完成采集与研判、重复版本和孤立原文计数。最近十条已完成归档抽查实际 Markdown、索引与哈希。默认备份目录为数据库所在目录下的 `backups/`，最近备份摘要从该目录清单读取。明确指定的自定义备份目录不纳入默认监控。日志可选，最多 3 个轮转历史文件，每个约 1 MiB，只记录任务、端点、证券、耗时、状态、尝试次数及脱敏分类。

备份前确保没有外部写入进程。程序同时使用项目写锁和 DuckDB 只读连接，拒绝带 WAL 的运行状态。复制后验证摘要、schema、表计数与日 K 时间边界和业务键，随后保存备份清单。恢复要求核验清单且只发布新文件。若写清单失败，保留已生成但尚未核验完成的文件，并以新路径重试。正式库的覆盖恢复需另有授权。应用不自动删除原文或历史报告，也不自动压缩历史数据库。

## 工程与权限

Windows 和 Ubuntu CI 共用运行依赖约束，以 Python 3.11 为矩阵。执行依赖一致性、缩进扫描、差异空白、全量离线测试及编译检查。Windows 另测启动、离线初始化和失败退出码。真实鉴权只由明确授权的 `doctor --online` 触发，本地验收数据应使用指定隔离数据库。

Windows SDK 下载固定提交 ZIP，检查文件成员、大小、CRC、预期入口和 SHA-256。若有独立可信摘要，通过 `STOCK_ANALYSIS_SDK_SHA256` 做比对。未配置时，仅记录下载文件的实际摘要。许可证与分支保护保持现状。
