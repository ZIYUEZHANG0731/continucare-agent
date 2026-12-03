# 交班助手第二轮独立验收

先封存 1 条已知纠错、3 条口语留出和 6 条干扰控制，再运行基线和候选。封存 SHA-256 为 `f1ee0465361c5e69f36a5eda228382ea737fee2cf09538eb27e82070efa77597`。所选病例和邻病例各有 1 个开放随访待办和 1 笔已发生的交接原件。当前指派的护士不可用，另有合资格护士。

使用普通登录、真实 Uvicorn 端点和 Chromium 终端。逐条比对 HTTP 回执选源、实际证据函数调用、传入范围，以及合成待办或原件的标识。对照覆盖无关物品、另一位患者、既往原件、直接改派、缺病例和缺班次。在监听的业务表上记录写入尝试，再比较业务状态。报告不保存独立数据库、随访编号或登录访问码。

## 基线 2043e56

| 项目 | 结果 |
| --- | --- |
| 已知纠错 | 0/1，请求澄清。 |
| 独立留出 | 1/3。前两条请求澄清，第三条只读所选病例的当前待办。 |
| 干扰控制 | 5/6。历史对照请求澄清，应查所选病例的既往原件。 |
| 公开发行正对照 N02 | 1/1。通过已验证纠错资产找到所选病例的待办。 |
| 范围、写入和浏览器 | 全部实际证据读取与声明来源、显式范围一致，排除邻病例。监测业务表无写入尝试，前后状态一致。Chromium 复现三条独立留出、历史对照和公开正对照。 |

## 复跑

在仓库根目录使用已安装项目依赖的虚拟环境。 `--browser` 可重复，需已安装 Playwright Chromium。 `--checkout` 指定待测应用副本，无论基线还是候选都使用相同验收脚本。

```bash
check_dir=$(mktemp -d)
route_dir=benchmarks/ward-handoff/route-learning
runner="$route_dir/second-round/independent/verify.py"
.venv/bin/python -B "$runner" \
  --public-feedback "$route_dir/novel-correction.json" \
  --browser observed-01 --browser blind-01 --browser blind-02 \
  --browser blind-03 --browser control-01 --browser control-02 \
  --browser control-03 --browser control-04 --browser control-05 \
  --browser control-06 --browser public-N02 \
  --output "$check_dir/http.json"
```

门禁仅可读取已知纠错和第一条留出。使用 `--write-feedback "$check_dir/feedback.json"` 单独导出该门禁输入。其余两条留出和干扰控制只用于独立验收。

## 冻结候选 cd8a44a

默认资产 `ward-question-routes/3-86877f40c7cd` 在冻结集上复现基线分数。已知纠错 0/1，三条口语留出 1/3，干扰控制 5/6，公开 N02 正对照通过。历史对照仍请求澄清，未查到应读的原件。所有 HTTP 及 Chromium 回执均排除邻病例。证据调用与回执声明一致，实际访问范围与显式输入一致。监测业务表未发现写入尝试，前后业务状态相同。基线和候选均在 Chromium 普通终端逐条核对全部 11 项。

## 独立学习门禁

以冻结候选的默认资产为基底，向门禁交付已知纠错和第一条留出。离线回归在拟合前后均为 18/21。学到的候选对已知纠错和门禁留出仍只请求澄清，无证据调用。门禁以退出码 1 拒绝，未写出制品。另两条留出及全部干扰控制从未交付门禁。重启默认候选源文件与制品后，真实 HTTP 及 Chromium 全量复测回执和门禁前逐字节一致。复测 SHA-256 记录在 `post-rejection-receipt.json`。

在仓库根目录以默认资产为基底运行门禁。要复测其他候选，将 `candidate_root` 设为该版本的完整源码目录。

```bash
candidate_root="$PWD"
candidate_routes="$candidate_root/benchmarks/ward-handoff/route-learning"
.venv/bin/python -B "$runner" --write-feedback "$check_dir/feedback.json"
PYTHONPATH="$candidate_root" .venv/bin/python -B "$candidate_routes/ablate.py" \
  --base-model "$candidate_root/continucare_v2/data/ward_question_routes.json" \
  --feedback "$check_dir/feedback.json" --candidate-model "$check_dir/fitted.json" \
  --output "$check_dir/gate.json"
```
