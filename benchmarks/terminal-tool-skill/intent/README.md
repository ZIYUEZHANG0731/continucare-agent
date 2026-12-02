# 从病区核对失败中学习提示

一个本地开放权重模型将合成病区口语转成签发登记、责任交接、交班时段或需要澄清，并列出所求字段。模型看到请求文字和固定的工具合同。病历值、工具权限与患者服务均在实验之外。GEPA 利用开发集中答错的字段和分数反思提示，保留通过选择集的候选。这里未更新权重。

## 两组独立口语

开发集有 24 个原模板，每个两个说法，另有 12 条用于选择。两轮各用 24 条新口语，四类各六条。每轮先封存题目和标签，再打开已选提示，轮换执行顺序。每项另用反向题序重复一遍。表中分母为独立题数。有效输出必须通过合同校验，严格正确还要求意图和全部字段匹配。误分派只在六条应澄清或超范围请求中计数，输出无效也会丢失该题的完整分。

| 封存组与解码方式 | 提示 | 有效输出 | 严格正确 | 应弃答却分派 |
| --- | --- | ---: | ---: | ---: |
| 第一组，普通 JSON | 初始 / 手写 / 反思 | 2 / 2 / 15 | 2 / 2 / 5 | 0 / 0 / 3 |
| 第二组，普通 JSON | 初始 / 手写 / 反思 | 3 / 3 / 16 | 2 / 2 / 9 | 0 / 1 / 3 |
| 第二组，按合同约束 JSON | 初始 / 手写 / 反思 | 22 / 21 / 23 | 7 / 9 / 9 | 5 / 5 / 5 |

三种提示在各自两种题序下的预测均逐条一致。第二组中初始和手写提示的文字跨解码器相同，两份反思提示由各自解码器分别优化。六组共执行 288 次本地推理。普通 JSON 和合同约束各执行 144 次，分别生成 7,446 和 3,980 个 token。后者限制了键、类别和部分字段，仍有重复字段等无效输出。两份反思提示都未达冻结采用条件。[逐项报告](schema/blind-comparison.json) · [采用标准](v1/protocol.md)

选择集上的部分得分在普通 JSON 模式从 0.1667 提高到 0.5444，在合同约束下从 0.3556 提高到 0.4611。初版导出时误取可选的分项分数，原文件中的验证均值为空，数值取自保留的优化日志。第二版修正了导出字段。两次使用相同的 84 次目标预算，优化器按小批次结算，实际分别完成 84 和 88 次评分，另各 6 次反思。第一轮早期调通时曾因适配器缺少默认提案方法而中断，归档取自修正后从头完成的运行。[第一轮日志](v1/optimization.txt) · [第二轮日志](schema/optimization.txt)

## 复核归档

在仓库根目录运行以下命令。复算校验封存集和提示摘要，直接从逐题预测计算严格正确、每类正确、字段多漏、误分派和两种题序的一致性。此步只使用 Python 标准库。

```sh
study=benchmarks/terminal-tool-skill/intent
python "$study/grade.py" v1
python "$study/grade.py" schema
```

## 重新运行模型

本机实验使用 Apple M1 Pro 32 GiB、llama.cpp b12930、GGUF Q4_K_M 和 GEPA 0.1.4。GEPA 与 llama.cpp 使用 MIT 许可，固定的开放权重使用 Apache-2.0。二者均有公开维护的源码和发行记录。运行模型与生成反思都在同一个本机服务内完成。实验依赖仅用于基准复跑。[GEPA 项目与许可](https://github.com/gepa-ai/gepa) · [推理程序发行版](https://github.com/ggml-org/llama.cpp/releases/tag/b12930) · [权重与许可](https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/tree/a06e946bb6b655725eafa393f4a9745d460374c9)

准备上述发行版和其中的 `Qwen3-4B-Instruct-2507-Q4_K_M.gguf`。arm64 macOS 发行压缩包 SHA-256 为 `d5f179919dbe09a6b66e66ac2fe4f82b6b1ad48e4cad985258e0077f9b5da1fc`，GGUF 为 `3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597`。用另一终端启动服务，将 `GGUF` 设为对应的本机文件。

```sh
llama-server --model "$GGUF" --host 127.0.0.1 --port 8080 --alias ward-local \
  --parallel 1 --ctx-size 6144 --threads 3 --no-webui --offline
```

下面的命令会校验并重建第二轮开发代码，使用相同的训练、选择样本。若只想重放已公布的盲测，可直接使用各目录中的 `frozen.json`。重新拟合后的提示由本机实际结果决定。

```sh
study="$PWD/benchmarks/terminal-tool-skill/intent"
work=$(mktemp -d)
python -m venv "$work/venv"
py="$work/venv/bin/python"
"$py" -m pip install 'gepa==0.1.4'
base=http://127.0.0.1:8080
"$py" "$study/schema/prepare.py" "$work/schema"
mkdir "$work/plain-fit" "$work/schema-fit" "$work/first"
"$py" "$study/v1/experiment.py" optimize --server "$base" --output "$work/plain-fit"
"$py" "$work/schema/experiment.py" optimize --server "$base" --output "$work/schema-fit"
"$py" "$study/v1/experiment.py" assess --server "$base" --output "$work/first" \
  --artifact "$study/v1/frozen.json" --blind "$study/v1/independent.jsonl"
"$py" "$study/schema/cross_format.py" --server "$base" \
  --plain "$study/v1/experiment.py" --typed "$work/schema/experiment.py" \
  --plain-artifact "$study/v1/frozen.json" --typed-artifact "$study/schema/frozen.json" \
  --cases "$study/schema/independent.jsonl" --output "$work/second.json"
```
