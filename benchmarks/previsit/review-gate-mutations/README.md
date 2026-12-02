# 人工复核资格的变异测试

如果八种字段组合都符合某种两字段规则，但固定七项没有通过，离线审查仍须写出拒绝状态和原因，并以退出码 1 结束。原有产品测试通过后，在固定源码上用 mutmut 3.10.0 只改动决定人工复核资格的函数。40 个可执行变体中，原测试发现 32 个。存活的八个包括六种原因码变化和两种拒绝状态值变化。后两种会令 CLI 把一次拒绝当作正常退出。

新增一条走真实合成患者提交的两字段规则回归。发现完成但未做固定验收、固定验收已拒绝，这两种状态分别核对。原来的成功路径也核对原因码。相同 40 个变体全部被发现，两个测试臂各自的正常代码分别通过 10 和 11 项专项回归。本比较覆盖一个已声明的函数和固定的变异集合。应用其它判断及真实院方采纳仍需单独验证。[逐变体结果](results.json) · [冻结范围](PROTOCOL.md)

工具限于独立开发环境。采用时核对了 BSD-3-Clause 许可、维护仓库及官方配置。2026-12-02 的公开仓库记录为 1,618 星，最近更新为同日。[mutmut 源码与许可](https://github.com/boxed/mutmut) · [官方配置文档](https://mutmut.readthedocs.io/en/latest/)

```sh
work=$(mktemp -d)
suite=benchmarks/previsit/review-gate-mutations
python3.13 -m venv "$work/venv"
"$work/venv/bin/pip" install -r "$suite/requirements.txt"
"$work/venv/bin/python" "$suite/replay.py" --repo "$PWD" --output "$work/results.json"
cmp "$work/results.json" "$suite/results.json"
```
