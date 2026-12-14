# 医院端本地负载对照

用同一组全新合成病例对照两个代码目录。脚本在新建的系统临时目录里签发合成随访，复制活动数据库，再通过应用自己的备份入口生成停止恢复库。终端、医生、护士各走真实登录和 HTTP 读入口。单进程 Uvicorn 监听回环地址。运行结束自动清理合成库，结果以 JSON 写到标准输出。

需要能导入此仓库、项目服务依赖及 `httpx` 的 Python 环境。两个代码目录均需包含计划签发登记入口。以下命令从含脚本的仓库根目录运行，`BASELINE_CHECKOUT` 指向待比较的代码目录。

```sh
PYTHONPATH=. python benchmarks/hospital/workbench.py \
  --baseline "$BASELINE_CHECKOUT" --candidate . \
  --cases 100 1000 3000 --repeats 20
```

单独观察真实每 5 秒轮询和后台调度写入，交换顺序可做第二次对照。

```sh
PYTHONPATH=. python benchmarks/hospital/workbench.py \
  --baseline "$BASELINE_CHECKOUT" --candidate . \
  --cases 3000 --repeats 12 --polls 8 --candidate-first
```

- `home` 与 `conditional` 记录每个角色的 p50、最近秩 p95 和响应正文长度。条件请求的零字节正文可与完整队列构造次数对照。
- `active_register` 和 `stopped_register` 核对同一份包含 13 版签发历史的病例。
- `stopped_register_sql` 记录恢复库短号查找的实际 SQLite 计划和 VM 步数下界。计数粒度为 100，读数 0 表示不足 100 步。
- `terminal_full_projections` 统计此档所有终端首页、条件请求和五秒轮询中实际执行完整构造的次数。预读首页计入一次。保留真实后台调度，因此条件请求也可能需要构造。
- 本机回环测试覆盖同一医护组拥有所有合成病例的情况。使用相同机器和依赖对比两版。小样本 p95 接近单次最慢值，真实病区量、网络和并发写活动需要独立评估。

## 三千份随访的终端名册

[并发回放](roster_burst.py)通过项目命令行在本机启动单个服务进程，启用 `--pilot-bounded-http`。每次运行都新建临时数据库，生成 3,000 份纸面计划。医生和护士各 120 人，每人负责 25 份。再加 12 个医院终端账号和 3,000 个患者账号，全部经 HTTP 登录，核对同一数据库内的 3,252 个有效会话。

从上述会话中选 120 个不同账号同时发起一批请求。24 位医生和 24 位护士各读自己的队列，12 台终端各读 3,000 行工作清单，48 位患者打开自己的计划，另 12 位尝试打开其他患者的计划。逐份核对角色、分工和候选医护。最后一组预期返回 404。关停服务后再核对首次打开记录是否恰好落在这 48 份计划。

```sh
.venv/bin/python -m benchmarks.hospital.roster_burst --smoke
.venv/bin/python -m benchmarks.hospital.roster_burst
.venv/bin/python -m benchmarks.hospital.roster_burst --legacy
```

`--smoke` 用 12 个账号、10 个请求核对流程。默认请求和浏览器一致，发送 `X-Continu-Roster: shared`。每份终端响应只附带一次当前可接手的在岗医护名单。纸面病例以 `null` 引用它。院内病例保留逐档授权数组，空数组表示无人获授权。旧客户端不发该请求头时，每行仍提供完整候选数组。两种响应各自校验缓存标识。

`--legacy` 只切换当前代码的返回格式，仍有本版数据库优化。响应体字节数只累计完整收到的终端正文，比较大小时要核对成功数。读取超时为 12 秒，按客户端连续等待数据的时间计算。脚本只打印汇总，任一检查未通过时退出码非零。这是本机单次混合请求测试，未模拟持续写入、多机网络、真实院内数据或 3,252 个并发请求。

把同一份脚本放入旧提交 `021cefb` 的对应目录并运行 `--legacy`，3 个终端返回完整清单，9 个读取超时。其余 108 个请求符合预期。新版保留逐行格式时也能读完 12 份清单。下表只比较新版两种返回格式，各跑一轮。下表的字节数为 12 份完整终端响应的正文总和，未启用终端 gzip。

| 返回格式 | 核对通过 | 完整终端清单 | 正文字节数 | 首次打开记录 |
| --- | ---: | ---: | ---: | ---: |
| 逐行返回候选人 | 120/120 | 12/12 | 330,971,198 | 48/48 |
| 共享纸面计划名册 | 120/120 | 12/12 | 28,780,200 | 48/48 |

正文减少 91.3%。两轮各自重新生成同分布病例，响应中编号和时间戳可能不同。对照只说明这类清单的体积变化。首轮定位问题时的超时情况见[迭代记录](../../docs/iterations.md#3252-个会话中同时打开-120-个工作区)。

## 在浏览器查找病例

在安装了项目开发依赖与 Playwright Chromium 的环境运行。脚本创建 3,500 个合成病例，在终端输入随访编号，在医生和护士入口输入姓名。它记录首次匹配行出现的耗时、返回字节和实际轮询请求。第二轮可用 `--baseline-first` 交换运行顺序；普通首屏请求单独记录。

```sh
PYTHONPATH=. python benchmarks/hospital/desk_search.py --baseline "$BASELINE_CHECKOUT" --candidate . --output "$RESULTS_JSON" --repeat 4 --poll-ms 10500
```

## 来电已能说清签发版次

在移动 Chromium 中，合成登记有 43 个签发版次。医生、护士和医院终端都从正常界面查第 1 版。原来各需 5 次查询或翻页，指定版次后各只需 1 次。响应正文由 5,311 字节降至 244 字节，按病例定位和按版次读计划这两类 SQL 也各由 5 次降到 1 次。查不存在的第 44 版只读一次并显示无该版。签发时间带上海年份，覆盖跨年。结果来自手机触控视口模拟，未计字段输入和人工阅读时间。[原版](evidence/plan-register-baseline.json) · [精确查询](evidence/plan-register-exact.json)

## 从交班时段回到原随访

默认首页仅传首批病例的两个候选在 3,500 例合成库中都加快了首屏交班与按号定位。按负责人筛选后完成交班的独立复测中，受限候选的 p50 从 628 毫秒升至 692 毫秒，两轮合计只在 9/24 个配对任务中更快。这个候选留作对照。[全量试验和复跑](first-page/README.md)

在「按时间看签到与回拨」中，终端已经知道目标的完整随访编号。现在打开原随访和核对本次交接后只读取指定病例，返回时并行更新时段和重新呈现的队列。在同样规模的病区，按两种顺序执行 72 次完整任务。正常交班、保存回包中断后核对和原病例已离开队列三个场景分别在 12/12、12/12、11/12 个配对任务中更快。完整任务的 p50 分别从 1,133、1,127、917 毫秒降至 743、818、749 毫秒。正常与中断路径的响应正文从约 9.18 MB 降至 3.06 MB。每条流程多了一次 API 请求，返回队列这一步的中位等待增加约 0.29 至 0.32 秒。[72 次逐项计时与返回状态](evidence/shift-window-3500.json)

### 复跑两个入口

从具有完整 Git 提交历史的项目根目录运行。基线使用已复核的资料。将应用开发环境放在 PATH，并安装 Playwright Chromium。

```sh
repo=$PWD
work=$(mktemp -d)
python benchmarks/replay_checkout.py 139a9c0431113b361040c648c30eae39f15ba693 "$work/base"
(cd "$work/base" && PYTHONPATH=.:tests_v2 python "$repo/benchmarks/hospital/plan_register_lookup.py" baseline)
PYTHONPATH=.:tests_v2 python benchmarks/hospital/plan_register_lookup.py exact
PYTHONPATH="$work/base:$repo/benchmarks/hospital" python benchmarks/hospital/shift_window_workflows.py \
  --baseline "$work/base" --candidate "$repo" --repeats 6 > "$work/shift.json"
```

签发登记的复跑会打印各角色的请求和查询计划。交班回放从同一个合成库复制出各自的测试库，换序操作并核对真实交接回执与 SQLite 最终接手人。结果是本机回环测量，院内网络和人员操作时间仍待实测。

同一病例在回拨办结的前后分别做正式备份，在断网 Linux 容器恢复、签发新计划，再将新备份返回 macOS。两个系统使用不同 SQLite 版本。可逐项核对原登记和恢复后的新签发。[跨系统备份复跑](portable-backup/README.md)

普通服务启动在高峰时可能先受到 Uvicorn 的连接上限制约。120 个活跃角色的两轮回放中，试用有界排队后全部业务完成，读写尾延迟仍超出本机参考线。不同启动口径的结果分别保留。[默认与可选排队](cli-capacity/README.md) · [应用进程数与写锁](worker-capacity/README.md) · [真实丢回执和原号重试](cli-admission-tcp/README.md)

在随后集成版本的普通 CLI 中，60 角色三轮完成 180/180 次工作流，另验有界排队与 gzip、旧会话、在线备份同时可用。[集成复跑](cli-capacity/integration/README.md)

## 时间线书签并发与重启

从仓库根目录运行。第二条命令需要先[启动 Java 与 PostgreSQL](../../hospital-java/README.md)，请使用独立的合成数据库。

```sh
.venv/bin/python -m benchmarks.hospital.timeline_burst
.venv/bin/python -m benchmarks.hospital.timeline_burst --progress-url http://127.0.0.1:18791/timeline-progress
```

脚本创建 6 名医生、6 名护士与 120 名患者，以 `--pilot-bounded-http` 启动本机试点。患者逐个登录，随后并发打开时间线，再并发保存书签。重启 Python 服务后重新登录，并发核对每个人的原版本。三段应各完成 120 次。SQLite 模式本地有 120 条书签，Java 模式本地应为 0 条。医护账号只用于准备随访，测量范围限于患者端的分批请求。
