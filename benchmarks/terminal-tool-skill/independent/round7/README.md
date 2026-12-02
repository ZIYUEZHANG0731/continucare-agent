# 医院终端口语第七轮 HTTP 复核

同一组合成医院场景通过真实本机 Uvicorn 回放首轮和一次澄清。首轮只能使用冻结初始上下文。次轮只接收医护对已询问字段的冻结回答。两轮均以准确的业务意图、字段及对应 HTTP 证据计充分作答。支持任意符合合同的预测文件。人工上界使用人工确认的任务标注，通过相同 HTTP 实现取证。

## 成绩

| 预测策略 | 首轮语义与字段完全匹配 | 澄清后语义与字段完全匹配 | 首轮充分作答 | 澄清后充分作答 |
|---|---:|---:|---:|---:|
| 原语料字符检索，冻结主臂 | 7/24 | 6/24 | 0/24 | 2/24 |
| 原语料中文编码器 | 8/24 | 7/24 | 1/24 | 2/24 |
| 扩充语料字符检索 | 8/24 | 7/24 | 0/24 | 1/24 |
| 扩充语料中文编码器 | 7/24 | 6/24 | 0/24 | 1/24 |
| 人工任务上界 | 24/24 | 24/24 | 6/24 | 12/24 |

四臂收到 V716 的新目标后重新判别，全部再次弃答。上表与沿用首轮预测的对照得分一致。V716 首轮应弃答，次轮变为可执行任务，四臂各减少一道语义完全匹配。人工任务上界在明确岗位后按合成病例编号读回当前护士。V723 补了病例编号，仍缺负责岗位。V714 精确匹配原预约回拨登记并读到签名和办结时间。同一时刻的另一条回拨预约没有办结证据。所有评测读取返回 HTTP 200，回放前后 SQLite 逻辑摘要一致。响应摘要和字段证据指针由执行器写到本地报告。

## 边界

- 冻结场景为部分未明目标标记允许追问。该提示属于实验设定。一道补全目标的合成答复由各臂冻结后重新判别。对于其它缺失字段，表单只接收被问及且旁册可提供的值。人工任务上界使用标注作为正确任务输入，衡量当前上下文与执行器所能提供的充分答案。
- 病例、回执、回拨选择器以显式合成映射绑定。当前接手人需要医护明确岗位，或从同时查看的原交接回执中定位对应岗位。医护不知道或拒绝回答、预测无效、输入缺失和部分字段读回都有各自的报告字段。
- 班次窗口需要精确的起止和观测时间。案例编号通过只读的精确 POST 查询核验。回拨可见性读班次窗口，办结读 `c45dbf4` 加入的原预约回拨登记，逐条关联预约 ID。表单具备执行条件计为 `form_ready`。语义正确且所有请求字段有证据才计为 `fully_answered`。
- 评测库为一次性合成库。SQL 摘要在种子准备后记录。评测阶段只调用白名单 localhost 读入口。
- 本轮只覆盖 24 条合成病区口语以及一次模拟澄清。回放使用本机应用和合成 FHIR 夹具，不连接真实医院系统。题面公布后适用于回归复验，未见评估需重新冻结独立题面。

## 复跑

从仓库中的本目录运行。HTTP 复验使用 CPython 3.13.3 和 [原预约回拨登记版本 c45dbf4](https://github.com/ZIYUEZHANG0731/continucare-agent/commit/c45dbf43c1e7c6f277b6ac83193e7c9774efb451) 的应用及既有 Round 2 夹具。四组冻结预测 `seventh.json` 已包含在本目录，可从 [案例检索实验](../../intent/case-retrieval/README.md) 独立生成。执行器按 SHA-256 核对题面和上下文旁册。

```sh
ROUND7=$(pwd)
REPOSITORY=$(git rev-parse --show-toplevel)
shasum -a 256 -c SHA256SUMS
RUN=$(mktemp -d)
mkdir "$RUN/app"
git -C "$REPOSITORY" archive c45dbf43c1e7c6f277b6ac83193e7c9774efb451 > "$RUN/app.tar"
tar -xf "$RUN/app.tar" -C "$RUN/app"
cp "$ROUND7"/*.py "$RUN/"
python3 -m venv "$RUN/venv"
PYTHON="$RUN/venv/bin/python"
"$PYTHON" -m pip install -r "$ROUND7/requirements.txt"
cd "$RUN"
export PYTHONPATH="$RUN/app"
"$PYTHON" -m unittest -v verify_round7
```

从同一个临时目录运行三组回放。依赖安装完成后只需本机回环网络。

```sh
QUESTIONS="$ROUND7/terminal-holdout-v701-v724.jsonl"
CONTEXT="$ROUND7/terminal-holdout-v701-v724-context.jsonl"
PREDICTIONS="$ROUND7/seventh.json"
"$PYTHON" round7_http.py --questions "$QUESTIONS" --context "$CONTEXT" \
  --human --output human.json
"$PYTHON" round7_http.py --questions "$QUESTIONS" --context "$CONTEXT" \
  --arms-deck "$PREDICTIONS" --clarifications-out elicited.jsonl --output held.json
"$PYTHON" adapt_clarification.py --initial "$PREDICTIONS" --input "$ROUND7/clarify-input.json" \
  --predictions "$ROUND7/clarify-output.json" --elicited elicited.jsonl --output reclassified.json
"$PYTHON" round7_http.py --questions "$QUESTIONS" --context "$CONTEXT" \
  --arms-deck "$PREDICTIONS" --after-arms reclassified.json --output rejudged.json
"$PYTHON" "$ROUND7/check_summary.py" "$RUN"
```

`asked-and-supplied.jsonl` 保留首轮实际询问和旁册中提供的回复，`after-arms-adapter.json` 保留与该次回复关联的适配预测和输入摘要，`summary.json` 保留原始结果摘要。重新生成的回复字段顺序和临时库对象编号可能变化。复验脚本比较澄清值、预测合同、状态、指标和各次回放前后的库摘要。

用 `--initial-predictions` 和可选 `--after-predictions` 可评估一个策略，采用 JSONL，每行提供 `id`、`family`、`fields`。四臂形式采用 `arms.*.cases[]`，每行包含 `id` 和 `predicted`，后者使用相同的 `family` 和 `fields`。未知或重复编号会中止回放。只有回复实际补充了字段时才使用该题的第二轮预测。输出报告可核对 HTTP 状态、路径、响应大小和摘要、字段证据路径、两阶段数据摘要和执行原因。

## 来源与许可

- 回放使用的脚本、旁册、合成案例和应用适用仓库声明。 [仓库声明](../../../../NOTICE.md)
- HTTP 依赖按各自上游许可安装。 [HTTPX](https://github.com/encode/httpx/blob/master/LICENSE.md)，[Starlette](https://github.com/Kludex/starlette/blob/main/LICENSE.md)，[Uvicorn](https://github.com/Kludex/uvicorn/blob/main/LICENSE.md)，[Segno](https://github.com/heuer/segno/blob/master/LICENSE)
