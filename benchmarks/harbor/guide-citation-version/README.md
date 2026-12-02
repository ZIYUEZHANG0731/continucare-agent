# 随访问答资料版本维护任务

任务起点固定为公开提交 `7f8515829a54b4632e3e1c97b7e11a35a1f3dec3`。患者查看单条引用时缺少条目版本。验证器在合成数据库上启动回环 HTTP 服务，登录患者账号，发送随访问答，并在资料换版后重试请求、重开历史。检查包括条目版本、出处、段落、复核日期、回答正文、无出处交医护及紧急提示。资料有效日期固定为 2026-12-03。

在仓库根目录使用已安装 `requirements-v2.txt` 的 Python 执行宿主机对照。脚本在临时目录恢复固定提交，分别执行四个版本的同一评分器，结束后清理临时副本。

```sh
python benchmarks/harbor/guide-citation-version/host_check.py
```

| 版本 | 通过的检查 | `reward.txt` |
|---|---:|---:|
| 原样提交 | 10/22 | 0 |
| 所有卡片统一填资料包版本 | 16/22 | 0 |
| 打开历史时查询当前卡片版本 | 19/22 | 0 |
| 按当次引用保存的条目版本显示 | 22/22 | 1 |

Harbor 0.27.0 已通过 `Task.is_valid_dir` 校验，并用其文本奖励解析器核对了四份结果。在隔离的 Linux arm64 虚拟机中，用 Docker Engine 29.10.1 和 Harbor 0.27.0 实际执行了两条容器命令。空操作通过 10/22 项、奖励为 0，参考修复通过 22/22 项、奖励为 1。两次均取得有效验证器回执，且无任务异常。具备 Docker BuildKit 的主机可在仓库根目录复测。首次构建会读取固定摘要的 Python 镜像、公开源码归档和固定版本的 Python 依赖。任务执行时使用 `no-network`，评分所需的请求均发往容器回环地址。

```sh
harbor run --path benchmarks/harbor/guide-citation-version --agent nop
harbor run --path benchmarks/harbor/guide-citation-version --agent oracle
```

任务采用 Harbor 1.4 配置和 `/logs/verifier/reward.txt` 文本奖励约定。[Harbor 任务配置](https://github.com/harbor-framework/harbor/blob/v0.27.0/src/harbor/models/task/config.py) · [Harbor 奖励读取](https://github.com/harbor-framework/harbor/blob/v0.27.0/src/harbor/verifier/verifier.py)
