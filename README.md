# Stock Analysis System

面向通用 AI Agent 的 A 股分析项目。打开仓库后，在 Agent 对话中输入股票名称、代码或分析需求即可。Agent 读取 [AGENTS.md](AGENTS.md)，自主执行数据检查、冻结证据、综合研判和报告归档。默认流程由当前 Agent 写报告，无需额外配置大模型 API。

## 运行环境

在 Windows 可双击 `bin/setup.bat` 安装依赖、固定版本同花顺 SDK 并初始化新库。`bin/run.bat` 是 CLI 的便捷入口。Windows、Linux 和 macOS 也可在 64 位 Python 3.11 或以上的项目环境中用 `python -m pip install -e .` 安装项目，再以 `python -m stock_analysis` 调用。联网同花顺能力还需同一环境中的固定版本 SDK 和有效的 `HITHINK_FINANCE_API_KEY` 或现有安全凭据。Windows 的 `bin/SetApiKey.cmd` 可用于配置。独立离线安装不需要同花顺凭据。手动准备 SDK 时，按 `src/stock_analysis/_sdk_version.py` 的提交固定源码，将源码放在 `.sdk-source/Financial-API-<SDK_COMMIT>`，在同一 Python 环境中安装其 `python/` 子目录，再运行 `doctor` 检查。

新库可由 `init` 初始化至 V5。旧库保留原数据和查询能力，工作流要求 V5。升级须先授权、关闭写入、核验无 WAL、备份和隔离演练，再使用 `migrate-db --allow-existing --backup <备份路径>`。严禁将凭据写入项目配置。

## 常用入口

| 场景 | CLI 子命令 |
|---|---|
| Agent 识别证券 | `resolve <名称或代码>` |
| 默认当前盘后研判证据 | `analyze <名称或代码>`，支持裸六位代码 |
| 固定历史时点或独立冻结 | `workflow start <代码> --start <日期> --end <日期> --as-of <带时区时间>` |
| 回读和恢复 | `workflow status TASK_ID`、`workflow resume TASK_ID`、`workflow packet TASK_ID` |
| 数据和维护 | `doctor`、`status`、`data query`、`data coverage`、`collect-stock`、`collection-status`、`import-quality`、`batch`、`backup-db` |
| 校验和私有归档 | `workflow validate-report TASK_ID --markdown <文件> --manifest <文件>`、`workflow archive TASK_ID --markdown <文件> --manifest <文件>` |
| 可选无人值守自动成稿 | 经授权显式使用 `analyze <代码> --unattended`，目前适配 OpenAI，所需凭据见工作流 |

同花顺采集数据成功入库后直接用于分析，无需额外回读比对或人工核验。满足交易日历、收盘时点、来源和口径要求的历史日 K 可直接用于冻结，无需逐日手工登记。CLI 输出 UTF-8 JSON。结构化业务失败通常返回退出码 1，参数错误返回 2。查看具体子命令的 `--help` 获取参数。运行、采集、门禁和恢复详见 [执行工作流](doc/research_workflow.md)。

## 项目配置

复制 [config.example.toml](config.example.toml) 为项目根目录下 Git 忽略的 `config.toml`，按实际授权填写。已有 `stock-analysis.toml` 可以直接改名。未找到 `config.toml` 时自动读取旧文件，两份都没有就使用内置默认值。显式指定 `--config` 时只读取指定文件。显式 CLI 参数覆盖项目配置，项目配置覆盖程序默认值。对持久化授权，兼容的 `STOCK_ANALYSIS_PERSIST_ENDPOINTS` 若存在则整体覆盖 TOML 允许列表，空字符串撤销全部授权。网络模式支持 `offline`、`auto`、`refresh`。默认 `auto` 复用已核验的缓存，`refresh` 模式及显式采集的 `--refresh` 按授权和预算重新请求对应范围。配置中的端点范围与明确授权同时满足才允许默认补采。

## 验证

运行 `python -m unittest discover -s tests -v`。集成测试使用临时 DuckDB 和模拟数据源。依赖本地历史核验材料的测试缺材料时会说明并跳过。
