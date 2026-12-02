# 骨科预问诊提示技能

有患者填完复诊缘由、近期变化和日常活动，只填了一部分纸面报告。原提示让患者核对提交，提交接口随后要求补齐报告。骨科预问诊页面现在会指出缺哪一项。患者也可以清空整组纸面报告，照常提交。

用项目测试环境运行一次合成演练，指定一个尚未创建的目录。

```sh
python -m continucare_v2.previsit_rehearsal --output /tmp/previsit-rehearsal-1
```

演练新建临时 SQLite 数据库，通过患者随访服务的预问诊接口执行保存、读取下一步和提交。五个发现病例覆盖空报告、完整报告和三种各填一项的报告。程序保留字段名、动作、提交状态及结果，从四种可选字段组合中找出唯一符合成功与失败轨迹的候选。不能确定时停止。技能只能提示既有报告字段。患者自行对照原件填写。

七个固定验收病例独立于推导过程，包括三种填了两项的组合、两个对照，以及优先完成预问诊必答项和优先显示紧急提示的病例。每个病例检查下一步动作。提交成功的病例还会重新读取并核对患者提交的值。候选须七例全过且确有改善，才生成通过验收的技能文件。此处的七例衡量这一类填表流程，未评估临床结局。

输出目录中的 `discovery.json`、`reflection.json`、`candidate.json` 和 `comparison.json` 可逐项审查。通过时出现的 `approved.json` 记录候选字段与三份证据摘要。复现当前随库发布版本可运行以下比较。

```sh
diff continucare_v2/data/previsit_paper_skill.json /tmp/previsit-rehearsal-1/approved.json
```

服务默认读取随库审查发布的版本。试用另一份通过验收的文件，可在原有试点启动命令追加 `--pilot-previsit-skill /path/to/approved.json`。启动时一并读取同目录的 `discovery.json` 和 `comparison.json`，重新推导字段组合、复算验收和三份摘要。复制自定义版本时要保留这两份证据。恢复原提示时追加 `--pilot-previsit-skill off` 并重启。演练只输出到指定新目录，发布由维护者决定。

独立多轮用例已公开为回归。可在仓库根目录运行下列命令，以当前工作树启动回环服务并逐项核对。

```sh
PYTHONPATH=. python benchmarks/harbor/previsit-submit-readiness/tests/verify.py --scenarios benchmarks/previsit/holdout.json
```

## 医院终端如何核对和撤回提示

使用随库版本时，登录医院终端，打开「骨科诊前提示版本」。首次部署显示「随当前版本启用」。五个合成发现用例中有三个先提示提交、随后被纸面资料完整性校验退回。另用七个固定病例复测，原流程通过三个，加入补问后通过七个。卡片从当前发布文件读取这些计数，也显示该文件的版本摘要。完整轨迹可按上述命令复现。

终端可停用或重新启用补问。患者下次打开或重新读取本次骨科预问诊时会得到当前提示，草稿里的报告原文、提交校验和医生签署流程照常保留。终端能查看最近十次操作的时间、操作者和版本。操作记录只存决定与版本依据，存储中保留完整历史。并发操作以最先提交的为准，过期的页面会提示重新核对。回执丢失时可点「核对上次操作」，用原提交编号确认结果。

设置随本院 SQLite 数据库保存，同一数据库上的服务重启后沿用。备份副本保留操作历史，恢复后须由重新取得访问权限的医院终端核对并启用。曾经操作过的数据库更换随包版本后也需要重新核对。显式启动参数 `off` 和自定义演练文件由部署者管理，终端只展示随库接受本院设置的版本。

## 用本院字段组合挑选合成探针

医院终端打开「骨科诊前提示版本」下的「本院草稿复测样本」，可查看及导出当前版本的字段组合。三项必答已齐、没有需优先显示的紧急提示、患者主动保存并改变纸面字段组合时计一次。标题、日期、摘录各只记有无，按补问是否启用分别累计。汇总不保存姓名、编号、原文或时间。一次保存可代表同一人的后续操作，计数不能解释为患者人数或提示疗效。旧版进程处理的保存和只在页面输入的草稿不在样本内。

将导出的 JSON 交给装有开发依赖的本地演练环境。下面也可直接用于随包合成样本。在新临时库内，运行器先用无纸面资料和完整资料做对照，再选最能区分候选规则的字段组合。若多个探针有相同区分力，优先取本院保存较多的组合。固定七项验收比较弱提示与推得的候选。输出文件用于人工核对，医院终端的启用决定另行保存。

```sh
work=$(mktemp -d)
python -m continucare_v2.previsit_adaptive \
  --profile benchmarks/previsit/profile-evaluation/cli-evidence/title-frequency-profile.json \
  --output "$work/comparison.json"
```

已验证两个版本的正式备份都会清空本地汇总，保留病例和提示决策历史。混合版本时先由旧进程处理的变化可能漏采，既有的历史草稿不会被重新读取补计。[独立诊前验收](../benchmarks/previsit/profile-evaluation/README.md) · [旧库与混合进程验收](../benchmarks/previsit/mixed-backup/README.md)

### 设定提交预算并从上次记录继续

`--probe-budget` 是累计发现提交上限，含两项对照和先前报告中已完成的提交。达到上限但仍有多个可行规则时，报告会保留已观测证据。下面先允许两次提交，再把同一份导出资料的累计额度提高到五次。确认需要时，用固定七项单独测新旧提示。每次输出到一个新的 JSON 文件。

```sh
profile=benchmarks/previsit/profile-evaluation/cli-evidence/title-frequency-profile.json
work=$(mktemp -d)
python -m continucare_v2.previsit_adaptive --profile "$profile" --probe-budget 2 --output "$work/two.json"
python -m continucare_v2.previsit_adaptive --profile "$profile" --resume "$work/two.json" --probe-budget 5 --output "$work/discovered.json"
python -m continucare_v2.previsit_adaptive --profile "$profile" --resume "$work/discovered.json" --verify --output "$work/verified.json"
```

续跑核对同一导出、应用和评测代码以及已保存的探针顺序、结论和成本。固定验收的每臂七项中，紧急提示一项会先停止，每臂实际发出六次提交。完成验证后可复读已有结果。报告写完才发布，若进程在一次提交后、报告落盘前中断，下一次可能重做那次合成提交。报告保存在本地，其摘要和规则校验不能证明文件来自另一台受信机器。结果只供人工核查。[十个封存场景与中断验证](../benchmarks/previsit/budget-evaluation/README.md)

固定七项通过后，若要判断推得的规则是否对其它字段组合作出错误要求，可读取同一份报告再做完整八组合审查。已有探针直接复用，剩余组合回到合成患者入口实际提交。只有两份证据都符合才可以交给人工复核。[字段反例审查与结果解释](previsit-field-audit.md)
