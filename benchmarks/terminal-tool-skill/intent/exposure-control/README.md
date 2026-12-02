# 用等行数对照检验病区自生成训练数据

同一台 Apple M1 Pro 上，四个模型读同一批 24 条新编病区口语，每个类别六条。严格正确要求整句只输出有效 JSON，且意图和全部字段都与封存答案相同。独立考官在接触模型输出前封存了题目和标签。对训练、验证及全部生成候选去标点、折叠大小写后，和本轮题目的相同问句为零。[事先固定的比较](PROTOCOL.md) · [24 条合成原题](heldout-r8.jsonl) · [逐题预测及完整计数](results.json)

| 训练输入 | 严格正确 /24 | 签发 /6 | 责任 /6 | 交班时段 /6 | 应弃答 /6 | 格式或合同无效 | 应弃答却派单 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 未训练 | 0 | 0 | 0 | 0 | 0 | 24 | 0 |
| 48 条原句 | 15 | 2 | 4 | 4 | 5 | 2 | 1 |
| 99 行重复原句 | 10 | 3 | 1 | 0 | 6 | 0 | 0 |
| 99 行审核后扩充 | 14 | 4 | 4 | 0 | 6 | 1 | 0 |

前一轮只比较了 48 条原句与 99 条扩充，行数和措辞同时改变。本轮保留扩充数据的行顺序，在 51 个新增位置各放回对应原句。重复与扩充两组的目标标签逐行一致，均训练 120 步。用锁定版训练器和同一种子单独重放 120 个批次，两份样本下标序列的摘要相同。对完整训练文件各分词一遍，两组均有 1,120 个监督目标 token，前缀为 22,296 和 22,359 个。原 48 条对应 542 和 10,875 个。句长仍有差别。三支使用相同起始权重、输入前缀、优化器和训练设置。[训练配置与依赖](../low-rank/README.md)

在这 24 题上，审核新措辞与重复原句共同答对 10 题、共同答错 10 题，另外 4 题仅审核新措辞答对。两组交班时段都为 0/6。原 48 条的总体得分最高，也出现一次应弃答却选择业务类别。一个训练种子和一套小型封存题不足以选择上线策略。实际执行仍要按病例、角色和时段核查原件。

经普通医院终端的 HTTP 再验八条封存情景，未训练、原句、重复、扩充四组各完整解决 0、3、3、5 条。直接提供正确意图和字段时也仅完成 6/8，其中六个事实查询完成 4 个。历史读取器曾把时间窗内的联系记录当成交班动作，同时缺少某笔原预约的办结原件。完整办理数与 24 条口语分类使用不同分母。[八条的病例绑定、职责、目标和失败](http/README.md)

同样的两个缺证情景另外在正式应用 `28de4a0` 复测。原预约专属办结可由医院登记簿核查，一般联系办结仍不足以证明某笔原约完成。再次转派后，第一次交班的准确时间仍无法从所测普通终端入口取回。[当前医院端的两个合成复跑](current-hospital/README.md)

## 复跑

在 Apple silicon 上按[第二套训练管线](../low-rank/README.md#第二套管线的训练目标修正)创建固定环境，准备两份训练数据、派生模型以及两份已有适配器。从 `intent/low-rank` 目录，在已激活的同一虚拟环境执行。以下命令需要全新的输出目录。权重与原始生成文本仅写在本地。

```bash
export PYTHONPATH="$PWD"
control=../exposure-control
work=outputs/r8
split="$control/heldout-r8.jsonl"
split_sha=d98c0b105629af84306cc95cba6f521ae62aa91e871721d789f70c0ab2a058c1
mkdir -p "$work/scores"
python "$control/control.py" train --model outputs/json-target-model \
  --augmented-data outputs/prepared-augmented --work "$work/repeated"

for arm in base original repeated augmented; do
  adapter=()
  case "$arm" in
    original) adapter=(--adapter outputs/json-original/adapter);;
    repeated) adapter=(--adapter "$work/repeated/training/adapter");;
    augmented) adapter=(--adapter outputs/json-augmented/adapter);;
  esac
  python "$control/control.py" score --model outputs/json-target-model \
    --split "$split" --expected-split-sha256 "$split_sha" --arm "$arm" \
    "${adapter[@]}" --output "$work/scores/$arm.json"
done

python "$control/report.py" --model outputs/json-target-model --scores "$work/scores" \
  --original outputs/prepared-original --repeated "$work/repeated/data" \
  --augmented outputs/prepared-augmented --output "$work/results.json"
cmp "$control/results.json" "$work/results.json"
```

在同一设备另起进程重新训练重复臂，再对四臂全部重新解码。两次重复臂适配器逐字节相同，四臂整份汇总也逐字节相同。独立重建并跑八个业务场景时，HTTP 汇总同样逐字节复现。

汇总器用冻结的严格评分器重新解析逐题原始输出，发布可校验的标签及字段集。非法输出保留为空。结果包含适配器、模型清单、提示和训练数据摘要，保留分支之间的配对关系。设备、训练软件或权重不同应另记运行条件。
