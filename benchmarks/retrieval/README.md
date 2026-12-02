# 随访资料检索对照

在仓库根目录运行。默认使用 Python 3.10 及以上版本和启用 FTS5 trigram 的 SQLite，对照只读取冻结于 `2026.12.4` 的 24 张公开资料卡和合成题，默认从测试夹具加载资料包。`--pack` 可指定同一冻结资料包的路径，程序按 SHA-256 核验文件。当前服务的资料包可以独立更新。可用 `--cases` 指定其他单意图合成集，每题须有唯一 ID、问题、预期决策，有指定出处时须填写卡片 ID。结果以 JSON 输出，含资料和题集 SHA-256。

```sh
python3 benchmarks/retrieval/compare.py --pack tests_v2/fixtures/followup_education_2026.12.4.json
python3 benchmarks/retrieval/compare.py --pack tests_v2/fixtures/followup_education_2026.12.4.json \
  --cases continucare_v2/data/followup_probes_wiki_a.json
```

两种方法使用相同的标题、摘要、术语和关键词。FTS5 对连续字母数字段提取去重三字组，以 OR 检索并按 BM25 排序。无匹配时返回空候选。SQLite 交付代码属公共领域。[FTS5 文档](https://sqlite.org/fts5.html#the_trigram_tokenizer) · [许可](https://sqlite.org/copyright.html)

## 本地向量对照

在独立环境准备以下已验证组合及相应依赖。复测环境为 arm64、Python 3.12.7、torch 2.7.1、transformers 4.52.4、tokenizers 0.21.4、safetensors 0.8.0、numpy 2.2.6、huggingface-hub 0.36.2。需要固定版本目录中的 `config.json`、`tokenizer.json`、`model.safetensors`。权重文件大小 95,827,648 字节，`local_bge.py` 逐文件核验长度与 SHA-256，直接从本地字节构建编码器。模型使用 MIT 许可。[固定版本与权重](https://huggingface.co/BAAI/bge-small-zh-v1.5/tree/7999e1d3359715c523056ef9478215996d62a620) · [模型说明与许可](https://huggingface.co/BAAI/bge-small-zh-v1.5)

```sh
python3 benchmarks/retrieval/compare.py --pack tests_v2/fixtures/followup_education_2026.12.4.json \
  --model-dir /path/to/pinned-weights --equivalence \
  --cases continucare_v2/data/followup_probes_spoken_holdout.json
```

### 已启封诊断集结果

Hit@1、Hit@3 的分母是预期指定资料的题数。“无出处返回”指预期无资料的题中，检索器仍给出候选的次数。两项指标分别衡量资料排序和误用首位候选的机会。

| 题集 | FTS5 Hit@1、Hit@3 | 向量 Hit@1、Hit@3 | 无出处返回，FTS5 / 向量 |
|---|---|---|---|
| 旧口语集 | 11/16、13/16 | 15/16、16/16 | 1/8、8/8 |
| A | 5/10、6/10 | 9/10、10/10 | 7/8、8/8 |
| B | 11/16、11/16 | 14/16、15/16 | 5/8、8/8 |

`--equivalence` 复演曾考虑的自动补引规则。48 个资料问题和 28 个跨域意图先行冻结，仅用旧口语集选定阈值。资料与问题模板的首位主题须一致，模板余弦至少 0.70，并领先其他主题或跨域意图至少 0.05。`equivalence.json` 按合成题集字节摘要保存交接时真实 CareHarness 返回单项 `unsupported` 且无引文的样本编号。只有这些编号参与补引模拟。

旧口语集原有 11/24 项完全正确，模拟新增正确出处 7 次、错引 0 次。A 的基线为 7/18，新增正确 4 次、错引 1 次。B 的基线为 12/24，新增正确 2 次、错引 0 次。A 的误引将“查具体哪位家庭医生已经接单”当成了“怎样联系社区家庭医生”。因此该规则已否决。此实验只评估候选与归因，患者端是否适用和真实业务能否办理需由各自入口核实。
