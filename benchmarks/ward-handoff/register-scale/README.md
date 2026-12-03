# 交班登记查询规模对照

在独立临时 SQLite 库中，120 个合成病例在连续 34 天内交班 24,000 次。23,970 笔有交班签署，10 笔旧交班仅有同一原请求关联的回拨时间，20 笔没有可核时间。病例由正常签发入口创建，交班历史批量装载，查询经过正常终端角色校验。

| 查询 | 核对结果 | 优化前首页 / 第二页 p50 | 优化后首页 / 第二页 p50 |
| --- | --- | --- | --- |
| 单病例全部历史 | 200 条，20 页，含 1 笔无可核时间的旧项 | 4.13 / 4.07 ms | 3.29 / 3.71 ms |
| 北京时间 10 月 9 日 16:00 至 17:00 | 30 条，3 页，另有 20 笔无法归入班次 | 72.85 / 50.74 ms | 14.06 / 14.22 ms |

SQLite 3.49.1，每页计时 9 次，含打开读取事务、鉴权和读取时间来源。生成器在 Python 中构造预期记录，逐页比对完整原请求号、来源、序号、游标和未知时间总数。上述耗时来自本机单读者运行，未测网络、浏览器、并发写入或既有大库首次建索引耗时。

原查询按交班顺序扫描，逐行合并两种日期后才判断班次。改后先按签署与回拨时间分别做索引范围查询，再按交班主键取原件。两种来源同时存在时以签署为准。无时项计数先按主键排除有可核时间的记录，再核对历史版次与当前医院、患者归属。全院未知项计数仍需扫描实际交班索引，历史更长时耗时会增长。两份 JSON 保留完整查询计划和计时结果。

在仓库根目录运行当前查询。可用 `--rows 10000` 至 `--rows 30000` 改变规模。

```sh
.venv/bin/python benchmarks/ward-handoff/register-scale/measure.py
```

在临时副本复跑优化前查询。两次运行使用相同的生成规则和预期算法。

```sh
root_path="$PWD"
trial_dir=$(mktemp -d)
mkdir -p "$trial_dir/benchmarks/ward-handoff"
cp -R continucare_v2 "$trial_dir/"
cp -R benchmarks/ward-handoff/register-scale "$trial_dir/benchmarks/ward-handoff/"
(
    cd "$trial_dir" &&
    git apply benchmarks/ward-handoff/register-scale/baseline.patch &&
    "$root_path/.venv/bin/python" benchmarks/ward-handoff/register-scale/measure.py
)
```
