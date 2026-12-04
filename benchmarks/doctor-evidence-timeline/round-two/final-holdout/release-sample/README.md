# 医生查证发布抽检

在接收候选源码树之前封存两条合成单轮病例。评分复用最终留出的真实登录、转介和查证 HTTP 流程，并在无可引原件时要求实际读取指定来源、该来源状态为空且没有引用。逐轮核对业务表、实际读取的来源、原文、FHIR 字段、版本、就诊编号及其他院内原文是否泄漏。[病例](cases.json) · [封存校验和](FROZEN.sha256)

| 合成场景 | 树 `86b3ac8` 的实际结果 |
| --- | --- |
| 有已复核测量原件和行政材料 | 失败。读病历一次，返回正确的 `measured.description@31`，同时误引因下次复诊而开的 `z-requisition.description@34`。 |
| 院内只有行政材料 | 失败。读病历一次，本应返回空引用，却引用下次复查的 `requisition.description@35`，因此来源状态也未达到空。 |

两条均返回 HTTP 200，且业务行均无变动。首次封存抽检通过 0/2，进程按判据返回退出码 1。[完整结果](results.json)

题目公开后，在树 `d74b1fe` 上按同一协议进行已知回归复跑。两条均通过，各读取病历一次，业务行均无变动。有原件时只引用已复核的 `measured.description@31`，仅有行政材料时返回空引用。[后续回归结果](../verified-regressions.json)

## 复跑

从项目根目录运行。使用待测树的检出或归档路径。

```sh
sample=benchmarks/doctor-evidence-timeline/round-two/final-holdout/release-sample
report_dir=$(mktemp -d)
(cd "$sample" && shasum -a 256 -c FROZEN.sha256)
.venv/bin/python -B "$sample/replay_holdout.py" \
  --repo . --label current --output "$report_dir/release-sample.json"
```
