# 跨科室预问诊验收

本地启动真实应用，临时 SQLite 库只写合成病例。医生发起和签署、护士交付、患者填写、医院审核都经过回环地址上的 HTTP 接口。初始化创建三个合成员工账号，固定院内日期。评测不依赖外部模型或医院服务。

## 哪些提示学到了

骨科、心内科各提供四次签署反馈。给出读数或记录但缺时间时建议问时间，只有时间时建议问记录，两者都有或只写场景时标为足够。服务端只看到当前表单，不接收期望答案。内分泌科、呼吸科、肾内科均未提供学习样本。

每个接收科各有 8 种选填组合及 3 条优先级用例。先读未启用的草稿，医院逐科启用后重读，再暂停并重读相同草稿。按下一步是否符合预期计分，补问还需匹配本科字段和提示原文。

| [逐条结果](results/transfer.json) | 启用前 | 启用后 | 暂停后 |
|---|---:|---:|---:|
| 内分泌科 | 7/11 | 11/11 | 7/11 |
| 呼吸科 | 7/11 | 11/11 | 7/11 |
| 肾内科 | 7/11 | 11/11 | 7/11 |
| 合计 | 21/33 | 33/33 | 21/33 |

12 条改善中，6 条额外填写了场景信息，组合在签署示例中没有出现。9 条紧急提示、必填缺项和纸面资料补齐均保持优先。重新启用后，12 条出现补问的草稿都能跳过补问直接提交。结果衡量结构化字段的补问顺序，未测自由文本理解、诊断或实际就诊获益。

[反例回放](results/counterchecks.json)轮换来源和接收科室，分别教授 6 个方向，每个方向覆盖全部 8 种组合，48/48 符合预期。缺少完整对照时不出候选，目标科的反例可让已启用的规则停止。第一批独立题中有 25 条未填「近期变化」，未通过整批结构检查。[原题](cases/incomplete-first.json)保留不改，只对其中 25 条单独验证必填优先，25/25 先问变化。主表使用应用与评分脚本冻结后另行编写的[新题](cases/transfer.json)。

## 五科全程

[十例](results/workflows.json)均从发起、保存草稿、提交、接诊签署、设置签到走到报近况、护士转交、医生签署回复、患者回读原文和同档同科下次复诊。每科两例，共 5 例核对纸面原文，10 例都同意带入确认事项。拒绝记忆、换科、跨档接续与模拟医院报告由[接诊测试](../../../tests_v2/test_ortho_previsit.py)、[跨档测试](../../../tests_v2/test_specialty_continuity.py)和[专科报告测试](../../../tests_v2/test_specialty_previsit.py)另验。

## 复跑

在仓库根目录安装开发依赖后执行。用同一份题重新运行属于回归。新增一轮独立验收时，应先固定应用和评分脚本，再由未看过实现的人或独立出题程序编写新题。发布结果须注明未通过输入检查的批次。

```sh
set -e
b=benchmarks/previsit/cross-specialty
out=$(mktemp -d)
(cd "$b" && shasum -a 256 -c checksums.sha256)
for suite in workflows transfer; do
  .venv/bin/python "$b/$suite.py" --cases "$b/cases/$suite.json" --output "$out/$suite.json"
  cmp "$out/$suite.json" "$b/results/$suite.json"
done
.venv/bin/python "$b/counterchecks.py" --incomplete "$b/cases/incomplete-first.json" --output "$out/counterchecks.json"
cmp "$out/counterchecks.json" "$b/results/counterchecks.json"
```

[决策记录](decisions.tsv) · [医生与医院终端操作](../../../docs/pilot.md#五科复诊与随访) · [学习条件与回退](../../../docs/previsit-skill.md#跨科室补问)
