# ContinuCare 病区终端可复跑评测

本包保存两代只读工具策略的冻结源码、训练产物、自建留出、独立封存复测以及第三轮真实 HTTP 端到端重放。每个实验使用合成业务状态、普通合成终端授权和本机 Uvicorn。第三轮读取已有的结构化模型输出，不运行模型。第三轮复用 [盲评报告](intent/v1/blind.json) 和 [原口语留出](intent/v1/independent.jsonl)。报告记录字段状态、只读接口类别、HTTP 状态和正文尺寸。当前尚未运行的盲集单独管理。

## 策略和证据

| 实验 | 预先手写的强静态专家 | 轨迹上选出的策略 | 原问题完整度或成本 |
| --- | --- | --- | --- |
| V1 自建留出 | 68/68，76 读，51,394 B | 相同 | 普通 UI 路径也是 68/68，94 读，1,154,190 B |
| V1 独立八题 | 合同 8/8、完整 2/8，7 读，5,658 B | 相同 | 普通 UI 对照合同 8/8、完整 2/8，10 读，10,731 B |
| V2 自建留出 | 26/26，37 读，34,479 B | 相同 | V1 适配为 2/26，24 读，14,849 B |
| V2 独立十五题 | 合同 12/12、完整 11/13，16 读，15,955 B | 相同 | V1 适配合同 2/12、完整 2/13，8 读，6,418 B |
| 第三轮口语端到端 | 执行器始终使用 V2 强静态专家 | 不替换执行器 | 问题解决 2/24、1/24、4/24，分别对应初始、手写和反思提示。同样上下文下，正确意图与字段的上界为 16/24 |

强静态专家是实验前由接口知识编写的对照。学得策略是从有限只读备选中，用合成训练轨迹选出的规则。其独立留出与手写专家在可核事实、弃答与成本上持平。第三轮的提示手写专家是一条上游模型提示。三条提示共用 V2 强静态工具执行器，而计算正确意图和字段的上界使用预先封存的真实答案标签。本包没有用第三轮结果替换终端运行策略。

- [V1 冻结协议](frozen/v1/protocol.md)
- [V2 冻结协议](frozen/v2/protocol.md)
- [V1 独立评测](independent/round1/README.md)
- [V2 独立评测](independent/round2/release-note.md)
- [口语端到端结果](independent/round3/release-note.md)

## 重建应用快照

两套应用均从 ContinuCare Git 对象 `e483da6f791ac79b8d094b35b29b882c8959c4af` 重建。已审核的 [历史重放脚本](../replay_checkout.py) 从 Git 载入已审核资料。然后分别应用 `sources/v1.patch.gz` 或 `sources/v2.patch.gz` 中的补丁，并验证整个 `continucare_v2` 内容及实验摘要。V1 和 V2 的补丁分别覆盖 7 和 5 个已审查的历史源码路径，均只用于复现对应测量。生成目录使用单独路径，原 checkout 仅提供 Git 对象。

需要项目 Git 历史及审核资料对象、Git 和现有 Python 环境。实测环境在 [runtime.json](runtime.json)。项目依赖见[开发依赖](../../requirements-v2-dev.txt)，源代码引用见[项目 NOTICE](../../NOTICE.md)。本包包含源代码补丁与哈希，不重复分发历史应用数据。所有实验命令使用相对路径参数，路径可改到任意本地目录。

从项目根目录运行。输出路径必须不存在，默认从此 checkout 读取历史对象。

```sh
PYTHONDONTWRITEBYTECODE=1 python benchmarks/terminal-tool-skill/tools/replay.py \
  --work ../terminal-replay-smoke --mode smoke

PYTHONDONTWRITEBYTECODE=1 python benchmarks/terminal-tool-skill/tools/replay.py \
  --work ../terminal-replay-full --mode full
```

`--mode prepare` 只做源码和实验摘要验证。`--mode smoke` 用专家与学习策略各跑一条签发、交接、时段真实 HTTP 场景。`--mode full` 重跑两代的训练和自建留出，以及三套独立验证。完整输出逐字节对照包内冻结记录。

## 单独运行第二、第三轮

以下示例复用上述重建好的 `../terminal-replay-full`。输出文件父目录需已经存在。

```sh
PYTHONDONTWRITEBYTECODE=1 python ../terminal-replay-full/independent/round2/run.py \
  --candidate ../terminal-replay-full/v2 \
  --v1-base benchmarks/terminal-tool-skill/frozen/v1 --output ../terminal-replay-full/round2-check.json

PYTHONDONTWRITEBYTECODE=1 python ../terminal-replay-full/independent/round3/terminal_e2e.py \
  --candidate ../terminal-replay-full/v2 \
  --v1-base benchmarks/terminal-tool-skill/frozen/v1 --blind-report benchmarks/terminal-tool-skill/intent/v1/blind.json \
  --output ../terminal-replay-full/round3-check.json
```

签发场景存在两个因正常产品授权拒绝而无法构造的封存任务，已从 15 题的可运行分母排除。另有双版次单任务与特定回拨办结的终端合同限制。第三轮的可用界面绑定在读取模型结果前封存。实验限定合成授权与本机业务记录，不涉及真实排班、真实患者或线上延迟。

两轮本地低秩适配沿用相同的病区任务合同。修正监督目标后，原样本和扩充样本在第六轮严格解析中分别正确 21/32 和 14/32，传入同一个终端读取器后分别完整解决 17/32 和 12/32。训练协议、数据和复跑步骤已公开。[低秩训练](intent/low-rank/README.md) · [第五、六轮真实入口回放](independent/postlora-replay.md)

第七轮用原案例和扩充案例做相似检索，并实际询问句意不清的操作人一次。基于开发集选择的字符检索严格正确 7/24，出现一次误分派。澄清前后经真实终端取得完整业务证据的题数为 0 和 2，静态手工给对意图的参考上界为 6 和 12。实验继续离线。[四组检索与冻结条件](intent/case-retrieval/README.md) · [合成操作人与终端回放](independent/round7/README.md)

第八轮增加 99 行重复原句的训练分支，与 99 行审核扩充逐行配对。新编 24 个请求中，扩充与重复分别答对 14 和 10 个，原始 48 句训练答对 15 个。独立考官事先从每个意图选两题建立八份真实 HTTP 场景，扩充解决 5 个，重复与原始各解决 3 个。给对标签仍有两个事实任务缺少原件。[训练与逐题对照](intent/exposure-control/README.md) · [八个终端场景](intent/exposure-control/http/README.md)
