# 诊前纸面字段组合审查

固定七项验收检查既定病例能否按正确顺序提示和提交。字段组合审查另核对标题、检查日期和原文摘录的八种存在组合，寻找推断的依赖规则遗漏的反例。两份检查都使用临时合成患者 API。

准备同一次发现使用的匿名字段组合文件和已完成发现的 v2 JSON 报告。先补齐固定验收，再使用独立命令提交字段审查。两个输出各使用一个新路径。

```bash
python -m continucare_v2.previsit_adaptive \
  --profile profile.json --resume discovered.json --verify --output verified.json
python -m continucare_v2.previsit_audit.field_combinations \
  --profile profile.json --report verified.json --output field-audit.json
```

已有固定验收报告时，可直接执行第二条命令。字段审查也可读取尚未执行固定验收的发现报告，此时即使组合全相符，结果仍是 `pending_fixed_verification`。后续使用原发现报告运行 `--verify`。审查报告保留原报告摘要和发现证据摘要，便于追溯同一次发现。

审查先核对匿名档案、清单、应用和评估版本，以及原发现报告的校验摘要和探测顺序。已观察的组合复用原轨迹，其余组合逐条通过本地 API 提交。合成记录成功写入或 API 明确返回纸面字段不全的 400，才能作为已观察结果。报告列出每个组合的预测、结果和证据，费用分别记录历史发现提交、本次独立补测和既有固定验收。

- `review_ready` 表示八种组合符合推断且固定七项通过，可以交给人工复核。
- `pending_fixed_verification` 表示八种组合符合推断，仍需固定验收。
- `ineligible` 表示有反例、响应异常、发现不足、没有候选或固定验收未通过。请按报告中的原因和组合核对。

报告始终写入 `promotion_allowed=false`。字段审查是一项本地合成检查，院方采用仍需独立验收和人工决策。输入报告在可信本地环境中产生和保存，校验摘要用于发现修改和上下文变化。

退出码 0 表示组合审查通过且当前证据可继续。退出码 1 会保留无资格报告。退出码 2 表示输入、版本、摘要或输出路径无效。

对 64 种受控的合成字段校验器，固定七项放过了 7 种有未见反例的规则。完整组合审查辨认了全部 59 种超出既定假设的校验器，只在随库三字段规则与原固定验收均符合时给出人工复核资格。[完整空间和复跑](../benchmarks/previsit/shape-counterexamples/README.md)

同一字段组合还可能因值而不被接受。例如三项都填完但检查日期在未来，手机会保留输入，说明检查日期不能晚于北京时间今天。当上海日期翻到所填的那一天，同一组合可以按正常校验继续。两个手机引擎的日期、空白、紧急提示和改签情景见[字段值与情境边界](../benchmarks/previsit/value-boundary-evaluation/README.md)。

如果发现的两字段规则与八种组合完全一致，但固定七项验收被拒绝，命令同样以 1 退出。独立变异测试逐个改动人工复核资格的状态或原因，在这个函数的 40 个可执行变体中，既有测试能发现 32 个，补充两字段规则的真实提交回归后能发现 40 个。[范围与复跑](../benchmarks/previsit/review-gate-mutations/README.md)
