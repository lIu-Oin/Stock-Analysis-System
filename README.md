# Stock Analysis System

本地 A 股数据查询与研判准备工具。CLI 通过同花顺 SDK 连接公开接口，核心行情保存在 DuckDB，盘后报告按仓库的 V3.0 规范交付。

## Windows 安装

1. 安装 64 位 Python 3.11 或以上版本。
2. 首次双击 `bin/setup.bat`，等待依赖、固定版本 SDK 和本地数据库初始化完成。
3. 需要联网查询时，运行 `bin/SetApiKey.cmd` 配置有效的同花顺 API Key。当前会话也可使用 `HITHINK_FINANCE_API_KEY`。凭据优先级见 [API Key 配置](skill/hithink-finance/references/api-key-onboarding.md)。

从项目根目录运行以下命令。双击 `bin/run.bat` 可以查看帮助。

```powershell
.\bin\run.bat doctor
.\bin\run.bat status
.\bin\run.bat sync 002938.SZ --start 2025-01-02 --end 2025-12-31 --adjust forward
.\bin\run.bat technical-indicators 002938.SZ --start 2025-01-02 --end 2025-12-31 --verify-calendar --latest
.\bin\run.bat prepare-research 002938.SZ --start 2025-01-02 --end 2025-12-31 --sync
```

默认数据库为 `data/market.duckdb`。使用 `--db` 指定其他路径，参数放在子命令之前。同步按指定证券和日期范围获取数据。当前交易日的正式日 K 发布状态未经确认时，日历校验会阻断当日指标计算。

`prepare-research` 核验并冻结个股核心数据，输出输入版本和分模块状态。D 级只用于数据核验。`prepare-sector` 用当前板块成分名单和本地前复权日线比较同一窗口的表现。运行 `prepare-sector --help` 可查看参数。历史区间的板块输出仍使用当前成分名单，不能用于重建历史成分或回测。

证据存储首次使用时会在 DuckDB 中应用事务化的增量迁移。迁移前可指定隔离数据库演练，例如 `--db data/dev_acceptance/sandbox.duckdb`。正式数据库升级前，先关闭写入进程并备份数据库文件。

## 离线测试

```text
python -m pip install -e .
python -m unittest discover -s tests -v
python -m compileall -q src tests
```

测试使用临时 DuckDB。真实历史报告用例需要本地核验材料，缺失时会说明原因并跳过。联网失败时，可使用 `doctor` 区分 SDK、数据库和鉴权问题。客户端专用接口会直接返回权限说明。
