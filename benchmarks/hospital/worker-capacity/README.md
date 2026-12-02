# 医院交接峰值的 Uvicorn 进程对照

在同一个本机监听地址上比较一个与两个 Uvicorn 服务进程。两种设置使用同一个应用提交、相同的原工作流和相同种子的 SQLite WAL。每次包含 120 个活跃角色、300 个背景病例和三轮业务。回放客户端与服务在独立进程内，终端每 5 秒真实轮询。[冻结协议](protocol.md) · [原容量口径](../shift-peak/capacity.md)

## 一与两个服务进程

双进程在正反两个块都降低延迟，写 p95 达到 2500 ms 参考线。双进程两次读 p95 为 1762 和 1817 ms，仍高于 1500 ms 参考线。四次都完成 360/360 个业务流程、216/216 个轮询会话和 1656 个计时 HTTP 请求。

| 次序 | 进程数 | 读 p95（ms） | 写 p95（ms） | 终端轮询 p95（ms） | 写入取得锁 / 持锁至退出 p95（ms） | 服务 CPU 秒 | 主机 1 分钟负载，始→末 |
|---|---:|---:|---:|---:|---:|---:|---:|
| A1 | 1 | 2792 | 3754 | 3025 | 1837 / 67 | 113.6 | 8.05→9.15 |
| B1 | 2 | 1762 | 2277 | 1904 | 1081 / 49 | 66.4 | 8.97→10.14 |
| B2 | 2 | 1817 | 2168 | 2046 | 1000 / 38 | 64.3 | 13.17→12.54 |
| A2 | 1 | 2724 | 3887 | 2887 | 2525 / 68 | 119.6 | 12.25→13.62 |

两次 A 的 AnyIO 都占满 40 个令牌并出现最多 88 个等待任务。终端投影函数入线程前 p95 为 576–719 ms，B 降至 2–11 ms。B 的两个进程实际处理 584/1072 和 1193/463 个请求，连接分配存在偏斜。四次均有 108 个终端轮询返回 200，解码正文约 159 MB。线程排队缩短与读性能改善同向，正文规模相近。

常规患者报告的 SQLite 争用可由精确 `BEGIN IMMEDIATE` 计时观察。两次 A 的报告 `BEGIN` p95 为 2889–3496 ms。两次 B 为 1295–1510 ms。四次都有 72/72 个独立患者报告读到一致回执并留有恰一条 SQLite 记录，包含抽样幂等重放。未出现报告传输异常、SQLite 原生错误、缺失、重复或外键异常。较早曾出现的无响应 `ReadError` 这次未再出现，仍缺少那一次的完整入站和提交证据。

四次顺序执行并降低优先级。按回放全段 CPU 秒除以墙钟，客户端与服务合计约 2.2–3.4 核。主机有其它合成浸泡、浏览器测试和系统后台任务，持续程度有所变化。负载变动限制绝对毫秒的可迁移性。两次 B 都没有达到完整容量参考线。

[完整统计](evidence/worker-comparison.json) · [原请求回执账本](evidence/worker-report-ledgers.json.gz)

## 单进程写入准入

在单进程中用一个进程内线程锁，把同时进入 `PilotStore.tx(write=True)` 的线程限制为一个，仍保留原 AnyIO 线程池。对照顺序为常规 A→准入 C、C→A。[冻结协议](writer-admission/protocol.md)

| 次序 | 读 p95（ms） | 写 p95（ms） | 常规提交近况 p95（ms） | SQLite BEGIN p95（ms） | 线程锁准入等待 p95（ms） | 主机 1 分钟负载，始→末 |
|---|---:|---:|---:|---:|---:|---:|
| A1 | 2632 | 3767 | 4101 | 1926.14 | 0.00 | 9.84→12.14 |
| C1 | 2766 | 2943 | 3048 | 0.24 | 1112.46 | 11.41→11.78 |
| C2 | 2869 | 3343 | 3484 | 0.26 | 1028.49 | 11.16→13.47 |
| A2 | 2789 | 3510 | 3820 | 1593.65 | 0.00 | 12.87→14.52 |

准入层引入约 1.03–1.11 秒的线程等待，SQLite 的 `BEGIN IMMEDIATE` 等待几乎消失。已经拿到写锁后直至事务退出的 p95 仍为 62–67 ms。客户端写入 p95 在同块分别下降约 22% 和 5%，读取 p95 两次都升高。四轮的 AnyIO 都达到 40 个令牌和 88 个等待任务。写入线程在等准入时仍占线程池，可以解释为何该干预没有缓解读队列。四次均达到完整业务、回执和数据库核对，全部超出读写参考线。

在本 workload 中，SQLite 原生写锁竞争是写入尾延迟的一项可干预因素。单纯将写入串行化会把部分等待移到进程内，读取还有独立的线程排队和终端投影成本。两项实验保留为容量证据，无产品设置变更。

[完整统计](evidence/writer-comparison.json) · [原请求回执账本](evidence/writer-report-ledgers.json.gz)

## 历史断言

直接执行冻结的旧 `peak.py` 会报 36 次 `wrong_patient_history`。该源脚本把历史列表限定为日期、来源和签发时间三个键。`03e2b7e` 的患者历史还返回精确的 `revision`。该次运行 36 份历史 HTTP 均返回 200，原 SQL 记录核查均通过。两臂的兼容层先核对历史恰有一条且版次为 1，再把其余字段交给原断言。原流程仍核对认证会话、患者详情对应的病例和版次、同一次签发历史日期/来源/时间、仅保存患者本人已显示的两个版本，以及当前日期不能进入旧历史。

[原回放诊断](evidence/original-harness-on-03e2b7e.json)

## 复跑

本机实测为 Apple M1 Pro，10 个逻辑核，macOS arm64，CPython 3.13.3 和 SQLite 3.49.1。Python 包版本锁定在随附文件内。准备项目 Git 历史及上述 Python。从仓库中本目录运行以下命令；目标目录应由回放创建。

```sh
PACKAGE=$(pwd)
REPO=$(git rev-parse --show-toplevel)
RUN=$(mktemp -d)
shasum -a 256 -c FROZEN.sha256
mkdir "$RUN/app"
git -C "$REPO" archive 03e2b7e6a827e5be508aece0de6e2bb1c6f53b56 > "$RUN/source.tar"
tar -xf "$RUN/source.tar" -C "$RUN/app"
(cd "$RUN/app" && shasum -a 256 -c "$PACKAGE/ARCHIVE.sha256")
python3.13 -m venv "$RUN/venv"
"$RUN/venv/bin/python" -m pip install -r "$PACKAGE/requirements.txt"
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/run_capacity.py" \
  --archive "$RUN/app" --output "$RUN/ab-ba"
```

先运行 `run_capacity.py --smoke` 可用每臂 10 个角色、一轮进行检查，另传新的输出目录。单进程写入准入实验应与进程对照串行执行。

```sh
(cd "$PACKAGE/writer-admission" && shasum -a 256 -c FROZEN.sha256)
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/writer-admission/run_gate.py" \
  --archive "$RUN/app" --output "$RUN/write-admission"
```

完整回放生成汇总、逐试次指标和报告账本。运行时只对本机回环地址和测试 SQLite 文件操作。公开结果中的回执标记只含合成轮次、工作组和角色类型。服务日志和种子库仅在本地运行目录生成。归档源码是公开的历史版本，应用与回放代码的使用遵循仓库声明。 [应用提交](https://github.com/ZIYUEZHANG0731/continucare-agent/commit/03e2b7e6a827e5be508aece0de6e2bb1c6f53b56) · [仓库声明](../../../NOTICE.md)

## 启动差异

该提交的 `python -m continucare_v2 --pilot` 直接把应用对象传给 Uvicorn，按默认启动一个进程并设 `limit_concurrency=32`。命令没有 `--workers`。Uvicorn 的多进程设置要求导入字符串形式的应用或工厂。这里用独立基准工厂和继承的回环监听 socket，让两臂按原混合回放一致使用无 Uvicorn 并发限制的口径。每个进程都有自己的 AnyIO 线程池和终端条件轮询快照。 [Uvicorn 启动设置](https://uvicorn.dev/settings/) · [Uvicorn 多进程说明](https://uvicorn.dev/deployment/) · [Starlette 线程池](https://starlette.dev/threadpool/)

每个进程会启动一次应用的 cadence 后台循环，首次运行后每 30 秒再执行，写事务共用 SQLite。设备推送关闭。合成回放未验证真实链路、推送执行或规模化调度。使用共享 SQLite 的环境应按 SQLite 官方说明核对 WAL 运行库及本地共享文件条件。 [SQLite WAL 说明](https://www.sqlite.org/wal.html)
