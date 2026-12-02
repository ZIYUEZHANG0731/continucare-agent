# 有界 HTTP 下的真实近况提交和同号核对

三种场景在第一次读取候选前，于 2026-12-02 21:53:40 UTC 封存。两轮按正序和反序在隔离 Uvicorn 回环 TCP 服务各跑三次。两轮证据一致。以普通合成患者走已有近况和同号核对入口，SQLite 只读核对行数、修订、近况趋势和原文。测试值为 1 个活动位、1 个等待位和 0.8 秒等待上限，供小负载强制走过分支。

| 场景 | 实际断点与任务释放 | 普通核对和 SQLite |
| --- | --- | --- |
| 排队期间断开 | h11 完整收到 155 字节正文，等候位为 1。TCP 断开后仍占等候位，应用任务未被取消。释放先前保持的只读请求后，该任务进入下游，应用收到 `http.disconnect` 和 0 正文字节。服务尝试发 400，客户端此时已经断开。随后活动和等候容量恢复 | 同号前后均 `unknown`，数据库 0 行 |
| 等候过期 | 150 字节完整到达并进入等候，连接仍在线。等待到期返回 503、`pilot_overloaded`、`Retry-After: 1` 和 `Cache-Control: no-store`。未调用下游，等候位在活动请求仍被占时已经释放 | 过期后同号 `unknown`、0 行。按原号和原值重试 201，再重试仍 201、同一回执。最终 `recorded`、恰一行且原文相同 |
| 落库后丢回执 | 实际收到 201 响应首部，预计正文 41 字节，客户端收到 0 字节。断开前数据库已有一行，断开后活动任务仍占位，待放行响应正文时结束 | 按同号核对为 `recorded`。重试 201、同一回执，最终恰一行且原文相同 |

服务器传输观察器被动读取 h11 已解析的缓冲状态，对排队请求未预读 ASGI 正文。空闲的健康检查是控制占位，丢回执的控制点在普通应用已发送真实响应首部之后。没有改动事务、申请编号或业务数据路由。测试线路保留独立清理路径。报告不含原文、病例编号或授权。

客户端断开只证明连接关闭。在这一特定未预读的 h11 路径中，排队任务获准后拿不到正文。另一个请求在丢回执时已经写入。真实工作流需要用原请求号查询和重试，不能从断开本身推断是否落库。此次没有推断其它服务器、代理缓冲、客户端重试器或生产容量下的时序。

## 在项目依赖环境复跑

需要本机 Git 含固定提交以及项目当前 Python 依赖。报告记录所测试的 Uvicorn 版本。脚本直接实例化待测普通 CLI 入口使用的限额类，在真实 Uvicorn 上缩小限额。

```sh
set -e
suite="$(cd benchmarks/hospital/cli-admission-tcp && pwd)"
scratch="$(mktemp -d)"
mkdir "$scratch/app"
git archive d3f8dd92624b951b1394ba7dafebab1842ae17bf \
  continucare_v2 pyproject.toml requirements-v2.txt requirements-v2-dev.txt \
  | tar -x -C "$scratch/app"
gzip -dc "$suite/sources/cli-capacity-app.patch.gz" | git -C "$scratch/app" apply --check
gzip -dc "$suite/sources/cli-capacity-app.patch.gz" | git -C "$scratch/app" apply
(cd "$scratch/app" && shasum -a 256 -c "$suite/sources/cli-capacity-app.sha256")
PYTHONDONTWRITEBYTECODE=1 python "$suite/replay.py" \
  --app "$scratch/app" --ward-base benchmarks/terminal-tool-skill/frozen/v1 \
  --output "$scratch/report.json"
cmp "$scratch/report.json" "$suite/report.json"
```
