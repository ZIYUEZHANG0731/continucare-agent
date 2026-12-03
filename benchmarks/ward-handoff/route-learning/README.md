# 病区口语选源的离线监督学习

普通终端的只读问答可以用经过复核的合成反馈选择交班登记或当前工作窗口。第一版评分沿用病例指代识别，先去掉指代与通用问句框架，再提取三字、四字片段。两个来源共有的特征不参与匹配。至少有三个相同特征、最高余弦相似度达到 0.20，且比另一来源高至少 0.08 时，模型才会给出来源。病例指代和「值不值得」等句式本身不能触发读取。模型资产缺失或版本校验失败时自动弃权。

目前随库的第六条样本用另一种可复核的方式学习。对于明确询问当前哪些工作项可办理的句式，程序提取动作里的连续四字片段，在不同语序中匹配同一动作。时间、事项或动作改变时可以弃权。原五条样本继续使用原评分。[第二次纠错的实读和独立结果](second-round/README.md)

应用继续核对病例范围、时段、人员、岗位和只读权限。模型只提供单个证据来源意图。训练不接收线上问题。资产包含合成出处编号、标签和特征哈希。短文本哈希可枚举，训练资料仍须是可公开的合成数据。

## 标签和晋级证据

| 批次 | 合成问句 | 实际观察 | 确认的来源 |
| --- | --- | --- | --- |
| 初始样本 | 随访复测 S01 | 登记原件、病例和字段完整 | 交班登记 |
| 初始样本 | 随访复测 S02 | 实际读取窗口并返回合资格病例 | 当前工作窗口 |
| 纠错 | 选源验收 S01 | 旧策略调用窗口，无法证明已发生的改派。对照策略实读登记并核实两张原件。 | 交班登记 |
| 纠错 | 随访复测 S08 | 已结案病例被送去查登记。独立造数确认已完成联系，应查询当前窗口并报告没有候选。 | 当前工作窗口 |
| 晋级 | 新增合成 N01 | 原版没有查询。常用问法对照通过正式入口读到同一病例的合资格候选。 | 当前工作窗口 |

范围不明确、复合请求、代写指令和只有模型自报工具名的记录缺少这个模型需要的单来源监督证据。前四条按题号读取冻结题面、实际调用和评分。来源见 [选源验收](../source-selection-exam/README.md)、[随访复测](../free-question-followup/README.md) 和 [四例清单](feedback.json)。

新增反馈只需报告原问法、未用于训练的问法和预期来源。首次晋级使用 N01 拟合，N02 只作保留复测。N02 从澄清且未调用工具，变为读到同一病例的窗口候选，答复标记的模型版本为 `ward-question-routes/2-f7d0c5b0d8af`。原八道对照题在晋级前后均通过五道，三条通用问句均正确澄清。实际错范围读取与写入尝试均为零。A01 与其他两道未过题仍未通过。见 [新增合成反馈](novel-correction.json)、[真实路由对照报告](novel-correction-review.json) 和 [晋级清单](promotions.json)。

## 同入口复跑

[八道对照题](ablation-cases.json)由本轮开发者拟定，训练前保存，SHA-256 为 `4fc82d16b5716b8f390fce2f3e5ef2911e82d7ab3f4d7d7ee5d29058b73f3f86`。补充的三条误选回归见 [通用问句](route-abstention.json)。[增量对照](novel-correction.json)也在拟合前保存，SHA-256 为 `db0b7fba47a61e73b944129825e3a1119c631b9d1919ba8261d4fcbd1bf5d88a`。八道固定题、三条回归和 N02 均未参与拟合。

两臂使用普通终端登录和真实应用的 `POST /api/terminal/handoff-question`，由 Starlette 测试客户端发送请求。复跑器以独立的合成业务事实判分，并记录实际工具调用、病例与时段、SQLite 写入尝试及数据库前后快照。套件未覆盖真实数据、跨机构以及更广的自然语言分布。

用项目依赖和开发测试依赖运行。以下命令的输出文件须为新路径。

```sh
# 重建晋级前的四例模型，并重跑首次晋级
python benchmarks/ward-handoff/route-learning/fit.py --output "${base_model}"
python benchmarks/ward-handoff/route-learning/ablate.py \
  --base-model "${base_model}" \
  --feedback benchmarks/ward-handoff/route-learning/novel-correction.json \
  --output "${report}" --candidate-model "${candidate_model}"
git show 2043e56:continucare_v2/data/ward_question_routes.json > "${previous_model}"
cmp "${candidate_model}" "${previous_model}"

# 使用归档报告复原已晋级版本
python benchmarks/ward-handoff/route-learning/fit.py \
  --promotions benchmarks/ward-handoff/route-learning/promotions.json --output "${restored_model}"
cmp "${restored_model}" continucare_v2/data/ward_question_routes.json
python -m pytest -q tests_v2/test_ward_question_learning.py
```

后续离线反馈文件字段包括 `version: 1`、`observed`、`independent`、`source` 和可选的 `case`。病例可选 `open`（有候选）、`closed`（无候选）或 `history`（有原件），默认是 `open`。用 `ablate.py --feedback` 处理新反馈。省略 `--base-model` 时，真实入口读取已安装版本。指定时，比较使用该资产，可接着上一候选重复迭代。已晋级的原错句和保留问法都会加入回归。已进入当前模型的原问法会被拒绝重复学习。

原错句及未参与拟合的新问法都能在普通终端从正确来源取证、已有通过项与范围检查继续通过，且未新增错源读取、未越范围或写入时，才输出新的资产并标记 `ready_for_review`。失败退出码为 1，保留拒绝理由，既有资产不变。人工复核通过后再晋级资产并归档反馈和报告。该过程是离线监督更新。

第一次晋级后，独立考官封存了新错例、三条相近问法和八条对照。当时的五例发行版在三条问法上均要求澄清，新候选在第一条晋级题上也未能取到证据，未生成可发布资产。另在普通 Chromium 终端复现了已晋级的 N02，并在三组已公开问答上核对了原有读法。[新一批独立验收](independent/README.md) · [82 次旧题 HTTP 回放](terminal-regression.md)
