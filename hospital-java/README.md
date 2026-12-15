# 用 Java 和 PostgreSQL 试跑复诊准备、时间线书签与近况回执

患者可以在医生的署名回复下确认复诊安排。[复诊准备回执](#复诊准备回执)和[时间线书签](#时间线书签)可分别启用 Java 服务。提交近况原话、护士处理和医生签署仍在原数据库完成。[近况回执影子账本](#近况回执影子账本)用于核对迁移数据。以下试验只使用本机隔离环境和合成病例。

## 时间线书签

患者可以主动选择“记住看到这里”。书签只保存个人阅读进度。医生签署、护士核对和临床已读各自使用原有流程。启用 Java 后，Python 只向本机 Java 服务发送范围摘要、上一版本摘要和当前版本摘要。服务异常时，时间线仍可查看，返回 `bookmark: null`。保存书签返回 `503`，不会写入另一套数据库。

Java 最多复用五个 JDBC 连接。在再次使用连接前，Java 会检查已空闲一秒的连接并替换失效连接。写入遇到 `503` 时，可用相同摘要重试。重试仍按上一版本对比，已经写入的相同摘要会返回成功。

## 准备本地环境

在仓库根目录运行下列命令。需要 JDK 11 和 PostgreSQL 17。将 `pg_bin` 设为包含 `initdb`、`pg_ctl` 和 `postgres` 的目录。

若本机为 Apple Silicon 且没有 PostgreSQL，下面的命令可在 `output/` 下获取并检查试验用二进制。来源见 [Zonky PostgreSQL 二进制项目](https://github.com/zonkyio/embedded-postgres-binaries)。

```sh
runtime="$PWD/output/timeline-progress"
mkdir -p "$runtime/pg"
bundle="$runtime/zonky-pg-17.12.0.jar"
base=https://repo.maven.apache.org/maven2/io/zonky/test/postgres
artifact=embedded-postgres-binaries-darwin-arm64v8
curl -fLsS "$base/$artifact/17.12.0/$artifact-17.12.0.jar" -o "$bundle"
printf '%s  %s\n' 31fcf0b329fa909e050c1bc615bdb0fd6180add1043c2612f5acd5a086449c0b "$bundle" | shasum -a 256 -c
unzip -p "$bundle" postgres-darwin-arm_64.txz | tar -xJf - -C "$runtime/pg"
pg_bin="$runtime/pg/bin"
```

## 启动服务

在合成数据目录初始化独立数据库。示例使用本地 `trust` 认证，PostgreSQL 仅监听 IPv4 回环地址，且关闭 Unix 套接字。再次启动时跳过 `initdb`。

```sh
runtime="$PWD/output/timeline-progress"
mkdir -p "$runtime/classes"
"$pg_bin/initdb" --pgdata="$runtime/pgdata" --username=timeline_local --auth=trust --encoding=UTF8 --no-locale
"$pg_bin/pg_ctl" --pgdata="$runtime/pgdata" --log="$runtime/postgres.log" --options='-h 127.0.0.1 -p 15439 -k ""' --wait start
```

下载并检查驱动，然后启动 Java 服务。终端会显示 `127.0.0.1:18791` 的服务地址。驱动来源见 [PostgreSQL JDBC 下载页](https://jdbc.postgresql.org/download/)。

```sh
driver="$runtime/postgresql-42.7.15.jar"
curl -fLsS https://jdbc.postgresql.org/download/postgresql-42.7.15.jar -o "$driver"
printf '%s  %s\n' 9776fca62dfc84f312d5c1aff9791f6f3cf56d518a8eca4a3a8dca7a95ef8881 "$driver" | shasum -a 256 -c
javac --release 11 -d "$runtime/classes" hospital-java/TimelineProgressServer.java
java -cp "$runtime/classes:$driver" TimelineProgressServer 18791 15439 postgres timeline_local
```

另开一个终端，准备合成账号，再启动 Python 试点。账号与患者准备步骤见 [试点操作手册](../docs/pilot.md)。

```sh
.venv/bin/python -m continucare_v2 --pilot --port 8789 \
	--db output/timeline-progress/pilot.sqlite \
	--pilot-timeline-progress-url http://127.0.0.1:18791/timeline-progress
```

## 验证

再次开终端运行测试。同一组测试分别连接 SQLite 和真实 PostgreSQL，覆盖作用域隔离、重复提交、过期版本及并发保存。使用合成账号打开患者时间线，点击“记住看到这里”，然后刷新以检查已保存的书签。

```sh
CONTINUCARE_TEST_TIMELINE_ENDPOINT=http://127.0.0.1:18791/timeline-progress \
	.venv/bin/python -m pytest -q tests_v2/test_timeline_progress.py
```

## 迁移已有书签

暂停源和目标的书签写入，保持 Java 服务运行。将 `source` 设为 SQLite 书签数据库路径。第一次运行只核对。确认报告后，使用 `--copy-missing` 复制缺失项并重新核对。该选项以空旧值执行条件写入，防止覆盖已有书签。

```sh
source=output/timeline-progress/pilot.sqlite
endpoint=http://127.0.0.1:18791/timeline-progress
.venv/bin/python -m continucare_v2.migrate_timeline_progress "$source" --endpoint "$endpoint"
.venv/bin/python -m continucare_v2.migrate_timeline_progress "$source" --endpoint "$endpoint" --copy-missing
.venv/bin/python -m continucare_v2.migrate_timeline_progress "$source" --endpoint "$endpoint"
```

报告只显示 SQLite 中的书签总数、一致数、缺失数、冲突数和目标接受的复制数。退出码 `0` 表示源书签完全一致，`1` 表示存在缺失或冲突，`2` 表示核对未完成。核对结束后，在选定的后端恢复书签写入。

迁移只从 SQLite 复制到 PostgreSQL。若切换后已有新书签，直接移除启动参数只会读到旧的 SQLite 进度。回切前需要暂停写入，另行核对这段时间的变化。诊疗记录和权限仍由 Python 与原数据库管理。

## 复诊准备回执

先按上文启动独立 PostgreSQL 并校验 JDBC 驱动。无需启动书签服务。另用一个终端，在仓库根目录运行以下命令。

```sh
runtime="$PWD/output/timeline-progress"
driver="$runtime/postgresql-42.7.15.jar"
mkdir -p "$runtime/classes"
javac --release 11 -d "$runtime/classes" hospital-java/ReplyTaskServer.java
java -cp "$runtime/classes:$driver" ReplyTaskServer 18792 15439 postgres timeline_local
```

使用[试点手册](../docs/pilot.md)准备独立的合成病例库。首次启用前停止该库所有试点进程，保留源库备份。启动后仅患者确认复诊准备这一步切到 PostgreSQL。

```sh
.venv/bin/python -m continucare_v2 --pilot --port 8789 \
    --db output/timeline-progress/preparation.sqlite \
    --pilot-reply-task-url http://127.0.0.1:18792/reply-task-completions
```

1. 患者上报近况，护士转给医生。医生签署回复时选择“附上复诊准备”并填写核对期限。
2. 患者打开“查看近况回复”，核对安排后点“我已核对本次安排”。读过原件不会自动确认。
3. 患者重新打开原件，医护更新计划、查看近况或生成新小结，均可看到同一次确认。已签署的小结保留签署时的原文。

### 保存和恢复

患者通过原有 `/api/visits/{visit}/checkins/reply-task` 接口确认或查询。Python 核验患者身份、随访归属、署名回复、计划和更正版本、期限及适用的院内安排。Java 只接收账本标识和摘要。患者摘要由配对时生成的来源标识与患者编号计算，随访范围摘要绑定患者和随访编号，任务摘要绑定随访编号、计划版次、近况编号、更正编号和到期日。可在源库中按相同规则定位患者及对应医生的不可改写署名回复。凭据、姓名和临床原文均留在原系统。

PostgreSQL 的 `reply_task_completions` 以随访范围和任务摘要为唯一键，记录患者摘要和首次完成时间。并发或丢失回包后重复确认均返回首次时间。该回执同时承担完成审计，SQLite 不再写第二份完成时间或完成事件。首次切换前已经完成的本地记录仍按原时间显示。

服务中断时，患者和医护仍能查看署名原文，未能核实的准备结果显示为暂不可用。此时查询和确认返回 `503`，相关小结暂停生成和新签署。恢复后点“核对准备结果”重新查询，仍显示待核对时才能再次确认。此前签署的小结仍可回看。

首次启用时 SQLite 记录配对信息。之后启动时需指定同一 PostgreSQL 账本，漏配参数或指向另一账本都会暂停回执读写。切换前后不要混跑旧进程。SQLite 单库备份不含 PostgreSQL 的完成记录。恢复时需配套核对两个数据库，目前未提供自动回切、合并或跨库同一时点恢复。

两库间没有分布式事务。远程调用前后重新核验访问权限和版本，调用期间不持有 SQLite 写锁。若 PostgreSQL 已提交，随后检测到患者会话被撤销或计划已更改，本次请求不再返回成功。已提交的回执保留在原署名版本，不能用于完成新版本。小结签署按当次读取的回执快照复核，两个存储之间的并发修改仍可能要到下次读取才可见。

### 独立复测复诊准备回执

在仓库根目录运行以下命令。测试会新建并关闭临时 PostgreSQL、Java 和试点服务，断库恢复只作用于临时库。浏览器依赖见[项目验证说明](../README.md#验证)。

```sh
CONTINUCARE_TEST_RECEIPT_RUNTIME="$PWD/output/timeline-progress" \
    .venv/bin/python -m pytest -q tests_v2/test_reply_task_postgres.py
```

## 近况回执影子账本

每个 PostgreSQL 目标库只对应一个 SQLite 源库。源库按“随访编号和请求号”识别一笔提交。只核对已保存的近况（`recorded`）和患者明确结束的请求（`closed`）。未确定的提交、草稿、护士处理和医生签署均不计入。患者事后更正保留原提交回执。早期近况可能没有提交方式，重放校验与明确标记的普通提交不同，核对时分别计算摘要。

沿用上文的本机 PostgreSQL 和 JDBC 驱动，不需要启动书签服务。在仓库根目录把 `source` 指向本次演练的合成库，默认核对不改目标数据。首次运行缺少记录会返回退出码 1。确认来源后再补齐并复核。

```sh
runtime="$PWD/output/timeline-progress"
driver="$runtime/postgresql-42.7.15.jar"
source=output/timeline-progress/pilot.sqlite
mkdir -p "$runtime/classes"
javac --release 11 -d "$runtime/classes" hospital-java/CheckinReceiptLedger.java
continucare_check_receipts() {
    .venv/bin/python -m continucare_v2.migrate_checkin_receipts "$source" \
        --classpath "$runtime/classes:$driver" --pg-port 15439 --database postgres --user timeline_local "$@"
}
continucare_check_receipts
continucare_check_receipts --copy-missing
continucare_check_receipts
```

Python 在同一只读快照中构造键和记录摘要。Java 只读取这两项 SHA-256 摘要和回执状态。PostgreSQL 不接收近况原文、访问码和明文标识。补齐前若有同键冲突（`conflicts`）或多余记录（`unexpected`），此次不复制。首次建表用事务锁协调多个复制进程，建表完成后释放。每 128 条源记录一批独立提交，只插入缺项。进程中断后可重跑同一命令，按已提交的键继续补齐，无需清空目标库。

退出码 0 表示两次源快照一致，且本次逐项核对无差异。退出码 1 表示有差异或源库回执变化（`source_changed`）。先重查当前来源和剩余缺项（`missing`），不要覆盖冲突。退出码 2 表示核对未完成。核对结果不保证此后新增记录同步。影子账本不接管业务写入，也不能单独还原患者原话。

### 独立复测

```sh
CONTINUCARE_TEST_RECEIPT_RUNTIME="$PWD/output/timeline-progress" \
    .venv/bin/python -m pytest -q tests_v2/test_migrate_checkin_receipts.py
```

测试单独初始化并关闭临时 PostgreSQL，覆盖真实 HTTP 同号并发提交、旧版重放差异、关闭后重放、快照变化、并发建表、批次截断、并行补齐和冲突隔离。未设置该变量时只运行不依赖 PostgreSQL 的测试。

另一次本机演练保留全部空闲长连接时，第 160 个患者登录收到 503，尚未提交近况。改为每次请求后关闭连接，160 位合成患者分 10 批，每位同时提交两次同一请求。320 次提交得到 160 笔近况，32 次更改内容重放和 32 次已关闭请求重放均被拒绝。第二批复制期间终止 Java，核对已提交 128 笔、缺 64 笔。重启 PostgreSQL 后三个进程并行补齐，共插入 64 笔。最终已保存 160 笔、明确关闭 32 笔，192 笔逐项一致。该演练未验证 160 位患者持续同时在线的容量。

## 停止

在各自终端按 `Ctrl+C` 停止 Python 和 Java，再运行下列命令停止 PostgreSQL。数据库留在 `output/timeline-progress/pgdata`，再次启动可读取已有书签。

```sh
"$pg_bin/pg_ctl" --pgdata="$runtime/pgdata" --wait stop
```
