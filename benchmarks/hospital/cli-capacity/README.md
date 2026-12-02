# 普通 CLI 的连接上限与近况回执

本回放从 `c0d2be7` 归档运行真实 `python -m continucare_v2 --pilot`。普通 CLI 只有一个 Uvicorn 进程，应用限制为 32 个连接或任务。使用一个新回环地址、临时 SQLite、正式交接工作流、真实角色会话和 5 秒轮询。每档固定另有 300 个合成背景病例。之前的双进程容量回放采用了原基准的不限并发口径。[冻结协议](protocol.md) · [服务进程对照](../worker-capacity/README.md) · [Uvicorn 并发检查](https://uvicorn.dev/server-behavior/#concurrency-and-backlog)

## 普通启动首发

| 活跃角色 | 计时 HTTP | 完整并发 503 | 只有 503 头、正文 ReadError | SQLite 503 | 工作流 | 患者报告记录 |
|---:|---:|---:|---:|---:|---:|---:|
| 20 | 278 | 0 | 0 | 0 | 60/60 | 12/12 |
| 60 | 663 | 77 | 1 | 0 | 123/180 | 26/36 |
| 120 | 890 | 308 | 1 | 0 | 133/360 | 39/72 |

完整拒绝的响应为纯文本 `Service Unavailable` 且关闭连接。服务日志的 `Exceeded concurrency limit` 分别出现 0、78、309 次。应用发出的 SQLite 繁忙 503 为 JSON `storage_busy`，三档均未收到。60 和 120 事后账本中的 10 和 33 个未记录报告均返回原请求查询结果 `unknown`，对应 SQLite 零行。已保存报告每个请求号恰一行，HTTP 回执指向对应记录。原报告和抽样的幂等重放未产生重复。

60 档有一个交接 POST 读完 503 响应头后，读取正文时断开。120 档有一个患者近况 POST 出现同样的客户端 `ReadError`。后者客户端记录了连接建立、请求正文发送结束、503 响应头完成和正文读取失败。原请求回执为 `unknown`，服务关闭后仍无记录。503 警告与差额相符，普通 CLI 没有应用内逐请求入站探针。本次证据定位了普通启动下的复现，不能推出更早不限并发实验中的失败也走同一条路径。

Uvicorn 在收到完整请求头时检查打开连接数和处理中任务数，任一达到门槛就直接拒绝。独立探针逐个完成 31 次 `/healthz` 的 200，保留这 31 条连接空闲，然后从第 32 条连接发出唯一正在处理的读取。该请求得到完整的并发 503，服务记录一次并发警告。释放空闲连接后新请求返回 200。建连与探针共 0.431 秒，短于 5 秒空闲寿命。压力日志未区分哪项计数触发；探针验证仅空闲连接就足以触发拒绝。[连接探针结果](evidence/idle-connections.json)

20 档读、写 p95 分别为 182、525 ms，完整通过本机参考。60、120 两档出现提前拒绝及前置动作中断，事件总数减少。其全部 HTTP 的 p95 不能代表同工作量均完成时的容量。报告同时保留满足接口契约的响应时间、失败时间、依赖中断及原 SQL 验收缺口。

[首发与连接池完整统计](evidence/ordinary-and-pool.json) · [逐笔报告账本](evidence/ordinary-and-pool-report-ledgers.json.gz)

## 聚合连接归因对照

先冻结一个客户端控制。在 120 角色 A→B、B→A，B 把同一个回放客户端的聚合 HTTP 连接池从 128 调到 24。服务两臂都是普通 CLI，设置为 32。种子、角色和发起规则相同，连接池中等待也记入单请求时间。

| 顺序 | 聚合连接池 | 完整并发 503 | 传输异常 | SQLite 503 | 完整业务 | 报告持久化 | 读 / 写 p95（ms） |
|---|---:|---:|---:|---:|---:|---:|---:|
| A1 | 128 | 308 | 1 | 0 | 133/360 | 39/72 | 431 / 963 |
| B1 | 24 | 0 | 0 | 1 | 357/360 | 71/72 | 2759 / 2865 |
| B2 | 24 | 0 | 0 | 0 | 360/360 | 72/72 | 2516 / 2971 |
| A2 | 128 | 305 | 0 | 0 | 125/360 | 36/72 | 590 / 1174 |

两次 B 都移除了连接层的拒绝，实际工作量分别恢复到 1646 和 1656 次 HTTP。第一次 B 有一个报告在应用层收到 `storage_busy`，随后 `unknown` 且库中零行。两次 B 的读写尾延迟均超过参考线。在多个普通浏览器之间没有共享 HTTPX 池，该参数只支持本机机制归因。

## 服务端有界准入

[隔离补丁](admission.patch.gz) 为普通 CLI 加一个显式 `--pilot-bounded-http` 选项。启用时 Uvicorn 拒绝达到 160 的打开连接数或并发任务数，保留外层资源上限。应用另允许最多 24 个活跃 HTTP、104 个等待及最多 3 秒的排队。24 参考诊断对照中的聚合客户端设置，活跃与等待之和覆盖正式客户端的 128 条连接。超过等待容量或时长时返回 JSON 503 `pilot_overloaded` 和 `Retry-After: 1`。达到外层限制仍得到 Uvicorn 原拒绝。下游完成整份 HTTP 响应后释放许可，异常和取消也会释放。等待时不主动消费正文，断开的请求会在获准后由原应用处理或在等待期限内退出。非 HTTP 范围及单进程内的后台调度保持原行为。[冻结选项和验收](admission-protocol.md)

| 角色与设置 | 完整并发 503 | 完整工作流 | 报告持久化 | 读 / 写 p95（ms） |
|---|---:|---:|---:|---:|
| 20 默认 | 0 | 60/60 | 12/12 | 189 / 328 |
| 20 显式准入 | 0 | 60/60 | 12/12 | 195 / 397 |
| 60 默认 | 85 | 143/180 | 30/36 | 279 / 957 |
| 60 显式准入 | 0 | 180/180 | 36/36 | 645 / 1537 |

20 档两臂均达验收，候选写 p95 在这次同种子配对高 70 ms。60 档候选完成满量的 830 次 HTTP，报告回执逐笔一致，且满足读写参考线。这通过了进入 120 档对照的筛选条件。[20 与 60 档完整统计](evidence/admission-screen.json) · [筛选报告账本](evidence/admission-screen-report-ledgers.json.gz)

120 档用同一个种子做 A→B、B→A。所有候选请求与流程均完成，无 Uvicorn 503、准入 503、SQLite 繁忙或传输异常。72 个近况在两次候选中都有原回执并各留一行，完整账本和 SQLite 完整性核对通过。

| 顺序 | 计时 HTTP | 完整并发 503 | 完整工作流 | 完整轮询 | 报告持久化 | 读 / 写 p95（ms） |
|---|---:|---:|---:|---:|---:|---:|
| A1 默认 | 902 | 307 | 148/360 | 28/216 | 35/72 | 441 / 1043 |
| B1 显式准入 | 1656 | 0 | 360/360 | 216/216 | 72/72 | 1893 / 2727 |
| B2 显式准入 | 1656 | 0 | 360/360 | 216/216 | 72/72 | 1872 / 2531 |
| A2 默认 | 888 | 290 | 136/360 | 45/216 | 44/72 | 572 / 1183 |

A 的 p95 含早期拒绝和大量未触发的依赖请求。B 的业务完成度在两个顺序都改善，读写延迟两次仍高于 1500 / 2500 ms 的完整容量线。试次串行、nice 10，同机有其它合成验证与系统任务，主机 1 分钟负载约 5.47–7.30。候选保留显式启用，普通默认 32 继续生效。[120 档完整统计](evidence/admission-120.json) · [120 档报告账本](evidence/admission-120-report-ledgers.json.gz)

## 页面与客户端行为

浏览器先保存本次请求标记和当前页面中的正文。遇到 503 或传输中断，`sendReport` 保持本次近况并显示“提交结果待确认”。用户点击“重试这次提交”会复用原请求号和正文，页面重开可用原请求号查询 `recorded`、`unknown` 或 `closed`。已经确认保存但后续列表读取失败时，页面提供重新读取。正式压力回放无这些页面动作，只有原协议的固定抽样幂等核对与测试结束后的回执读取。

归档中的两个既有回执用例在 Chromium 和 WebKit 各通过 2/2。用例在真实服务旁模拟页面未收到成功回执，核对重开后的原记录查询及终结未送达旧请求。浏览器测项不复造高峰拒绝。[浏览器核对摘要](evidence/browser-receipts.json)

独立的 ASGI 回归和真实回环连接分别观察等待取消、队满、超时、慢响应和断开。[应用层回归](../../../tests_v2/test_pilot_http_admission.py) · [回环 TCP 场景](../cli-admission-tcp/README.md)真实回环中有已读到 201 头但未收到正文的请求，断开前 SQLite 已有记录。压力中的 503 报告没有记录。断线后的写入状态以原请求号查询为准。

## 压力结束后的同号恢复

独立的 120 档首发仍有 315 次完整 Uvicorn 并发拒绝，39/72 个报告有记录。33 个普通报告收到完整 503，原请求查询均为 `unknown` 且 SQLite 零行。压力结束后复开普通 CLI，逐笔再次查询原号，并在 100–179 ms 的间隔后重交一次原请求。33/33 得到 201、对应的 `recorded` 回执，以及数据库中恰一条相同患者记录。首发验收仍记失败，未重交任何非报告动作。本实验只验证了已离开压力时窗后的人工重试等价操作。[冻结恢复协议](recovery-protocol.md) · [首发完整统计](evidence/recovery-first-pass.json) · [首发报告账本](evidence/recovery-first-pass-report-ledger.json.gz) · [恢复结果](evidence/recovery-results.json)

## 复跑

需要 Git 历史、CPython 3.13.3 及相邻 [worker-capacity] 目录中的复用脚本和锁文件。以下命令从仓库中的本目录执行。两份输出目录只在临时位置创建。

```sh
PACKAGE=$(pwd)
REPO=$(git rev-parse --show-toplevel)
RUN=$(mktemp -d)
shasum -a 256 -c FROZEN.sha256
shasum -a 256 -c HARNESS.sha256
mkdir "$RUN/app"
git -C "$REPO" archive c0d2be75ad66b8c7a3dcca082480ccacca863a21 > "$RUN/source.tar"
tar -xf "$RUN/source.tar" -C "$RUN/app"
(cd "$RUN/app" && shasum -a 256 -c "$PACKAGE/ARCHIVE.sha256")
python3.13 -m venv "$RUN/venv"
"$RUN/venv/bin/python" -m pip install -r "$PACKAGE/../worker-capacity/requirements.txt"
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/run_cli_capacity.py" \
  --archive "$RUN/app" --output "$RUN/default" --pool-check
PYTHONDONTWRITEBYTECODE=1 "$RUN/venv/bin/python" "$PACKAGE/probe_idle_connections.py" \
  --archive "$RUN/app" --output "$RUN/idle-connections.json"
```

在同一临时项目目录内复制归档并应用候选补丁，再串行执行筛选与 120 档回放。两臂使用同一个 128 连接客户端。默认入口和候选都走项目 CLI。

```sh
shasum -a 256 -c ADMISSION.sha256
cp -R "$RUN/app" "$RUN/candidate"
gzip -dc "$PACKAGE/admission.patch.gz" | git -C "$RUN/candidate" apply -
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/run_admission.py" \
  --archive "$RUN/app" --candidate "$RUN/candidate" --output "$RUN/admission-screen" --roles 20 60
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/run_admission.py" \
  --archive "$RUN/app" --candidate "$RUN/candidate" --output "$RUN/admission-120" --roles 120
```

逐次重跑独立恢复实验。

```sh
shasum -a 256 -c RECOVERY.sha256
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$RUN/venv/bin/python" "$PACKAGE/recover_reports.py" \
  --archive "$RUN/app" --output "$RUN/report-recovery"
```

HTTP 客户端和服务同机，测试为合成会话而且没有真实浏览器网络拓扑、反向代理、TLS 或真实院内系统。服务脚本、合成数据与实验代码适用仓库使用声明。 [仓库声明](../../../NOTICE.md)

[worker-capacity]: ../worker-capacity/README.md
