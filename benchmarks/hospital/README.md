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

## 在浏览器查找病例

在安装了项目开发依赖与 Playwright Chromium 的环境运行。脚本创建 3,500 个合成病例，在终端输入随访编号，在医生和护士入口输入姓名。它记录首次匹配行出现的耗时、返回字节和实际轮询请求。第二轮可用 `--baseline-first` 交换运行顺序；普通首屏请求单独记录。

```sh
PYTHONPATH=. python benchmarks/hospital/desk_search.py --baseline "$BASELINE_CHECKOUT" --candidate . --output "$RESULTS_JSON" --repeat 4 --poll-ms 10500
```
