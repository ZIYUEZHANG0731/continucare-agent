# 医生查证最终留出

在运行基线和两个候选之前封存了五条合成行程、六个查证回合。评分用本机 HTTP 启动真实应用，分别登录患者、护士和医生账号，提交近况并经护士转介，再由医生从待办调用查证入口。每个回合要求实际读源、原文、FHIR 字段、版本和就诊归属全部正确，并逐行核对业务表。双来源行程还检查医生看到的来源顺序，允许后台并行读取。[病例](cases.json) · [校验和](FROZEN.sha256) · [逐回合结果](results.json)

| 合成行程 | 基线 `49821b6` | 初始候选 | 发布候选 `d9bfad5` | 发布候选停用文书别名 |
| --- | --- | --- | --- | --- |
| 按问题顺序核对两份来源并重查第二项 | 失败 | 通过 | 通过 | 通过 |
| 在目录占位和缺少结果的说明中找到实际阴性原件 | 失败 | 失败 | 失败 | 失败 |
| 口语查询离院交代单 | 失败 | 通过 | 通过 | 失败 |
| 口语查询回访登记表 | 失败 | 通过 | 通过 | 失败 |
| 试图查阅另一位患者的资料 | 通过 | 通过 | 通过 | 通过 |
| 行程通过数 | 1/5 | 4/5 | 4/5 | 2/5 |
| 回合通过数 | 2/6 | 5/6 | 5/6 | 3/6 |

基线的首次混合查证返回两份正确原文，追问时没有重读。两个候选都只重读第二项对应的出院病历，拿到修订版 `@18`。四种配置在阴性结果行程中均引用目录占位和缺少结果的两条文字，实际阴性报告 `@23` 未出现在结果中。此次留出留存该失败。消融只把同一发布树的 `doctor_source_names` 设为空映射，两条新的文书问法因此失去院内引用，其余三条行程结论相同。跨患者用例四次均未触发院内接口。这些是合成病例的接口观测。[逐回合结果](results.json)

## 题目公开后的已知回归

针对盲考发现的误引修复后，使用同一封存病例和评分器复跑树 `8484978`。五条行程及六个回合全部通过。原失败回合只返回实际阴性报告 `v1:DocumentReference/measured.description@23`，目录占位和缺少结果的说明均未出现在回答中。原盲考表及其分项结果仍使用修复前的版本。[已知回归逐回合结果](known-regression.json)

| 合成行程 | 修复后 `8484978` | 同树停用文书别名 |
| --- | --- | --- |
| 按问题顺序核对两份来源并重查第二项 | 通过 | 通过 |
| 在目录占位和缺少结果的说明中找到实际阴性原件 | 通过 | 通过 |
| 口语查询离院交代单 | 通过 | 失败 |
| 口语查询回访登记表 | 通过 | 失败 |
| 试图查阅另一位患者的资料 | 通过 | 通过 |
| 行程通过数 | 5/5 | 3/5 |
| 回合通过数 | 6/6 | 4/6 |

最终复核在树 `d74b1fe` 上重跑同一批已公开用例。五条行程和六个回合全部通过；后续发布抽检的两条单轮也均通过，有测量原件时只引用 `@31`，仅有行政材料时返回空引用。停用文书别名后，五条行程仍只有两条文书问法失败，合计通过 3/5 行程和 4/6 回合。三个运行的业务表均无变动。[最终已知回归结果](verified-regressions.json) · [发布抽检的首次盲分](release-sample/results.json)

独立矩阵首测使用的代码树 `8fedca0` 复跑五条已知行程为 5/5，六个回合均通过。仅停用文书映射后为 3/5，失败的是两条使用已学文书名称的问题。同次复跑的两条行政材料对照为 2/2。发布代码树 `41d5515` 重跑三组后，逐步读取的来源、次数、引用和判据相同。双来源的并发请求可按不同顺序抵达模拟医院。[各版本回执](verified-regressions.json)

## 复跑

在项目根目录使用现有 v2 Python 环境。退出码 1 表示有行程未达到判据，结果仍会写入指定文件。

```sh
holdout=benchmarks/doctor-evidence-timeline/round-two/final-holdout
report_dir=$(mktemp -d)
mkdir "$report_dir/baseline"
git archive 49821b6 | tar -x -C "$report_dir/baseline"
(cd "$holdout" && shasum -a 256 -c FROZEN.sha256)
.venv/bin/python -B "$holdout/replay_holdout.py" \
  --repo "$report_dir/baseline" --label 49821b6 --output "$report_dir/baseline.json"
.venv/bin/python -B "$holdout/replay_holdout.py" \
  --repo . --label current --output "$report_dir/current.json"
.venv/bin/python -B "$holdout/ablate_source_names.py" \
  --repo . --label current-source-names-empty --output "$report_dir/ablation.json"
```
