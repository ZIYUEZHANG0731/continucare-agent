# 从交班错例到病区工具选择

医院终端使用同一病例或同一北京时间班次，既可以直接读交班原件，也可以向只读助手提问。每笔真实改派都能用原请求号追溯。要回答“现在能转交哪些病例”，还需看时段内的随访待办、当前护士和可接手人员。

常用问题由工作人员选择核对事项，再核对生成的完整问句并发送。在四个新合成病例的五个场景中，学习后的策略在 Chromium、WebKit 各通过 5/5，旧策略在同一 Chromium 界面通过 2/5。第五批自由口语的首问是 3/8 对 2/8。其中待办和混合问法都未触发队列读取。两项验收分别保留原题、真实调用和评分。[常用问题实操](guided-entry/README.md) · [自由提问首发](source-selection-exam/README.md)

| 复核问题 | 证据 |
| --- | --- |
| 旧策略为什么会查错？重建能否得到同一份策略？ | [历史错例、候选工具探针和重建命令](learning/README.md) |
| 助手能学会换语序的工作项问法吗？审核会发现原错句仍答不出来吗？ | [第二轮纠错与独立复测](route-learning/second-round/README.md) |
| 新增一条核实过的错例，能改善没学过的问法吗？ | [学习方法与首个晋级版本](route-learning/README.md) · [独立盲测与拒绝记录](route-learning/independent/README.md) |
| 同一病例两次转派、丢失首个成功响应正文、重启再重试后还能查到什么？ | [真实服务进程和独立写入见证](independent/README.md) |
| 首个候选能从实际问句查对多少？ | [17 道独立题的首发逐项结果](independent/results.json) |
| 第二候选能否把时段限定到所问病例？ | [第二位考官的 18 道新题及错归原件](independent-round2/README.md) |
| 收紧范围后，能否正常回答病例与班次的交集？ | [第三组盲测与浏览器核对](independent-round3/README.md) |
| 普通终端首问、补充范围和实际证据卡表现如何？ | [第四组独立病例和一次补充](independent-round4/README.md) |
| 换一批口语后会实际读到哪个来源？ | [第五组自由提问的独立首发和 Chromium 抽查](source-selection-exam/README.md) |
| 工作人员自己选择事项并确认后，界面能查回什么？ | [常用问题的独立双浏览器验收](guided-entry/README.md) |
| 口语解析改动后，已公开的三组题有哪些增益和退化？ | [同入口、同题、两版对照](free-question-regression/README.md) |
| 独立日常问法会触发哪些实际读取？ | [五个合成病例的首轮和复测](free-question-followup/README.md) |
| 只问护理交班时，底层有没有多读医生原件？ | [第二批原问与逐笔读取](free-question-holdout/README.md) |
| 含人名和前一班次的现场提问能查到什么？ | [第三批原问与浏览器证据](free-question-field/README.md) |
| 独立封存的编号和班次六题能否从自然口语直接完成？ | [六题与时间冲突复核](free-question-numbered/README.md) |
| 旧版本真实写入的数据库能否升级？ | [三个服务进程中的旧库和重试](upgrade/README.md) |
| 24,000 笔交班记录上，分页结果和时段查询耗时如何？ | [完整结果、查询计划和索引对照](register-scale/README.md) |

两种助手策略使用相同的中文问句处理、终端账号、业务数据库和事实核对规则。线上默认使用通过探针选出的工具。旧版应用的接口可用性单独保留，旧策略的分数来自候选版本内用于比较的服务进程。所有病例、人员和业务动作均为合成演练。

最终读取器按原规则重跑了前四组。前两组完成 3/17、9/18，第三组结构化业务完成 5/14，第四组含一次补充的完整流程完成 4/12。真实姓名或别称无法在终端获准的病例数据中独立核对。自由提问遇到未能核实的范围会澄清。常用问题的操作结果单独计算。[前两组逐项成绩](known-regressions.json) · [第三组](independent-round3/candidate-5-regression.md) · [第四组](independent-round4/candidate-5-known-regression.md)

发版源码在 macOS 共收集 1,235 个测试。后端 882 项通过，Chromium 配置 353 项通过，WebKit 配置 349 项通过、4 项按已有引擎条件跳过。仓库中的常用问题脚本也在同一源码上复跑，三个对照组保持 5/5、5/5、2/5。[全量回归分组与环境](release-validation.json)
