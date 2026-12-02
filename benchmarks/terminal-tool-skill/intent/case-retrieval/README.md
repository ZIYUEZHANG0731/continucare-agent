# 病区操作案例检索

用合成口语检索病区只读操作合同。每条案例只提供意图家族和字段集合。[第七轮 HTTP 回放](../../independent/round7/README.md) 通过本机应用核验合成预约、签发版本、交接接手人和班次记录。

## 冻结与结果

使用 48 条原始情景表达与新增 51 条合成改写后的 99 条表达，分别比较字符 TF-IDF 和中文句向量最近邻。按 [冻结协议](experiment/protocol.md) 在 12 道开发题选择各臂置信差门槛和主臂，再用 24 道独立合成口语题验证。发布物中的题面已经公开，后续迭代用它核对回归，新的未见结果另行冻结取样。

| 案例库和方法 | 冻结门槛 | 独立严格全对 | 应弃答却分派 | 可执行请求被弃答 | 无门槛严格全对 | 无门槛应弃答却分派 |
|---|---:|---:|---:|---:|---:|---:|
| 原语料字符，冻结主臂 | 0.10 | 7/24 | 1 | 16 | 11/24 | 3 |
| 原语料中文编码器 | 0.05 | 8/24 | 0 | 14 | 9/24 | 2 |
| 扩充语料字符 | 0.15 | 8/24 | 0 | 16 | 10/24 | 4 |
| 扩充语料中文编码器 | 0.075 | 7/24 | 0 | 17 | 12/24 | 2 |
| 始终弃答 | — | 6/24 | 0 | 18 | — | — |

严格全对要求同时匹配家族和完整字段集合。扩充后字符臂改善 2 道、退步 1 道。中文编码器臂改善 0 道、退步 1 道。主臂把横跨签发历史和当前接手人的 V706 错派为查询原交接接手人，同时漏掉 16 条可执行请求。因此保留实验用途。较好的替代臂成绩保留为对照，候选选择仍以冻结开发结果为准。

## 本地复跑

复验环境为 macOS arm64、CPython 3.13.3、CPU 单线程推理。锁文件记录该环境完整版本。其他平台应准备相同版本的对应 CPU 构建，查看逐题合同和统计。不同数值库可能改变末位相似度。

从本目录运行。依赖和模型文件准备完毕后，三个阶段均可离线执行。已有模型副本时，将 `MODEL` 指向该绝对路径，跳过下载命令，直接核验。

```sh
CASE_RETRIEVAL=$(pwd)
ROUND7=$(cd ../../independent/round7 && pwd)
shasum -a 256 -c SHA256SUMS
RUN=$(mktemp -d)
python3 -m venv "$RUN/venv"
PYTHON="$RUN/venv/bin/python"
"$PYTHON" -m pip install -r requirements-macos-arm64.txt
MODEL="$RUN/model"
"$PYTHON" fetch_model.py --output "$MODEL"
"$PYTHON" fetch_model.py --output "$MODEL" --verify-only
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
cd "$CASE_RETRIEVAL/experiment"
shasum -a 256 -c ../before-opening.sha256
"$PYTHON" retrieve.py --model "$MODEL" --output "$RUN/selected.json"
cmp selected.json "$RUN/selected.json"

"$PYTHON" retrieve.py --model "$MODEL" \
  --input "$ROUND7/terminal-holdout-v701-v724.jsonl" \
  --frozen selected.json --output "$RUN/seventh.json"
"$PYTHON" clarify.py --model "$MODEL" \
  --reply-packet "$ROUND7/clarify-input.json" \
  --frozen selected.json --output "$RUN/clarify-output.json"
cmp "$ROUND7/seventh.json" "$RUN/seventh.json"
cmp "$ROUND7/clarify-output.json" "$RUN/clarify-output.json"
```

`before-opening.sha256` 保留了打开独立集前的摘要，必须从 `experiment/` 验证。复跑按原冻结参数 `selected.json` 计分。联网的下载安装阶段只获取依赖与公开权重。模型固定到一个公开提交，下载器逐个校验六个文件的大小和 SHA-256，模型约 96 MB。若已在联网机器打包轮子，离线安装可对同一锁文件使用 `pip install --no-index --find-links "$WHEELHOUSE" -r requirements-macos-arm64.txt`。

## 来源与许可

- BAAI 中文句向量的固定模型快照标为 MIT。发布包只提供文件清单和下载校验器。 [固定模型快照](https://huggingface.co/BAAI/bge-small-zh-v1.5/tree/7999e1d3359715c523056ef9478215996d62a620)
- 运行依赖包括 scikit-learn、PyTorch、NumPy 和 Transformers。各自遵循上游许可。 [scikit-learn](https://github.com/scikit-learn/scikit-learn/blob/main/COPYING)，[PyTorch](https://github.com/pytorch/pytorch/blob/main/LICENSE)，[NumPy](https://github.com/numpy/numpy/blob/main/LICENSE.txt)，[Transformers](https://github.com/huggingface/transformers/blob/main/LICENSE)
- 实验脚本、合成案例和评测数据适用仓库的使用声明。 [仓库声明](../../../../NOTICE.md)
