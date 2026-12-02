# 从回拨交接的失败操作生成回归

Hypothesis 的状态机驱动医生、护士、患者与终端的实际 ASGI 接口。每步对照独立记录的当前责任人、未结任务、交接是否接手、回访与预约次数，并检查 SQLite 外键。时钟和调度由演练控制，以覆盖出院日程截止时 worker 延迟的情形。每条路径使用全新的合成库。[Hypothesis 状态机文档](https://hypothesis.readthedocs.io/en/latest/stateful.html) · [项目与 MPL-2.0 许可](https://github.com/HypothesisWorks/hypothesis)

在已安装项目开发依赖的独立虚拟环境中运行。Hypothesis 只用于生成和缩减测试操作。

```sh
python -m pip install hypothesis==6.170.27
PYTHONPATH=. python -m pytest -q -s benchmarks/callback-handoff/test_callback_stateful.py
PYTHONPATH=. python benchmarks/callback-handoff/minimize.py
```

缩减器找到遗漏时输出形成问题的最少已找到步骤并返回 1，给定搜索未发现遗漏时返回 0。在修复前的服务上，反例缩到两步：截止时 worker 尚未更新、终端把病例交给新护士。旧版在转交时只查询已生成任务，随后 worker 才建立当日回访，接手者看不到它的交接记录。修复后，转交在当前病例的写事务内先结算已到期的签到，再保存需接手的任务。

状态机使用最多 80 个有效样本、每条至多 12 步。一次公开脚本回放实际调用了 124 次序列构造，其中含生成器在采样过程中的重试。共执行 5 次晚于截止且先于调度的交班、64 次重开数据库、73 次近况更正。每次运行打印实际操作数。没有使用病区数据，操作频率不能用于预测真实发生率。
