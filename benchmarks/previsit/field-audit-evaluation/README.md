# 骨科诊前未见字段组合独立验收

八个合成场景和判据于 2026-12-02 21:37:38 UTC 封存，时点在候选开发完成通知之后、第一次打开候选和其他评估材料之前。八题全部达成，核定 17 项正确事实。患者和普通终端通过本机 Uvicorn 创建并导出案例。离线命令内部使用真实应用的 TestClient。观察器独立记录提交和读回，同时用裸 `python -m continucare_v2.previsit_audit.field_combinations` 对照普通结果。

| 场景 | 观察到的事实 |
| --- | --- |
| 两种普通分布 | 每份复用五条发现证据、补测三种不同组合，固定七项零新执行，一致结果取得人工复核资格 |
| 额外允许仅标题 `100` | 五项发现和固定候选七项仍通过，额外提交返回 200 并有正常读回，审查发现反例 |
| 额外允许日期和摘录 `011` | 原弱提示臂多一项真实 200，按固定动作仍为 3/7，候选仍 7/7。新审查从该形状真实提交和读回发现反例 |
| 非纸面失败与权限失败 | 同一测试边界分别产生真实非纸面 400 和无会话 401，资格关闭 |
| 读回异常 | 局部真实受理后只改变一条交付给审查的读回视图。CLI 接到 200 和读回不一致，仍关停复核。第二次查询见到正规的提交状态 |
| 三种预算状态 | 两个正控制时零新增。唯一结论但无固定验证时补三条，仍待固定验证。有效续跑验证后，原历史可复用 |
| 旧报告绑定 | 同版本分布变化和缺少一步的报告在任何新请求前拒绝。原导出和完整报告仍可重放 |
| 输出保护与暂停 | 已存在路径未覆盖。新路径完成后，原医院状态仍暂停，合法患者草稿及提交校验继续 |

人工复核资格由 `eligible_for_manual_review` 表达。唯一结论但仍待固定验收时，CLI 可退出 0，且该字段为 false。资格通过也不启用任何提示，`promotion_allowed` 为 false。

普通两库的单次补测都耗 12 次 GET、15 次 POST、3 次真实确认提交，响应分别为 10,120 和 10,112 字节。八个场景共记录 33 次补测提交、45 次准备阶段发现提交，以及原验证每臂各 48 次提交。新审查未执行固定七项。正常外层 HTTP 共 77 次 GET、51 次 POST 和 69,398 字节。两次用于对照输出的裸命令另行执行，未计入观察器汇总。特设读回测试的额外独立查询单列在观察器中。

这些结果限于合成环境、三个字段的存在性、已验证的报告绑定和此次到达的新组合。复用的旧探针没有再次运行。同一形状在患者情境、日期范围或临床资料不同情况下是否行为一致，仍需相应证据。无密钥报告摘要与局部一致性也不验证来源签名。观察器的局部规则、非纸面请求置换和读回视图故障仅在合成子进程生效。生产校验和发布文件没有更改。

## 复跑

在项目根目录的依赖环境中运行。源补丁恢复验收时真正使用的应用，包括当时在候选中的并行应用变更。需要本地 Git 存有固定历史对象。

```sh
set -e
suite="$(cd benchmarks/previsit/field-audit-evaluation && pwd)"
scratch="$(mktemp -d)"
mkdir "$scratch/app"

git archive 555a2ac4ade6c0072624009d2904c84579d607e9 \
  continucare_v2 pyproject.toml requirements-v2.txt requirements-v2-dev.txt \
  | tar -x -C "$scratch/app"
gzip -dc "$suite/sources/audit-app.patch.gz" | git -C "$scratch/app" apply --check
gzip -dc "$suite/sources/audit-app.patch.gz" | git -C "$scratch/app" apply
(cd "$scratch/app" && shasum -a 256 -c "$suite/sources/audit-app.sha256")

PYTHONDONTWRITEBYTECODE=1 python "$suite/replay.py" \
  --app "$scratch/app" \
  --ward-base benchmarks/terminal-tool-skill/frozen/v1 \
  --output "$scratch/report.json"
cmp "$scratch/report.json" "$suite/report.json"
```

复用同级 `profile-evaluation` 的合成应用驱动。用 `--group coverage|readiness|provenance` 可重放子集。报告中纸面形状按标题、日期、摘录排列，掩码整数分别以低至高三位表示。
