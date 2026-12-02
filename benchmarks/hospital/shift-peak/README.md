# 医院换班峰值回放

本目录复现院外随访的本机混合高峰。包含 20、60、120 活跃角色档位，以及终端工作台重复候选医护名单的传输对照。全部数据来自合成角色和病例。

- [冻结操作与容量协议](protocol.md)
- [原容量结果与未采用的投影复用](capacity.md)
- [终端字段、压缩、候选名单表示及浏览器验证](terminal-wire.md)
- [聚合结果与双顺序测量](evidence)

## 恢复源码

设置 `SOURCE_REPO` 为当前项目仓库，使用装有开发依赖的 Python。从本目录执行。仓库需要包含 `e483da6f791ac79b8d094b35b29b882c8959c4af` 与 `benchmarks/replay_checkout.py` 所需的复核资料 Git 对象。脚本调用项目的历史恢复入口，再应用一份小幅源码补丁，恢复历史实验用的精确业务代码。其余两个目录各在基线上应用一个候选补丁。三个应用树的每个文件均检查 SHA-256，缺失或多出文件也会报错。

```sh
package=$PWD
replay=$(mktemp -d)
python "$package/prepare.py" "$replay" --repo "$SOURCE_REPO"
```

候选差异以 gzip 保存，解压可直接查看源码。投影复用的实际变化在终端读取 SQL 与其 Python 投影内。

```sh
gzip -dc "$package/patches/02-projection-reuse.patch.gz"
```

## 复跑原容量

```sh
PYTHONPATH="$replay/baseline:$package" nice -n 10 python "$package/peak.py" \
  --roles 20 60 120 --output "$replay/capacity.json"
PYTHONPATH="$replay/baseline:$package" python "$package/equivalent.py" "$replay/baseline" "$replay/projection"

for mode in projection baseline projection; do
  result=$(mktemp "$replay/capacity-${mode}.XXXXXXXX")
  PYTHONPATH="$replay/$mode:$package" nice -n 10 python "$package/peak.py" \
    --roles 120 --output "$result"
done
```

混合回放即使超过延迟参考线也会先写完结果。退出码 1 表示至少一档未达到协议，历史高档存在这一情况。

## 复跑终端传输

```sh
PYTHONPATH="$replay/baseline:$package" python "$package/snapshot_wire.py" --output "$replay/field.json"
PYTHONPATH="$replay/baseline:$package" python "$package/varied_owner_snapshot.py" --output "$replay/varied.json"
PYTHONPATH="$replay/prototype:$package" python "$package/mixed_wire_compare.py" --output "$replay/mixed.json"
PYTHONPATH="$replay/prototype:$package" python "$package/hot_wire_compare.py" --output "$replay/hot.json"
PYTHONPATH="$replay/prototype:$package" python "$package/mixed_wire_compare.py" \
  --modes gzip-5 compact-gzip --output "$replay/pair.json"

for engine in chromium webkit; do
  CONTINUCARE_V2_BROWSER_ENGINE="$engine" PYTHONPATH="$replay/prototype:$package" python -m pytest -q -s \
    "$replay/prototype/tests_v2/test_terminal_wire_experiment.py"
done
```

浏览器需安装开发依赖对应的 Playwright 引擎。受控 JSON 解码使用真实浏览器与实际 HTTP 报文，试验原型单独保留。录取数据为聚合字节、延迟和行为检查。容量与传输回放脚本使用新建的本地合成 SQLite 库，退出时清除。
