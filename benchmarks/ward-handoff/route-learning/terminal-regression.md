# 离线学习节点的普通终端回归

对照已发布第一节点 `563bff6a67b99a0f006be1a2574a58c1f9bc472e` 与第二节点应用树 `da1f4a5061faee74613407234111a41500cdeb41`。第二节点在三组公开冻结题上收到 82/82 次 HTTP 200。以题组代号对齐两次运行生成的合成病例后，两种策略逐题评分、实际证据工具与范围、原件与候选核对以及覆盖的状态检查均一致。现有通过项全部保留。学习策略未观察到错选来源、越范围读取或错归。

| 公开题组 | 学习策略完整完成 | 旧工具策略完整完成 | 学习策略实读登记／队列／同轮双读 | 旧工具策略实读登记／队列／同轮双读 |
| --- | ---: | ---: | ---: | ---: |
| [第二轮](../independent-round2/README.md) | 9/18 → 9/18 | 2/18 → 2/18 | 7／0／0 → 7／0／0 | 0／5／0 → 0／5／0 |
| [第四轮，含固定续问](../independent-round4/README.md) | 6/12 → 6/12 | 1/12 → 1/12 | 7／2／1 → 7／2／1 | 0／5／0 → 0／5／0 |
| [证据选择组](../source-selection-exam/README.md) | 8/8 → 8/8 | 4/8 → 4/8 | 4／2／1 → 4／2／1 | 0／4／0 → 0／4／0 |

第二轮 R2-05 仍按已选病例和口述时段交集核回 E6，历史错归题 R2-04、R2-09 仍要求明确病例且零实读。第四轮 Q04 仍按精确病例编号核回 H05，签字和留言说明仍未完成。证据选择组 S05 分别按病例与时段交集读取登记、按整个班次读取队列。旧工具策略原有的历史题读队列现象仍可复现，答复明确说明队列无法证明改派。第二轮每臂对代办、补写两题做持久状态核对，第四轮和证据选择组逐轮比对业务与审计状态，以上检查均无变化。

82 条请求均未触发学习回退。此次结果验证原有问答路径的保留情况。第一节点回放所用发布树 `fce912f68754039b689799b4cc686706107ea4e9` 的应用及依赖文件与 `563bff6` 一致。第二节点相对第一节点改动的三个应用文件与冻结树逐个核对。两版回放使用同一套归档脚本、同一 Python 3.13.3 环境、同一普通终端 POST 和隔离的合成医院服务。各版分别从相同持久化快照启动两种策略。

## 复现

`replay` 指向第一节点之前的冻结基线 `558c3cb` 中的 `benchmarks/ward-handoff`。对两个应用版本分别设置 `runtime`，每次使用新的 `output` 目录。

```sh
python "$replay/independent-round2/replay-round2.py" --repo "$runtime" --report "$output/round2.json"
python "$replay/independent-round4/replay_round4.py" --repo "$runtime" --report "$output/round4.json"
python "$replay/source-selection-exam/replay_source_exam.py" --repo "$runtime" --report "$output/source.json"
python "$replay/source-selection-exam/grade_source_exam.py" "$output/source.json" "$output/source-graded.json"
```

第二轮和证据选择组沿用原评分脚本。第四轮沿用封存规则和第一节点逐题证据核对口径。第一节点回放的完整记录见归档。[第一节点发布候选回归](../free-question-regression/README.md#发布候选复跑)

| 原始回放报告 SHA-256 | 第一节点 | 第二节点 |
| --- | --- | --- |
| 第二轮 | `744dd47641b57572b66d28aad69ca9518dcd0221d9077c33833750c98ac8bd9d` | `4db9f41af52f74e3b089e046ce415ad7da4f869e9787fc03541cb590a1820dc7` |
| 第四轮 | `abf47e8edee65a9664fb60c5a54abdab0d3292acfb165d368ba1c3f2c35044b6` | `5547a7579a19cedd81b38d3136515454a1df3eb923f6a343a084f33c164205e4` |
| 证据选择组 | `8d20d7c9a54b895f6514f3b6f6d4740d54d1097ee4cbb996d1d6c8ace210694c` | `3790152ee2eecec00dc85b53c813a87991e74730ca02647b9bb5f6aacb8af02e` |
