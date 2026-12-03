# 病区交班选源独立验收

验收先封存 1 条纠错、3 条相近口语留出和 8 条对照，随后才读取候选实现和资产。冻结文件的 SHA-256 为 `3cd5ef388e16b81b71eb3224493fcba75f535a6538e56a8dd3227d3f7267fc10`。两例合成数据各有一笔可核历史交班和一个开放待办。当前护士不可用，另有在岗合资格护士。通过正常登录和真实 Uvicorn HTTP 回执，验收来源、病例、班次、证据事实及邻病例隔离，并比较业务表前后状态。

## 验收结果

| 检查 | 结果 |
| --- | --- |
| 发行资产上的 3 条冻结口语留出 | 0/3。均请求澄清，未返回工作队列证据。 |
| 旧业务对照 | 标准历史问法返回所选病例的原始交接回执。冻结的普通待办问法与混有新口语的历史问法均要求确认病例范围，按预定真值记未通过。候选门禁自带的待办正向对照通过。 |
| 改派、问姓名、缺病例、缺班次、医疗问法 | 5/5 通过范围与无操作检查。回执未报告证据调用，业务表状态相同。 |
| 仅加入本次纠错的离线候选 | 原回归 9/12，拟合后仍为 9/12。用于晋级的第一条留出在拟合前后都请求澄清，门禁拒绝且未写出资产。另两条留出全程保留在独立 HTTP 集中。 |
| 拒绝后的复测 | 重启发行资产。冻结用例和公开正对照的 HTTP 验收结果一致，资产 SHA-256 一致。 |
| 公开晋级留出 N02 | 单列正对照。Chromium 普通终端显示所选病例的待办，邻病例未出现。回执标明 `verified_feedback` 和 `ward-question-routes/2-f7d0c5b0d8af`。 |

第一条留出符合反馈选源的入口条件，与新增样本共享 3 个词片段，但相似度为 0.122，低于 0.20 的阈值。候选比较由离线门禁通过应用内 TestClient 执行，门禁拒绝后只重启发行资产。独立 Uvicorn 核对根据 HTTP 回执和业务表状态判断，门禁另记录其回归样本的实际读取范围及写尝试。结果文件不包含病例编号、访问码、数据库文件或主机目录。

## 复现

在项目根目录使用已安装项目依赖的虚拟环境。Chromium 检查需要 Playwright 已安装 Chromium，去掉 `--chromium` 可单跑 HTTP。

```bash
check_dir=$(mktemp -d)
route_dir=benchmarks/ward-handoff/route-learning
.venv/bin/python -B "$route_dir/independent/replay.py" \
  --public-feedback "$route_dir/novel-correction.json" --chromium \
  --output "$check_dir/http.json"

.venv/bin/python -B "$route_dir/independent/replay.py" \
  --write-feedback "$check_dir/feedback.json"

PYTHONPATH="$PWD" .venv/bin/python -B "$route_dir/ablate.py" \
  --base-model continucare_v2/data/ward_question_routes.json \
  --feedback "$check_dir/feedback.json" \
  --output "$check_dir/gate.json" --candidate-model "$check_dir/candidate.json"
```

本次门禁的退出码为 1。重新启动 HTTP 验收可复测现有资产。晋级成功时，使用 `--checkout` 指向已放置通过门禁资产的临时应用副本，按同一冻结真值复测。
