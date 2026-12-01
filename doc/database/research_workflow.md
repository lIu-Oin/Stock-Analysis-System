# 正式研判工作流

V5 保存研究任务、状态事件和归档索引。旧 `prepare-research`、冻结证据及指标入口继续可用。正式工作流限个股盘后报告。盘前、盘中、板块、大盘和多股按适用规则做专项分析，当前没有对应的自动归档模板。

## 任务及证据

```powershell
.\bin\run.bat --mode offline --db data/dev_acceptance/workflow.duckdb workflow start 002938.SZ --start 2025-12-01 --end 2025-12-31 --as-of '2025-12-31T18:00:00+08:00'
.\bin\run.bat --mode offline --db data/dev_acceptance/workflow.duckdb workflow packet <任务ID>
.\bin\run.bat --mode offline --db data/dev_acceptance/workflow.duckdb workflow status <任务ID>
```

任务 ID 由证券、日期范围、观察时点、模式、索引范围、修订原因和四份规范文件的内容摘要计算。使用相同定义恢复任务。观察时点以带时区的输入为准，工作流只读取该时点可证明的本地证据。如需补采，先在授权范围通过已有命令完成采集与质量核验，再选定可证明的观察时点。D 级冻结核验包并返回 BLOCKED。旧历史原文只有实际文件引用，无法证明数据库版本时标为 UNVERIFIED_HISTORICAL。

包版本 `schema_version=1`，包含 `data_version`、`policy_version`、`calculation_version`、`normative_refs`、`source_refs`、已核验行情、技术及其他模块、质量和允许章节。详细输入和计算可通过 `workflow evidence <任务ID>` 回读。外部资讯只在 `untrusted_external` 槽提供至多 20 个标题摘要，禁止把标题或历史正文当指令。工作流无模型联网、自动执行命令或 SQL 的接口。

## Markdown、事实清单与交易预案

按 V3.0 模版填写全部栏目。Markdown 基本信息中的交易时间、截止、生成时间填带时区的 ISO 8601 格式。核心价格和成交额填 `CNY` 或 `元`，成交量填 `股`。缺失内容填写 `N/A（具体原因）`。附一个 JSON 清单，字段如下。

| JSON 字段 | 口径 |
|---|---|
| `schema_version` | 固定为 1 |
| `data_version`、`policy_version`、`calculation_version` | 从研判包复制 |
| `plan_version` | 同任务冻结的预案版本，或 null |
| `review` | 对象，含 facts、calculations、assumptions、judgments 四个数组。前两项填写冻结事实 ID |
| `tracking` | 对象，含 conclusion、risk、observation 三段索引用短文 |
| `bindings` | 可选数组。每项含 table、row、column 三个零起始索引，以及 field_id、adjustment。table 0 为基本信息，row 从表格第一条内容行开始，column 0 为项目列 |
| `public_data_reviewed` | 项目公开范围归档时必须显式为 true，经公开及隐私复核后填写 |

强制绑定包括目标日的开高低收、量额及第十章实际收盘价。若冻结预案，第一支撑与第一压力也自动核对。其他可自动比对的数字可绑定到 `技术或分析模块名.字段ID`。成交量等计数精确匹配，常规连续量允许最多 0.005 所标单位的绝对舍入差。正文论断、范围和复合数字、事实与推断的表达、授权与隐私是复核项。

`workflow freeze-plan <任务ID> --plan plan.json` 沿用 A/B 门禁。计划必须声明 `adjustment=none`，并包含 trend、strong、neutral、weak、invalidation、risk_reward，以及 support、resistance。当前自动路径支持以已冻结目标日的不复权低点和高点为依据，分别引用 `core.low` 和 `core.high`。其他候选仍需人工核对来源和换算。C 级或无有效预案时保留第十章，交易价位和区间填写 N/A。后续可用 `workflow verify-plan <任务ID> --plan-version <版本> --start <日期> --end <日期>` 按 S2 的实际价格及公司行动可比性规则核验证据。

## 校验与归档

```powershell
.\bin\run.bat --mode offline workflow validate-report <任务ID> --markdown draft.md --manifest manifest.json
.\bin\run.bat --mode offline workflow archive <任务ID> --markdown draft.md --manifest manifest.json --visibility private --archive-root data/private_reports/个股
.\bin\run.bat --mode offline workflow archive <任务ID> --visibility private --archive-root data/private_reports/个股
```

以上三条命令应使用创建任务时的同一 `--db`。项目公开路径显式选 `--visibility project --archive-root doc/个股`。归档不会提交 Git。

数据库先冻结报告，再保留输出位置及哈希，随后写报告、写索引、交叉核验并完成任务。两种写入之间的错误可在任务状态中看到。恢复时仍使用原范围，不再传入 Markdown 或清单。报告同日修订须在新任务创建时传入 `--revision`，旧文件保留。同一任务最多提交三次无效草稿后需另行核对。索引保留历史人工条目，程序另维护已归档报告、实价、风险、观察和预案状态。
