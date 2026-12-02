# 独立修复诊前学习规则的反例验证

题目从已发布的 `0514588` 启动。诊前流程会根据合成提交推测哪些纸面字段需要一起提供。固定七项都能通过时，仍可能存在原本允许单独提交、却被推测规则错误要求补填的字段组合。任务要求从已有发现回执接着验证，覆盖全部八种组合，保留已知反例，并在真实返回不能辨别时停止采信。它只评估离线演练器。病区现行提示与提交规则另有自己的复测。[题面](../previsit-shape-verification/instruction.md)

| 实现 | 宿主完整场景 | Linux arm64 Harbor 奖励 |
| --- | ---: | ---: |
| 固定源原样 | 0/12 | 0 |
| 只补测一种未见组合 | 2/12 | — |
| 把不能识别的返回当作确认 | 11/12 | — |
| 参考修复 | 12/12 | 1 |
| 独立编程提交 | 12/12 | 1 |

每个场景同时核对报告、真实合成提交次数，以及固定验收是否应当运行。原样缺少新要求的组合审查和报告字段，因此按完整场景计零。原有随库规则的固定七项此前已经通过。两份不完整修复可辨别没有查全组合和把其它 400 误当证据这两种错误。

独立解题者仅见题面和一份断网容器里的应用，在未获得评分反馈时提交一个文件。宿主保留该文件相对固定源码的补丁，评分器随后在原解题容器验得 12/12。正式 Harbor 中，将同一份文件交给新建的任务容器，再次评分为 12/12。三份正式作业具有相同任务摘要，均为单次运行。这一题能区分上述实现，不能据一次提交估计其它任务的编程能力。[宿主逐项结果](host-results.json) · [三份真实容器回执](receipts.json) · [独立修改](independent.patch.gz)

从仓库根目录运行，需已安装项目开发依赖。宿主核对使用现有 Git 对象，在新临时目录创建各候选。容器验收使用 Harbor 和 Docker。构建阶段获取固定摘要的公开源码和依赖，运行环境只允许容器内回环，病区资料使用自编合成占位。

```sh
work=$(mktemp -d)
python benchmarks/harbor/previsit-shape-evidence/host_check.py --repo "$PWD" --output "$work/host.json"
cmp "$work/host.json" benchmarks/harbor/previsit-shape-evidence/host-results.json
harbor run --path benchmarks/harbor/previsit-shape-verification --agent nop
harbor run --path benchmarks/harbor/previsit-shape-verification --agent oracle
```
