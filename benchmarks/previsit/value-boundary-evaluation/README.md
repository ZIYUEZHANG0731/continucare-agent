# 骨科诊前纸面字段的值和流程边界

10 个合成用例及判据先于复扫本轮页面和运行结果于 2026-12-02 21:44:38 UTC 封存。用普通角色访问本机 Uvicorn，患者手机用 Playwright Chromium 的 Pixel 7 和 WebKit 的 iPhone 13 仿真。活跃状态、版本、草稿、提交、医生可见性和终端统计以实际业务入口回执核证。日期的两个固定时点使用同一上海时钟及同一位合成患者。没有改变诊前规则或临床提示逻辑。

| 每个引擎 | 正确事实 | 合宜限制 | 错误事实 | 整题完全或合宜限结 |
| --- | ---: | ---: | ---: | ---: |
| 原应用 | 19 | 4 | 1 | 9/10 |
| 候选应用 | 20 | 4 | 0 | 10/10 |

## 手机和服务的实际行为

- 两个手机引擎在完整填写但选择未来日历日期时，保存和提交均返回 400。旧文案「请填写纸面资料上的有效检查日期。」正确指出字段，未交代为何一个格式正确的日期无效。失败后状态提示得到焦点，输入保留。
- 候选只在合法格式但晚于上海当天时使用「检查日期不能晚于北京时间今天。请核对纸面原件后修改。」其余非法日期及格式仍返回原消息和 400。改成当日后，患者可直接保存、提交。上海时间 23:59:59 与次日 00:00:01 对同一个日期的保存分别返回 400 和 200，随后提交 200，只记录一次 `111`。
- 空白摘录被规范为空，手机说明补齐或清空。有效完整草稿计为 `111`，医生还看不到正文。患者明确提交后，医生可见资料，仍未签署。实验性的一行文字可被接受为已提交资料，测试没有纸面原件证据。
- 改签停止旧版提交。手机重新打开可见新日期和资料适用性提示，明确提交写到新修订。撤下后手机明确提示停止并指向随访科室，同一患者原会话提交被拒。
- 紧急提示在完整草稿的手机页保持可见，这类草稿未进入形状统计。当前流程仍允许患者明确提交该表单，提交后提示仍然可见。该结果只衡量页面、会话和档案流转。
- 终端显示「本院草稿复测样本」和「合成复测样本」，实际下载与 API 一致。对同一统计做预算发现及独立审查，八形状合格只取得人工复核资格，仍禁止推广。同为 `111` 的实际未来日期仍失败。审查结果只说明受测合成形状。
- 更改文案后，已有离线检查点因既有应用源码绑定需重新发现。用原终端匿名观测继续生成新发现和审查可通过。旧报告和匿名统计没有被改写。

## 复跑原应用及文案候选

在项目根目录用装有 Playwright Chromium 和 WebKit 的项目依赖环境执行。原应用源清单复用已发布的字段审查验收包。在 macOS 仿真设备下，两个版本的报告除日期文案引起的响应大小、检查结果和应用摘要变化外，其他八题证据一致。

```sh
set -e
suite="$(cd benchmarks/previsit/value-boundary-evaluation && pwd)"
audit="$(cd benchmarks/previsit/field-audit-evaluation && pwd)"
scratch="$(mktemp -d)"
mkdir "$scratch/baseline"

git archive 555a2ac4ade6c0072624009d2904c84579d607e9 \
  continucare_v2 pyproject.toml requirements-v2.txt requirements-v2-dev.txt \
  | tar -x -C "$scratch/baseline"
gzip -dc "$audit/sources/audit-app.patch.gz" | git -C "$scratch/baseline" apply
(cd "$scratch/baseline" && shasum -a 256 -c "$audit/sources/audit-app.sha256")
cp -R "$scratch/baseline" "$scratch/fixed"
gzip -dc "$suite/sources/future-date-copy.patch.gz" | git -C "$scratch/fixed" apply

for engine in chromium webkit; do
  for mode in baseline fixed; do
    PYTHONDONTWRITEBYTECODE=1 python "$suite/replay.py" \
      --app "$scratch/$mode" --engine "$engine" --future-copy "$mode" \
      --profile-suite benchmarks/previsit/profile-evaluation \
      --ward-base benchmarks/terminal-tool-skill/frozen/v1 \
      --output "$scratch/$engine-$mode.json"
    cmp "$scratch/$engine-$mode.json" "$suite/reports/$engine-$mode.json"
  done
done
```

可用 `--group mobile-value|calendar|contexts|audit-scope` 复跑子集。四份报告按引擎和版本分别保留，内容仅含合成、匿名状态及业务回执类型。
