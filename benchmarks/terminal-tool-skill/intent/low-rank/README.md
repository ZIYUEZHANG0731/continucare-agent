# 病区核对意图的本地低秩适配

这是一项合成文本实验。输入是一句病区行政核对请求。评分检查类别和字段集合。输出没有工具访问，也不判定病例事实或临床风险。实验分为未训练基线、原 48 条训练、原训练加 51 条已审核口语。三路使用相同本地 4-bit 权重、MLX 引擎和提示，并沿用同一验收合同。见[冻结协议](protocol.md)。

### 数据来源

`train.jsonl` 和 `validation.jsonl` 取自冻结的合成开发集。新增表述的生成器只收到 24 条原训练模板。24 次回环请求产生 74 个字符串，72 个在每模板三条上限内。独立审核按原句字段和意图接受 51 个、拒绝 21 个。冻结每条表述的标签、原模板、生成种子及审核理由。实际扩充包含 99 条，新增覆盖 21 个原模板。原验证集的 12 句只用于验证和选择。见[候选](candidates.jsonl)、[审核决定](independent-review.jsonl)和[生成统计](augmentation-summary.json)。

### 复跑

环境为 Apple silicon、Python 3.13 和本机 Metal。使用 `requirements.txt` 的固定版本。实验用已下载权重。`fetch_weights.py` 仅在需要下载权重时访问公开模型源，之后训练和评测通过本地目录进行。脚本验证每项模型资产的 SHA-256。 [MLX-LM v0.32.2 训练说明](https://github.com/ml-explore/mlx-lm/blob/v0.32.2/mlx_lm/LORA.md) · [固定版本的权重及 Apache-2.0 许可](https://huggingface.co/mlx-community/Qwen3-4B-Instruct-2507-4bit/tree/50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b)

```sh
python3.13 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python fetch_weights.py --output local-model
python prepare.py --arm original --output outputs/prepared-original
python prepare.py --arm augmented --candidates candidates.jsonl --review independent-review.jsonl --output outputs/prepared-augmented
python train_local.py --run smoke --model local-model --data outputs/prepared-original --output outputs/smoke
python train_local.py --run original --model local-model --data outputs/prepared-original --output outputs/original
python train_local.py --run augmented --model local-model --data outputs/prepared-augmented --output outputs/augmented
python assess.py --arm base --model local-model --split validation.jsonl --output outputs/base-validation.json
python assess.py --arm original --model local-model --adapter outputs/original/adapter --split validation.jsonl --output outputs/original-validation.json
python assess.py --arm augmented --model local-model --adapter outputs/augmented/adapter --split validation.jsonl --output outputs/augmented-validation.json
python compare.py --selection --report outputs/base-validation.json --report outputs/original-validation.json --report outputs/augmented-validation.json --output outputs/selected.json
```

训练脚本逐条核对 `--mask-prompt` 的偏移符合推理前缀，并校验序列长度。GPU 训练保留两份正式分支的最终适配器及摘要。两分支按优化步数匹配，训练数据覆盖次数随样本量变化。12 步短跑只验证训练路径。

如需重放新增口语生成，可用独立的本机 llama-server 及同一模型系列、版本与生成配置运行 `augment.py`。不同量化和硬件可能改变候选。已有冻结数据与审核决定是主结果的复跑输入。

### 第一套管线的已核对结果

Metal 上完成 12 步短跑（训练子进程 28.3 秒），原训练和扩充训练各 120 步（145.4 和 145.5 秒）。每支有 655,360 个可训练参数。时间为同一设备的单次记录。

在验证 12 条和独立第五轮 32 条上，三路的未经处理严格分数都为零。已训练输出在 JSON 前都带有固定空标签。直接解码实际监督 token 确认，所用模板为末条助手训练目标插入了该前缀，而训练与推理共用的助手起始前缀并不包含它。原训练适配器按冻结同分规则留作对照，采用门槛失败。

预登记诊断在所有分支已有输出上各移除一次精确的完整空前缀，保留严格 JSON 检查。表中为诊断的整题正确数。

| 分支 | 验证 12 条 | 第五轮 32 条 | 第五轮额外字段 | 第五轮弃答误分派 |
| --- | ---: | ---: | ---: | ---: |
| 未训练 | 0 | 0 | 0 | 0 |
| 原训练 | 4 | 11 | 7 | 1 |
| 扩充训练 | 3 | 10 | 5 | 0 |

第五轮扩充相对原训练有 3 条改善、4 条退化和 25 条不变。固定前缀诊断未用于选择。详见[运行和评分摘要](results-v1.json)、[空前缀诊断规则](envelope-diagnostic-protocol.md)和[次要比较预登记](secondary-protocol.md)。

### 第二套管线的训练目标修正

第二套管线保留原权重和两份训练数据。派生本地模板只用于合成单轮核对请求。训练前，脚本对每条样本比较新旧模板的推理前缀 token，再逐字核对遮盖后目标为裸 JSON 加一个 EOS。推理直接使用严格解析。两个分支继续各训练 120 步。见[前向试验协议](json-target-protocol.md)。

```sh
python json_target.py derive --base local-model --output outputs/json-target-model
python json_target.py check-targets --model outputs/json-target-model --data outputs/prepared-original --output outputs/original-targets.json
python json_target.py check-targets --model outputs/json-target-model --data outputs/prepared-augmented --output outputs/augmented-targets.json
python json_target.py train --arm original --model outputs/json-target-model --data outputs/prepared-original --output outputs/json-original
python json_target.py train --arm augmented --model outputs/json-target-model --data outputs/prepared-augmented --output outputs/json-augmented
python json_target.py score --arm base --model outputs/json-target-model --split validation.jsonl --output outputs/json-base-validation.json
python json_target.py score --arm original --model outputs/json-target-model --adapter outputs/json-original/adapter --split validation.jsonl --output outputs/json-original-validation.json
python json_target.py score --arm augmented --model outputs/json-target-model --adapter outputs/json-augmented/adapter --split validation.jsonl --output outputs/json-augmented-validation.json
python compare.py --selection --report outputs/json-base-validation.json --report outputs/json-original-validation.json --report outputs/json-augmented-validation.json --output outputs/json-selected.json
```

对独立数据使用相同评分命令，传入审核者提供的文件和 `--expected-split-sha256`。训练分支还可传入冻结的 `--expected-adapter-sha256`。先冻结开发集选择，再开启独立对照。独立输入现随包公开。第五、六轮的文件和真实终端复跑方法见[两轮独立回放](../../independent/postlora-replay.md)。

逐条核对原分支的 60 条和扩充分支的 111 条（各含 12 条验证）。所有遮盖目标都精确解码为 JSON 加 EOS 151645，目标长 10–14 个 token，最长总序列 250。未训练基线在同一验证集的 12 条原始输出与第一套完全一致。这给出了输入前缀一致性的复核。第二套的两支各完成 120 步，训练子进程分别约 146.4 和 146.6 秒。

| 分支 | 严格验证 12 条 | 严格第六轮 32 条 | 第六轮分组正确数（签发、责任、时段、弃答） | 第六轮合同无效 | 第六轮弃答误分派 |
| --- | ---: | ---: | --- | ---: | ---: |
| 未训练 | 0 | 0 | 0、0、0、0 | 32 | 0 |
| 原训练 | 4 | 21 | 4、4、8、5 | 3 | 0 |
| 扩充训练 | 4 | 14 | 6、4、0、4 | 2 | 2 |

在验证集中两份适配器各有一条应弃答却误分派。按预登记顺位，扩充分支以较少额外字段当选盲测主要对照，采用门槛失败。第六轮的次要配对比较显示，扩充相对原训练有 4 条改善、11 条退化、17 条不变，两侧精确配对 p 约为 0.118。这个结果保留原选择，并记录扩充在交班时段组的退化。

第五轮和第六轮是不同的独立合成样本，分别用于各自管线的三路比较。去除标点和大小写折叠后，实际训练输入与验证及两份独立样本均无相同表述。样本量有限，时间只描述本次本机运行。以上结果没有用于部署。见[第二套管线的运行和评分摘要](results-v2.json)。
