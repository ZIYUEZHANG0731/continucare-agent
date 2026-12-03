# 让交班助手从错句学会查当前工作项

上一轮独立验收留下了一个可复现的失败。终端查得到所选病例的待办，助手遇到“这例眼下有哪些单子能顶班兜底？我先看一下。”却要求澄清。这批题已经公开，本轮用它们诊断和回归。开发开始时，另一位考官另外封存题目和病例，用于检验此次改变能否迁移。[上轮原题和判据](../independent/README.md) · [本轮独立材料](independent/README.md)

## 哪些改变带来了结果

“顶班兜底”在换了语序的问题中仍然指同一动作。原先把整句话拿来比较，三字和四字片段的余弦相似度只有 0.122，低于 0.20 的阈值。相反，如果两句话只是开头很像，同一算法也可能把询问采购物料或加班费的句子误判为待办。

保留原五条样本的评分方式。对新反馈里明确询问当前工作项的句式，程序从原错句提取动作的四字片段。在所问对象、时态和请求类型相符的问句中比较这些片段，冲突时保持澄清。动作由反馈提供，程序识别工作项问句的句法由开发者编写。另修复了病例绑定器对“所选病例现在可以转交护士的待办”和“只查历史交接记录”的误判。先核对病例、班次、其他指代和权限，再读取证据。独立历史限定与当前候选要求冲突时会请求确认。

| 使用相同的公开纠错素材 | 原五例模型 | 加入纠错，沿用整句评分 | 加入纠错，比较工作项和动作 |
| --- | ---: | ---: | ---: |
| 三条公开口语，纯模型命中正确来源 | 0/3 | 1/3 | 2/3 |
| 六条同词异意问题，纯模型错误选源 | 0/6 | 6/6 | 0/6 |

中间一列是离线对照，没有发布。表中计数衡量选源预测，实际读了什么另外在端点核验。[逐题预测](model-comparison/report.json) · [对照命令](model-comparison/compare.py)

## 发布验收

- **普通医院终端。** 在已公开的三条口语上，由 0/3 变为 2/3。两条答复只读到所选病例、指定班次内的待办。第三条既拆分了句子也改写了动作，仍然澄清。上轮两条被误判为病例不明的标准业务对照均恢复正确读取。Chromium 用预留问法得到同一病例卡片，同班次另一病例未出现。[真实 HTTP 和浏览器结果](http-comparison.json)
- **学习门禁。** 单独拟合已核实的原错句，学习后原句和另一句均从没有证据调用变为读取窗口。该次门禁的既有回归为 16/19，经拟合仍为 16/19，保留了原有通过项。六条新增边界题均未引发读取或写入。生成的六例模型版本为 `ward-question-routes/3-86877f40c7cd`。[反馈](feedback.json) · [完整门禁报告](review.json) · [六条边界](boundary-cases.json)
- **误晋级复现。** 在第一批纠错后追加“催单。”，旧门禁因相近问法答对，仍生成可复核的模型。原问句的附加操作始终未能完成。新门禁同时核对原问句，拒绝该模型，仍维持只读。今后已晋级的原错句及留出也都会进入后续回归。[合成反例](extra-action.json) · [命令行端到端测试](../../../../tests_v2/test_ward_route_promotion.py)
- **独立新病例。** 同班次设置一个邻病例作为干扰。通过普通登录、真实 HTTP 和 Chromium，两个版本对三条新口语都通过 1/3，对六条控制都通过 5/6。历史原件对照仍被过度澄清。只用新纠错拟合的下一候选仍不能答对原句和第一条留出，拒绝生成资产，门禁的回归保持 18/21。其余两条留出未进入门禁。拒绝后复测一致。[独立盲测、门禁拒绝和复跑](independent/README.md)
- **此前的取证路径。** 在三组公开题上，每版按两套工具策略经正常端点完成 82 次回放，逐题检查实际取证和原有业务状态。[三组回放](public-regression.md)

## 复现已发布的学习版本

在仓库根目录运行。新报告的业务事实以合成数据的预期来源、病例编号、班次和候选状态核对。测试脚本在报告里只保存判定和版本。

```sh
work=$(mktemp -d)
routes=benchmarks/ward-handoff/route-learning
git show 2043e56:continucare_v2/data/ward_question_routes.json > "$work/five.json"
.venv/bin/python "$routes/ablate.py" --base-model "$work/five.json" \
  --feedback "$routes/second-round/feedback.json" --output "$work/review.json" \
  --candidate-model "$work/six.json"
cmp "$work/six.json" continucare_v2/data/ward_question_routes.json
cmp "$work/review.json" "$routes/second-round/review.json"
.venv/bin/python "$routes/fit.py" --promotions "$routes/promotions.json" --output "$work/restored.json"
cmp "$work/restored.json" "$work/six.json"
.venv/bin/python "$routes/independent/replay.py" --public-feedback "$routes/second-round/feedback.json" \
  --chromium --output "$work/public-http.json"
.venv/bin/python -m pytest -q tests_v2/test_ward_route_promotion.py
```

重跑上轮已知病例时，普通终端服务和门禁测试客户端使用各自独立的合成库。回看历史评分，可在临时目录解包 Git 提交 `2043e56`，用该版脚本、数据和代码重放。同一训练命令可接收下一批经核实的合成问法。只有复现原失败、核实对照来源，并用原句、保留题、回归和边界题检验后，才会生成待人工复核的资产。
