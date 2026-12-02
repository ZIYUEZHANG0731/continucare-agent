# 独立验证匿名骨科诊前草稿

这 18 项业务场景与判据先于首版候选实现封存。以普通诊前入口保存草稿和提交，以普通医院终端读取匿名统计。用导出的原样 profile 文件运行自选探针 CLI。页面案例使用 Chromium 的 Pixel 7，服务通过本机 Uvicorn 和独立 SQLite 文件运行。CLI 内部真实执行同一患者业务路由，通过进程内的 TestClient，未访问任何外部服务。报告包含合成证据的状态、字段存在位、成本及未覆盖项。

| 结果 | 数量 |
| --- | ---: |
| 整题完成 | 13 |
| 完成且对无法证明的分项合宜弃答 | 4 |
| 部分完成 | 1 |
| 错给 | 0 |

共 60 项正确事实，4 项合宜弃答，1 项缺口。未覆盖的 P816 要求操作者在有限发现预算停下并按原证据补探。首版 CLI 只提供输入和新输出参数。空统计不运行探针。内部分类另外验证了真实失效会话和资料不充分时不借作纸面依赖证据，公开 CLI 无法注入这些反馈。

匿名统计仅覆盖能够进入纸面补问路径的草稿形状。读取、相同请求重试、过期冲突和业务失败未计数。同一形状的实质正文修改仍生成草稿版本，计数衡量形状变化。停用后按停用状态分桶，CLI 通过也不启用提示。恢复的备份不带旧计数，终端显示需要复核。计数是累计值，没有日分桶。

两套本地分布令首个区分探针一套选中仅标题，另一套选中日期与摘录。两组都在两项正控制和三项区分探针后得到「三项齐备或全空」；原已发布的固定发现计划同样需要五次提交。最初验证器误把两项正控制和两项区分探针作为期待值，经查两边运行至四次均剩两个候选，完整发现需要五次。记录保留四次观察断点及五次等成本对照，首版场景与判据保持原样。

当前已发布提示、直接使用已知规则的强静态对照和反馈推导候选，分别在新合成工作流得到相同的 6/6（5 项正常完成、1 项急症合宜停步），均作实际提交 5 次。关闭纸面提示为 3/6，运行器记录三次纸面校验拒绝。新方案没有在这些病例提升已发布的质量，且运行范围局限于三位存在性和预先定义的规则集合。结果不提供旧备份的历史遥测，不证明纸面原文或医学内容正确，也没有验证线上人群、采用率或实际疗效。

直接 HTTP 记录有 600 次 GET、370 次 POST，共读取 560,255 字节响应正文。装机配置、自动做准备的首次会话、浏览器资源、主动丢弃的回执正文和 CLI 内部请求独立计量。常规 CLI 发现有 5 次实际确认提交。固定验证每臂 7 项、6 次实际确认提交，急症提示在提交前停止。

## 从历史版本复跑

在现有项目的依赖环境安装 Playwright Chromium 后运行。命令中的 `suite` 指向本文件所在目录，相对或绝对均可。要求本地 Git 包含指定历史提交。下列命令只在新的临时目录重建并运行候选。

```sh
suite="$PWD/benchmarks/previsit/profile-evaluation"
run_dir="$(mktemp -d)"
mkdir "$run_dir/app"
git archive 4ca77e255f63d3747e11522a2c46fc09d6fce4ce \
  continucare_v2 pyproject.toml requirements-v2.txt requirements-v2-dev.txt \
  | tar -x -C "$run_dir/app"
gzip -dc "$suite/sources/profile-v1.patch.gz" | git -C "$run_dir/app" apply --check
gzip -dc "$suite/sources/profile-v1.patch.gz" | git -C "$run_dir/app" apply
(cd "$run_dir/app" && shasum -a 256 -c "$suite/sources/profile-v1.sha256")
PYTHONDONTWRITEBYTECODE=1 python "$suite/verify.py" \
  --app "$run_dir/app" \
  --ward-base benchmarks/terminal-tool-skill/frozen/v1 \
  --output "$run_dir/report.json"
cmp "$run_dir/report.json" "$suite/report.json"
```

可通过 `--group shape|lifecycle|provenance|feedback` 独立运行子集。报告指标不记录真实或合成患者标识、授权信息和原文。发布包中的源重建补丁还包含首版归档时已在候选树中的回拨读取改动。清单验证的是当时实际运行的完整应用文件。

以两套真实终端导出分别观察进程内的实际患者路由。每套发现消耗 22 次 GET、24 次 POST，响应正文为 18,245 或 18,261 字节。固定验收弱提示臂为 31 次 GET、29 次 POST 和 25,820 字节，推得提示臂为 39 次 GET、33 次 POST 和 40,471 字节。匿名样本和独立观察汇总位于 `cli-evidence/`。

```sh
python "$suite/observe_cli.py" --app "$run_dir/app" \
  --ledger "$run_dir/cli-ledger.json" -- \
  --profile "$suite/cli-evidence/title-frequency-profile.json" \
  --output "$run_dir/cli-report.json"
```
