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
