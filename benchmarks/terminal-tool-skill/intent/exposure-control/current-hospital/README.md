# 正式医院端历史读取补证

以 `28de4a01c1c22874e37ab39110856cbc01a12b07` 的冻结应用启动本机 HTTP 服务和合成医院预约服务。通过普通终端账号登录，按正常业务接口签发计划、转派护士并保存回拨。脚本推进合成时钟并触发一次正常签到调度，结果只取自授权 HTTP 响应。输出仅保留状态、字段、计数和匹配结果。

| 历史题的取证要求 | 当前医院端的同义合成复测 |
| --- | --- |
| R8-03 实际交班发生的时刻 | 交班窗口返回一条 `open_contact`，时间等于签到截止。再次转派后，当前工作台和精确病例搜索只返回最新一次交班时间。原请求回执仍能确认保存，响应只有 `saved`。旧交班的发生时刻仍缺原件。 |
| R8-06 某笔原预约是否办结 | 接班护士使用「登记这笔预约回拨已完成」对应的 `completed_booking`，授权终端按病例和日期查询 `/api/team/callback-register`。在两笔同日预约中用原约时间定位唯一记录，返回原计划版次、办结时间及护士，关联尝试数为一。对照使用一般联系办结，提交同样成功，原约的办结字段为空。 |

历史冻结读取器以交班窗口和当时的读取约定取证，将原预约办结归为 `unsupported_fact`。本次核对的是正式版现有的原预约登记能力及证据适用条件。一般联系办结形成的历史记录仍缺原约关联。本包是两个同义场景的定性补证，历史八条回放及主评分沿用原结果。[历史 HTTP 回放](../http/README.md)

## 复跑

从项目根目录运行，使用项目虚拟环境。

```bash
set -e -o pipefail
suite="$PWD/benchmarks/terminal-tool-skill/intent/exposure-control/current-hospital"
continu_python="$PWD/.venv/bin/python"
scratch="$(mktemp -d)"
git archive 28de4a01c1c22874e37ab39110856cbc01a12b07 | tar -xf - -C "$scratch"
for zone in UTC Asia/Shanghai; do
    (
        cd "$scratch"
        TZ="$zone" PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$scratch:$scratch/tests_v2" \
            "$continu_python" "$suite/probe.py"
    ) > "$scratch/evidence.json"
    cmp "$scratch/evidence.json" "$suite/evidence.json"
done
```
