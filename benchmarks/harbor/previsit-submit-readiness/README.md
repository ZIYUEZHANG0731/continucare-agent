# 骨科预问诊提交条件维护任务

任务固定在公开提交 `00a72f9bfa7173c9471c1acb3c82227fc1767eb0`。骨科预问诊的 Agent 会在纸面资料只录入一部分时建议提交，服务端却拒绝提交。已经提交的患者重新打开时也会收到提交提示。

验证器启动真实的回环 HTTP 服务和临时 SQLite 数据库。患者填写并恢复草稿，显式提交或改回草稿，医生核对来源后签署。评分还检查未授权角色、读操作和失败操作的版本不变，以及当前情况触发的紧急提示。患者和工作人员使用独立会话，日期固定为 2026-12-03。

在仓库根目录用安装了 `requirements-v2.txt` 的 Python 执行宿主对照。脚本从固定提交恢复四份临时副本，使用同一份 HTTP 评分器和文本奖励文件。

```sh
python benchmarks/harbor/previsit-submit-readiness/host_check.py
```

| 版本 | 通过的检查 | `reward.txt` |
|---|---:|---:|
| 原样提交 | 137/151 | 0 |
| 修复已提交状态和提交提示，遗漏部分纸面报告提示 | 144/151 | 0 |
| 修复提示，放宽部分纸面报告的提交校验 | 146/151 | 0 |
| 修复提示并保留真实提交条件 | 151/151 | 1 |

Harbor 0.27.0 已通过 `Task.is_valid_dir` 校验，并用该版本的奖励解析器读到四份文本奖励。已在隔离的 Linux arm64 虚拟机用 Docker Engine 29.10.1 和 Harbor 0.27.0 运行：原样代码 137/151、奖励 0，参考修复 151/151、奖励 1，两次运行均返回有效评分。首次构建会获取校验过的源码归档、固定摘要的 Python 镜像和固定版本的 Python 依赖。任务容器使用 `no-network`，验证器仅调用回环服务。

```sh
harbor run --path benchmarks/harbor/previsit-submit-readiness --agent nop
harbor run --path benchmarks/harbor/previsit-submit-readiness --agent oracle
```

任务使用 Harbor 1.4 配置和 `/logs/verifier/reward.txt` 文本奖励文件。[Harbor 任务配置](https://github.com/harbor-framework/harbor/blob/v0.27.0/src/harbor/models/task/config.py) · [Harbor 奖励解析](https://github.com/harbor-framework/harbor/blob/v0.27.0/src/harbor/verifier/verifier.py)
