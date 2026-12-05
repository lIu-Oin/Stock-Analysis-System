# Stock Analysis System

面向通用 AI Agent 的 A 股分析项目。打开仓库后，在 Agent 对话中输入股票名称、代码或分析需求即可。Agent 读取 [AGENTS.md](AGENTS.md)，自主执行数据检查、量化计算、综合研判和报告归档。默认流程由当前 Agent 写报告，无需额外配置大模型 API。

## 运行环境

在 Windows 可双击 `bin/setup.bat` 安装依赖、固定版本同花顺 SDK 并初始化新库。`bin/run.bat` 是 CLI 的便捷入口。Windows、Linux 和 macOS 也可在 64 位 Python 3.11 或以上的项目环境中用 `python -m pip install -e .` 安装项目，再以 `python -m stock_analysis` 调用。联网同花顺能力还需同一环境中的固定版本 SDK 和有效的 `HITHINK_FINANCE_API_KEY` 或现有安全凭据。Windows 的 `bin/SetApiKey.cmd` 可用于配置。独立离线安装不需要同花顺凭据。手动准备 SDK 时，按 `src/stock_analysis/_sdk_version.py` 的提交固定源码，将源码放在 `.sdk-source/Financial-API-<SDK_COMMIT>`，在同一 Python 环境中安装其 `python/` 子目录，再运行 `doctor` 检查。

新库可由 `init` 初始化至 V7。V7 在 V6 的量化结果表 `quant_results` 基础上新增独立的正式报告归档表 `formal_report_archives`，保留旧研判记录和历史查询。V6 仍可生成数据包和校验报告，新增正式归档需要 V7。新增盘后研判统一使用临时数据包，项目继续保存原始数据、已核验证据、量化结果和正式报告。升级须先授权、关闭写入、核验无 WAL、备份和隔离演练，再使用 `migrate-db --allow-existing --backup <备份路径>`。严禁将凭据写入项目配置。

## 常用入口

| 场景 | CLI 子命令 |
|---|---|
| Agent 识别证券 | `resolve <名称或代码>` |
| 当前盘后研判 | `analyze <名称或代码>`，默认输出临时数据包，可加 `--packet-out <文件>` |
| 取证、校验与私有归档 | 按[执行工作流](<skill/研判执行工作流.md>)检查取证覆盖、校验报告，并在复核后归档 |
| 查询量化结果 | `quant-results <代码> <日期> [--metric <字段>]` |
| 数据和维护 | `doctor`、`status`、`data query`、`data coverage`、`collect-stock`、`backup-db` |
| 历史研判回读 | `workflow status TASK_ID`、`workflow packet TASK_ID`、`workflow evidence TASK_ID` |

同花顺采集数据成功入库后直接用于分析，无需额外回读比对或人工核验。满足交易日历、收盘时点、来源和口径要求的历史日 K 可直接用于研判，无需逐日手工登记。CLI 输出 UTF-8 JSON。结构化业务失败通常返回退出码 1，参数错误返回 2。查看具体子命令的 `--help` 获取参数。运行、采集、门禁和恢复详见 [执行工作流](skill/研判执行工作流.md)。

## 项目配置

通过项目根目录的 [config.toml](config.toml) 设置运行参数，并按实际授权填写采集端点。未找到 `config.toml` 时自动读取旧文件，两份都没有就使用内置默认值。显式指定 `--config` 时只读取指定文件。显式 CLI 参数覆盖项目配置，项目配置覆盖程序默认值。对持久化授权，兼容的 `STOCK_ANALYSIS_PERSIST_ENDPOINTS` 若存在则整体覆盖 TOML 允许列表，空字符串撤销全部授权。网络模式支持 `offline`、`auto`、`refresh`。默认 `auto` 复用已核验的缓存，`refresh` 模式及显式采集的 `--refresh` 按授权和预算重新请求对应范围。配置中的端点范围与明确授权同时满足才允许默认补采。
