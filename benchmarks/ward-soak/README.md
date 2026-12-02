# 病区跨进程持续运行

两台独立的 Uvicorn 服务进程共用本机 SQLite 数据库。12 名合成患者、两名医生、两名护士、两名终端操作人按真实时钟从普通 HTTP 入口登录。每个账号每 5 秒交替访问两个端口，医护和终端复用条件请求。每 50 秒有一例提交近况、跨进程读回回执、终端转交护士、护士确认并由医生核对。正常轮询期间做在线备份，并滚动替换两个服务进程。访问码和会话只在进程内传递。

## 运行与核对

从项目根目录执行。运行器需要项目开发依赖。下列命令从历史提交还原接受测量的应用工作流，使用当前已复核的公开资料。五份后端叠加文件从发布的 Git 对象还原并逐个核对。该工作负载不问答公开资料。持续运行报告所指的是开始时冻结的这套代码；新版本用独立目录重测。

```sh
repo=$PWD
bench="$repo/benchmarks/ward-soak"
work=$(mktemp -d)
python "$repo/benchmarks/replay_checkout.py" "$(cat "$bench/baseline-head.txt")" "$work/repo"
while read -r digest path; do
  git -C "$repo" show "4c1746c44a870d5dea9fbef3620d59c397681876:$path" > "$work/repo/$path"
done < "$bench/backend.sha256"
(cd "$work/repo" && shasum -a 256 -c "$bench/backend.sha256")
(cd "$bench" && cat baseline-head.txt backend.sha256 | shasum -a 256 -c snapshot.sha256)
cp "$bench/ward_soak.py" "$bench/summarize.py" "$work/"
(cd "$work" && shasum -a 256 -c "$bench/benchmark.sha256")
deadline=$(python -c 'from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc) + timedelta(hours=5)).isoformat())')
(cd "$work" && python ward_soak.py results --duration 14400 --deadline "$deadline" \
  --patients 12 --poll-seconds 5 --business-seconds 50 --sample-seconds 300 \
  --restart-seconds 6300 --backup-seconds 3600)
python "$work/summarize.py" "$work/results"
```

运行器对提交、邀请、上报、复核和转交各建独立期望账本。相同提交同时送至两个进程。旧责任人不能再处理已交接病例，带旧归属依据的转交需重新核对。每六个周期签发一个新随访。备份须可独立打开、移除原会话、停止原计划且保留恢复记录。独立连接分别检查外键、完整性、漏记、重复及有写入却未确认的记录。预计拒绝按类别记录，只有意外响应或业务断言失败才使作业失败。原始临时库和运行日志仅留在本机。

要做短演练，在新目录使用 80 秒总时长、1.5 秒轮询、3 秒业务周期、4 秒采样、24 秒滚动重启、45 秒首次备份。该负载的请求间隔与数小时试验不同。资源采样使用 macOS 的 `ps` 和 `lsof`。单机双进程和真实时间经过不能替代医院网络、多机存储或人工响应的验收。

## 两次实际运行

| 应用快照 | 实际负载时间 | 计时 HTTP | 完整业务周期 | 全段 HTTP p95 | 意外响应 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 58d7f2a 与五份冻结后端文件 | 3 小时 59 分 48 秒 | 57,783 | 288/288 | 15.13 ms | 0 |
| 03e2b7e 的完整应用 | 62 分钟 | 15,013 | 75/75 | 14.05 ms | 0 |

第一轮长跑在 18:14:11 UTC 启动负载，按预设截止时刻 22:14 UTC 结束，离整四小时差约 12 秒。第二轮使用另一提交的 120 份应用文件，已逐一与 Git 对象核对。两次各做一次双进程滚动重启、四次轮询切至同机另一个进程、两份可独立打开的备份。两轮各自的近况、转交和复核数分别为 288 和 75。原库及四份备份均通过数据库完整性、外键和业务行数核对。备份的会话为零，病例处于停止状态。已预期的旧归属 404、过期依据 409 单独计数。12 名患者与六名工作人员的同机持续流量属于长时间收据，120 角色的短时高峰另有独立试验。[长跑聚合账本](evidence/ward-4h.json) · [62 分钟账本](evidence/ward-62m.json) · [高峰口径](../hospital/cli-capacity/README.md)

第二轮可以从同一工作目录结构单独复跑，使用新目录存放应用及结果。取 03e2b7e 的 Git 归档作为 `repo/`，运行同一个 `ward_soak.py`，参数为 `--duration 3720 --patients 12 --poll-seconds 5 --business-seconds 50 --sample-seconds 180 --restart-seconds 1860 --backup-seconds 1440`，同时指定晚于开始后 62 分钟的 UTC 截止。两轮运行器使用基准自己的双进程启动方式。普通 CLI 的可选 HTTP 队列是之后独立验证的发布版本。
