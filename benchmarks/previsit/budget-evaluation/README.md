# 骨科诊前的探针预算与续跑独立验收

10 个合成工作流及判据在查看第二版候选前固定。普通患者经本机 Uvicorn 保存草稿，普通医院终端导出匿名分布。每次 CLI 都在独立进程运行。观察器通过应用本来的 TestClient 逐次记录患者路由状态、HTTP 方法和响应正文字节。裸 `python -m continucare_v2.previsit_adaptive` 另与观察版逐字节对照。全部病例、授权和文件均在本机生成，报告只存存在位、聚合成本及匿名状态。

## 结果

| 场景处置 | 数量 |
| --- | ---: |
| 完整达成 | 6 |
| 达成并对不可证实的分项合宜弃答 | 3 |
| 部分达成 | 1 |
| 错给 | 0 |

共 25 项正确事实、3 项合宜弃答、1 项未覆盖。

- 预算 0、1、2 实际执行 0、1、2 次发现提交。全空和全满两个正控制均返回 200。四次发现提交后仍有两个可能规则，五次才唯一确定三项齐备或整组留空。
- 同一源按累计预算 2、4、5 分三次运行，实际新增 2、2、1 次。完成轨迹和一次运行的结论等价。固定验收可以在之后单独请求，每臂七项中各实际确认提交六次。已完成验收的检查点续读零新请求。首版无预算或续跑入口，默认照常执行五次发现提交和另计的十二次固定验收提交。
- 同一发布但分布已改变、不同清单摘要、缺少控制、响应状态与分类矛盾、传输截断，以及输出路径已存在的场景均在新提交前拒绝。一次信号测试让应用返回了第一条新发现的真实 HTTP 400，随后终止该合成进程，原完整报告保持，目标目录未出现可被误读的新报告。续跑从已保存证据开始，未落盘的那次实际请求可能重新发生。
- 主动暂停后的分布可作合成演练输入，患者实际提交规则保持，提示仍处于暂停。早期数据库副本经正常恢复登录得到空分布并要求复核，不能续用原库报告。测试的备份不保留历史计数。
- B906 只有一套现场可导出的已发布资料。替代清单是合法格式的合成 CLI 输入，测试从不同清单继续时的实际拒绝，未测两套不同正式发布同时导出。B908 使用真实非纸面 400 和普通会话 401 测内部反馈分类。公开 CLI 没有注入此类结果的入口。对任意作者写入的检查点，报告的无密钥摘要和一致性复算不独立证明原始来源。未测试整机断电及同内容但不同机构的匿名文件身份区分。

## 实测成本

一次完成的预算版发现有 22 次 GET、25 次 POST，18,328 字节响应正文，含 5 次实际确认提交。首版同口径为 22 次 GET、24 次 POST，预算版将两个控制拆为可分别计量和续跑的步骤。固定验收原提示臂为 31 次 GET、29 次 POST 和 25,820 字节，候选臂为 39 次 GET、33 次 POST 和 40,471 字节。验收的临床路径及每臂实际提交次数维持不变。

十题计入的正常外层 HTTP 共 148 次 GET、99 次 POST 和 136,401 字节。CLI 观察器汇总 69 次发现提交、96 次固定验收提交。合计不包括用于核对输出的一次裸 CLI，还另观察到信号测试进程的一次真实提交。

## 复跑

在仓库根目录用项目 Python 依赖执行。候选和首版分别从已冻结 Git 对象与 gzip 补丁重建，应用文件校验完成后使用普通患者与终端入口。由于候选当时包含并行的应用改动，补丁覆盖的是实际运行树。

```sh
set -e
suite="$(cd benchmarks/previsit/budget-evaluation && pwd)"
previous="$(cd benchmarks/previsit/profile-evaluation && pwd)"
scratch="$(mktemp -d)"

restore() {
  dest="$1"
  base="$2"
  patch="$3"
  manifest="$4"
  mkdir "$dest"
  git archive "$base" continucare_v2 pyproject.toml requirements-v2.txt requirements-v2-dev.txt \
    | tar -x -C "$dest"
  gzip -dc "$patch" | git -C "$dest" apply --check
  gzip -dc "$patch" | git -C "$dest" apply
  (cd "$dest" && shasum -a 256 -c "$manifest")
}

restore "$scratch/baseline" 4ca77e255f63d3747e11522a2c46fc09d6fce4ce \
  "$previous/sources/profile-v1.patch.gz" "$previous/sources/profile-v1.sha256"
restore "$scratch/candidate" ec97f9f8b291719abd81b265998168a546c701f4 \
  "$suite/sources/profile-budget.patch.gz" "$suite/sources/profile-budget.sha256"

PYTHONDONTWRITEBYTECODE=1 python "$suite/verify.py" \
  --app "$scratch/candidate" --baseline "$scratch/baseline" \
  --ward-base benchmarks/terminal-tool-skill/frozen/v1 \
  --output "$scratch/report.json"
cmp "$scratch/report.json" "$suite/report.json"
```

`--group budget|scope-integrity|recovery` 可单独复跑。信号中断测试只终止由验收器启动的独立合成 CLI 子进程，不接触当前应用进程。
