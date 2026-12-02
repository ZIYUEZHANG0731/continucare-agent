# 普通 CLI 有界准入的集成复核

从 `4c75f581a738862a279b3076c0f69e26149ca868` 的 Git 归档应用冻结的 `admission.patch`。补丁 SHA-256 为 `d2ed58c0b4252f722f19aa7df0a915d49a5b1824f282910fd4a6cdd49b78a7b9`。应用和设备从项目普通 `python -m continucare_v2 --pilot` 入口运行，每次使用新的本机回环地址和临时 SQLite。

## 60 角色容量

开启 `--pilot-bounded-http`。复用正式 shift-peak 回放，60 个活跃角色、300 个背景合成病例、三轮与 5 秒真实 HTTP 轮询。与前一轮 60 角色候选完全相同的分母为 830 个计时 HTTP、180 个工作流程、108 个轮询会话和 36 个独立患者报告。四项均全部完成。

41 个报告 POST 包含原协议规定的 5 次同号重放，全部收到匹配的 201。36 个原请求号在压力结束后分别查询回执，均返回 `recorded`，SQLite 各有且仅有同一条记录。没有并发、准入、SQLite 503 或传输错误。通常业务读 p95 为 608.04 ms，写 p95 为 1445.05 ms。登记、版本和权限复核与 SQLite 完整性均通过。[完整统计](evidence/peak60.json) · [逐笔报告账本](evidence/peak60-report-ledger.json.gz)

从发布目录复跑，仍是 830 次 HTTP、180/180 个流程、36 份原号唯一。读、写 p95 分别为 788 和 1565 ms。独立组合复测中，压缩响应大小从 1617 B 变为 1619 B，其余观测一致。[打包后复跑](evidence/package-replay.json)

这是候选新版本的集成复测。60 角色部分使用默认编码；未重新执行 120 角色或压力下的浏览器与备份对照。

## gzip、会话和备份

单独用 32 个合成病例起普通 CLI，开启有界准入和 `--pilot-terminal-gzip-level 1`。终端响应从 26,609 B 降为 1,617 B，解码后业务内容和弱 ETag 一致。条件读取返回 304 零正文。Chromium 的桌面终端实际收到 gzip 并显示工作台，390 px 手机正常显示原病例，非终端读保持 identity。普通 CLI 签发的两种会话在重新启用旗标后依旧读取原库，错误演员头返回 401。

两项旗标生效时，单独通过普通 CLI 的操作员入口备份正在使用的合成库。源会话继续返回 200。备份完整性通过、外键异常为零、会话表为空，旧病例处于停用状态。把备份另启服务并开启同样旗标后，旧终端和患者会话各返回 401。该组合只有一次轻量功能检查，分母独立于上面的 60 角色回放。[组合收据](evidence/combo.json)

## 复跑

设置 `APP_REPO` 为仓库绝对路径，`CLI_HARNESS`、`WORKER_HARNESS` 分别指向已发布的 `benchmarks/hospital/cli-capacity` 和 `benchmarks/hospital/worker-capacity`。从本收据目录运行，需 CPython 3.13.3 与本机 Chromium 浏览器运行件。

```sh
RECEIPT=$(pwd)
RUN=$(mktemp -d)
shasum -a 256 -c SHA256SUMS
mkdir "$RUN/app"
git -C "$APP_REPO" archive 4c75f581a738862a279b3076c0f69e26149ca868 > "$RUN/source.tar"
tar -xf "$RUN/source.tar" -C "$RUN/app"
(cd "$CLI_HARNESS" && shasum -a 256 -c ADMISSION.sha256)
gzip -dc "$CLI_HARNESS/admission.patch.gz" | git -C "$RUN/app" apply -
python3.13 -m venv "$RUN/venv"
PYTHON="$RUN/venv/bin/python"
"$PYTHON" -m pip install -r "$WORKER_HARNESS/requirements.txt" playwright==1.65.2
"$PYTHON" -m playwright install chromium
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$PYTHON" "$RECEIPT/replay_current.py" \
  --archive "$RUN/app" --output "$RUN/peak60" --cli-harness "$CLI_HARNESS" --worker-harness "$WORKER_HARNESS"
PYTHONDONTWRITEBYTECODE=1 nice -n 10 "$PYTHON" "$RECEIPT/check_cli_combo.py" \
  --archive "$RUN/app" --output "$RUN/combo" --cli-harness "$CLI_HARNESS" --worker-harness "$WORKER_HARNESS"
```

收据不包含会话令牌、访问码、数据库或调试日志。
