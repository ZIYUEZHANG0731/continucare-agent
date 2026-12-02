# 正式备份在 macOS 与 Linux 之间往返恢复

一例合成回访由护士安排 23:59 回拨，交班后改至次日 00:03。用真实入口在明确登记该笔预约已完成的前后各做一次正式备份。两份独立副本从 macOS arm64 传至断网的 Linux arm64 容器，再从容器生成新的正式副本传回 macOS。每次都从新复制的文件启动应用，未导入原账号会话。

| 读取位置 | Python / SQLite | 实际核对 |
| --- | --- | --- |
| macOS 首发 | 3.13.3 / 3.49.1 | 登记完成前后各一份，核对原预约号、跨日改约双向链接、联系次数、完成状态，记录两日返回的业务字段摘要 |
| Linux 第一次恢复 | 3.13.18 / 3.40.1 | 两份跨日登记与原摘要一致，原计划已停止。每份库都经新医生签发，使用相同请求重试得到同一新计划，再做正式备份 |
| macOS 返回恢复 | 3.13.3 / 3.49.1 | 原跨日登记及 Linux 新签发的计划版次逐条一致，恢复前的会话未带回 |

重新生成整套独立合成数据后，用随包 Dockerfile 构建镜像并完整再跑一次，双向聚合报告与首次逐字节相同。两方向各两次恢复都执行 SQLite 完整性与外键检查，再经 Uvicorn、普通登录和终端 HTTP 核对业务事实。仅发布合成夹具和聚合结果。测试使用同一实体机器上的不同操作系统和 SQLite 版本。异地存储、院内主机故障和实际恢复时长仍需独立验证。[去程结果](outward.json) · [回程结果](return.json)

## 复跑

在项目根目录以安装项目开发依赖的 Python 执行。示例需要 Docker 的 Linux 容器功能。构建镜像会获取公开依赖。运行只需容器回环网络。创建的临时目录仅用于本次合成数据。

```sh
repo=$PWD
suite="$repo/benchmarks/hospital/portable-backup"
scratch=$(mktemp -d)
mkdir "$scratch/app" "$scratch/context" "$scratch/synthetic"
git archive 0841af09fb4321488e80dd9d01bac437bf6a9099 | tar -x -C "$scratch/app"
(cd "$scratch/app" && PYTHONPATH=. python "$suite/seed.py" --repo . --work "$scratch/synthetic")
cp -R "$scratch/app/continucare_v2" "$scratch/app/requirements-v2.txt" "$suite/Dockerfile" "$suite/restore.py" "$scratch/context/"
docker build -t continucare-portable-test "$scratch/context"
mkdir "$scratch/transfer"
cp "$scratch/synthetic/before.sqlite" "$scratch/synthetic/after.sqlite" "$scratch/synthetic/expected.json" "$scratch/transfer/"
docker run --rm --network none -v "$scratch/transfer:/synthetic" continucare-portable-test
(cd "$scratch/app" && PYTHONPATH=. python "$suite/restore.py" --work "$scratch/transfer" --output "$scratch/transfer/return.json")
```

去程只需两份正式副本及本次临时期望摘要。源端运行中的数据库留在源端。若 Docker 在另一台机上，在构建机准备相同源码上下文，将这三个输入传至容器的工作目录，返回两份 `return-*.sqlite`、`return-expected.json` 及聚合报告即可。
