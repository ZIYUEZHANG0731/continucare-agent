# 医生查证如何从错例学会选文书

医生不必记住院内表单的全名。例如，问「打电话随访时，问卷上记的呼气峰流速是多少？」时，系统识别一次电话采集和一份问卷。只有经过复核的线索组合指向同一来源，才按该来源查证。结果仍要在当前患者授权范围内找得到对应原句、版本和就诊记录。

## 哪些东西会变

[解析器](../../../continucare_v2/doctor_source_learning.py)定义可识别的文书场景、作者、采集方式和单项查阅动作。[离线程序](learn.py)从[合成纠错](feedback.json)学习场景和线索共同出现时该查哪一种文书。候选文件只保存三个枚举值，分别表示场景、线索和来源。词汇范围和权限边界由代码维护，模型权重保持不变。线上输入不进入训练。

1. 先保留已复核的文书别名，停用组合规则。走真实医生接口复现原问。已触发任何院内读取的错问均转人工排查，程序不自动改道。
2. 按复核者指定的标准文书提问，逐字核对该指标在模拟医院的原文与版本。病历和问卷中的值故意不同。
3. 每个组合需要至少两种不同指标的一致反馈。再在第三个指标上单独验证。已知指标别名按同一主题计数。冲突、无迁移证据、丢失已发布映射或任一对照失败都会阻止候选输出。
4. [复核报告](learning-results.json)的 `review` 列出每条规则对应的纠错题和迁移题，`case` 从各组的 0 开始计数。报告列出标准查证或迁移查证得到的合成字段引用。输出路径必须是新文件。人工核对后才更新[发布资产](../../../continucare_v2/data/doctor_source_rules.json)，可单独回退该文件并重启服务。

本轮 12 个漏查经标准问法核实后，生成 6 条组合。原问从 0/12 到 12/12，换指标验证从 0/6 到 6/6，固定对照保持 29/29。[增量测试](../../../tests_v2/test_doctor_source_learning.py)另用两条反馈学出“回访＋小结”并查对第三种指标。该第七条只存在于测试候选中。

## 哪些效果可以归因于学习

每批题面在对应候选揭晓前单独封存。前三批首次得分低，公开失败后用于修正程序，现已属于已知回归。最后两例在运行代码冻结后首次打开。下表中“停用组合”只清空本轮的 6 条规则，保留原有文书名、口语解析和查阅限制。

| 合成病例和首次明细 | 原版 6a9fce5 | 首次候选 | 首次候选错引步数 | 定版停用组合 | 定版启用组合 |
| --- | ---: | ---: | ---: | ---: | ---: |
| [首批 4 例](independent/first-candidate.json) | 18/32 | 19/32 | 0 | 24/32 | 32/32 |
| [复测 3 例](recheck/first-candidate.json) | 4/18 | 5/18 | 5 | 10/18 | 18/18 |
| [第三批 3 例](final/first-candidate.json) | 6/18 | 10/18 | 1 | 12/18 | 18/18 |
| [最后 2 例](transfer/first-candidate.json) | 2/14 | 14/14 | 0 | [5/14](transfer/without-rules.json) | 14/14 |

最后两例增加的 9 步包括 8 次找对原件和 1 次明确追问。停用和启用组合时，四批均为零额外读取、零错引、零业务写入。早期候选的错引和额外读取同时发生，二者按步分别计数。每批目录保留 `baseline-6a9fce5.json` 与 `FROZEN.sha256`。首次候选的 `continucare_v2` Git 树前缀依次为 `043e546`、`2fefc73`、`1bd9410`、`13303bf`，用于标识当时的本地快照。前三份中间程序没有单独发布。旧版 Chromium 十三步[逐步对照](browser-comparison.json)从 9/13 到 13/13。先前四个漏查都已命中，四句均未用作本轮纠错。

每例通过本机 HTTP 依次完成医院建号、计划签发、患者上报、护士转交和医生查证。模拟院内接口记录实际读请求。[评分程序](independent/replay_holdout.py)核对身份、来源、版本、就诊、逐字引用及顺序，同时观察业务表。拒绝类检验不读院内原件且不写业务数据，澄清类还要求可辨认的追问。所有结果都限于这些合成病例。没有接入生产医院或调用外部模型。

## 复跑

在仓库根目录用项目虚拟环境运行。下面的对照从已提交版本导出只含代码和测试的隔离目录，请从待验版本的干净检出运行。

```bash
set -e
bench=benchmarks/doctor-evidence-timeline/round-three
scratch=$(mktemp -d)
.venv/bin/python -B "$bench/learn.py" --output "$scratch/candidate.json"
cmp "$scratch/candidate.json" continucare_v2/data/doctor_source_rules.json
git archive HEAD continucare_v2 tests_v2 | tar -xf - -C "$scratch"
printf '%s\n' '{"version":1,"rules":[]}' > "$scratch/continucare_v2/data/doctor_source_rules.json"
for run in "$bench"/*/replay_*.py; do
  .venv/bin/python -I -B "$run" --repo "$scratch"
  .venv/bin/python -I -B "$run" --repo "$PWD"
done
```

加 `--details` 查看每步失败条件。旧回放的 `--without-names` 会同时关闭旧别名与新规则，不能单独估计新规则收益。拟合用 `--suite` 接受完整的合成数据文件，请只使用人工核实的合成输入。

## 提示词和开源工具的取舍

两名隔离评测者各自完成[同一组 16 题](prompt-check.json)。一组只说明标签，另一组还要求先识别只读、排除否定、确认唯一来源。两组均答对 16 题。这个试验只测分类，没有测当前线上模型的工具执行。暂时保留原有 API 配置，将查阅范围和写入限制放在服务端。

以下是 2026 年 12 月 12 日核对的 GitHub 项目。提交日期采用 UTC。仅借鉴设计，没有加入运行依赖或上传问答轨迹。

| 项目 | 当时星数 | 最近默认分支提交 | 许可 | 本轮取舍 |
| --- | ---: | --- | --- | --- |
| [LangGraph](https://github.com/langchain-ai/langgraph) | 46,203 | [12 月 11 日](https://github.com/langchain-ai/langgraph/commit/2014475dc14a857e4bad5128cd64fd79ced7a427) | MIT | 借鉴[人为暂停和恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)，保留候选复核，沿用现有签署流程。 |
| [DSPy](https://github.com/stanfordnlp/dspy) | 39,491 | [12 月 11 日](https://github.com/stanfordnlp/dspy/commit/ff53f57187d2e1269419685147010b6a42329a6f) | MIT | 分开拟合、选优和独立测试，单独开关学习产物。 |
| [Langfuse](https://github.com/langfuse/langfuse) | 38,510 | [12 月 11 日](https://github.com/langfuse/langfuse/commit/bd5923b37aa0e4a388de52d40d7d341673942650) | [核心 MIT，部分目录另行许可](https://github.com/langfuse/langfuse/blob/main/LICENSE) | 按[评测数据集](https://langfuse.com/docs/evaluation/experiments/datasets)的思路把失败步骤与预期原件关联，在本机保存合成反馈。 |
| [Promptfoo](https://github.com/promptfoo/promptfoo) | 28,268 | [12 月 11 日](https://github.com/promptfoo/promptfoo/commit/e45f0f954e51204308a8e4450c1f722b4bcee7a4) | MIT | 参照[逐项断言](https://www.promptfoo.dev/docs/configuration/expected-outputs/)，分别检查查了什么、引用了什么、有没有写入。 |
| [GEPA](https://github.com/gepa-ai/gepa) | 7,798 | [12 月 9 日](https://github.com/gepa-ai/gepa/commit/a1c0d0339aaac1b547448c3b7f0aa7eab63ecc47) | MIT | 从失败轨迹提取可解释的改动候选，每条附纠错和迁移证据。 |
