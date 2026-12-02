# 第五、六轮病区口语到终端事实回放

每轮 32 条合成病区口语，四类各八条。预测只保留类型和请求字段，解析失败保留为 `null`。每条预测在同一个隔离工作情景传给冻结的强静态读取器，用普通终端身份经本机 HTTP 核对业务动作产生的证据。金标上界使用同一读取器和情景，辨别解析、界面上下文和工具证据各自的缺口。

| 口径 | 基座 | 原始训练 | 扩充训练 | 正确类型和字段上界 |
| --- | ---: | ---: | ---: | ---: |
| 第五轮严格 JSON | 0/32 | 0/32 | 0/32 | 26/32 |
| 第五轮固定前缀处理诊断 | 0/32 | 9/32 | 9/32 | 26/32 |
| 第六轮严格 JSON | 0/32 | 17/32 | 12/32 | 24/32 |

第五轮的固定前缀处理是预登记诊断，保留严格主分。第五轮界面上下文先于逐题预测查看冻结。第六轮约束的是 JSON 输出格式，口语集预先冻结，界面上下文在推理输出生成后、逐题预测未读时冻结。绑定者当时已知道聚合解析准确率和误派次数，报告显式记录这一限制。

第六轮原始训练与扩充训练分别有 12/24 和 8/24 个事实请求完全解决。含合宜弃答完整处置分别为 22/32 和 15/32。扩充训练在两条应弃答请求上选了业务类型，运行器因为缺少绑定而未发出对应读请求。报告同时列出上下文、工具空缺和真实读取成本。工具读取能力属于冻结的强静态策略，微调只影响解析。

## 本地复跑

在含冻结 Git 对象和现有终端评测的项目根目录，用项目依赖环境运行。工作目录和结果文件可放在新的临时目录。

```sh
suite=benchmarks/terminal-tool-skill
run_dir="$(mktemp -d)"
python "$suite/tools/replay.py" --mode prepare --work "$run_dir/terminal"
for round in 5 6; do
  python "$suite/independent/round$round/terminal_e2e$round.py" \
    --candidate "$run_dir/terminal/v2" \
    --ward-base "$run_dir/terminal/v1/benchmarks/terminal-tool-skill" \
    --prediction-dir "$suite/independent/round$round/predictions" \
    --output "$run_dir/round$round.json"
  cmp "$run_dir/round$round.json" "$suite/independent/round$round/report.json"
done
```

`prediction-provenance.json` 区分独立评估时核过的私有原始产物摘要和这里可验证的精简预测摘要。预测复跑需要受控标签和匿名业务证据。运行过程在本地生成临时授权并退出后清理，发布文件只携带预先声明的字段、合成状态和匿名评分。
