# 医生查证读数与定性结果矩阵

在四份合成病例中封存了八条问题。每条明确指向出院病历或院内随访问卷，要求实际读数或定性结果。矩阵包含已测原值、定性阴性和阳性、目标项目无结果、同一记录中另一个项目有读数，以及申请单号和留样时间。每条从没有上一条问题上下文的页面开始。题目和判据于实现验收前封存。 [封存协议](protocol.json) · [校验清单](SHA256SUMS)

Chromium 159.0.8154.6 以合成医生身份登录实际应用，使用本机合成 FHIR 服务。逐项对照原句和版本化出处、唯一应读来源及其调用次数、干扰项可见性，以及草稿节点、正文、选区和未签发状态。两棵树的全部请求均为 HTTP 200，草稿及选区保留，各页面无脚本错误或横向溢出。

| 快照 | 验收口径 | 结果 | 报告 |
| --- | --- | --- | --- |
| 旧基线 `49821b6` | 首次封存验收 | 0/8 | [逐项报告](baseline-49821b6.json) |
| 首次冻结候选 `8fedca05dcf4b2fefc403111a2eb165287b68742` | 首次封存验收 | 6/8 | [逐项报告](candidate-8fedca0.json) |
| 发布候选 `41d55159de13532d6ee6fdfe1aa07c38439199cb` | 已知问题回归 | 8/8 | [逐项报告](regression-41d5515.json) |

首次候选通过四条无目标结果的判据，保留结构化静息心率的比较符、单位、原值和版本化出处，以及病历中的尿蛋白定性阴性原句。数字开头的 `24小时尿蛋白` 未触发病历读取。大便潜血问卷返回真阳性原句时，同时引用了「回访时未收到报告」的片段。首盲计分和原报告已保留。此后复跑同一批题目按已知回归计。

发布候选对 24 小时尿蛋白只读出院病历一次，并返回 `0.38 g/24h` 和出处 `@3`。大便潜血只读院内随访问卷一次，引用原文「大便潜血：阳性（+）。」及出处 `@4`。

## 复跑

从仓库根目录使用已安装 v2 开发依赖和 Chromium 的 `.venv`。命令默认复跑当前提交，报告写入临时目录。

```sh
revision="$(git rev-parse HEAD)"
root="$PWD"
matrix="$root/benchmarks/doctor-evidence-timeline/round-two/result-matrix"
snapshot="$(mktemp -d)"
(cd "$matrix" && shasum -a 256 -c SHA256SUMS)
git archive "$revision" | tar -xf - -C "$snapshot"
PYTHONPATH="$snapshot:$snapshot/tests_v2" "$root/.venv/bin/python" -P "$matrix/replay.py" \
  --build "$revision" --output "$snapshot/result-matrix.json"
```
