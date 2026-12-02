# 同一发布版本的跨系统回归

以 `28de4a01c1c22874e37ab39110856cbc01a12b07` 的完整 Git 归档为准。1186 个 pytest 节点分为 835 个可独立执行的后端及应用合同、351 个需要实际浏览器的工作流。后者由 348 个使用浏览器 fixture 的用例和 3 个直接启动 Chromium 的 TLS 用例组成。Linux 和 macOS 从同一源码各自收集。固定名单逐项互斥，并集等于全部收集项。[后端名单](backend-nodes.txt.gz) · [浏览器名单](browser-nodes.txt.gz)

## 同一归档的实测结果

| 环境与范围 | 结果 |
| --- | --- |
| macOS arm64，Python 3.13.3，Chromium 全量 | 1,186 通过 |
| macOS arm64，Python 3.13.3，WebKit 全量首次 | 1,181 通过、4 个仅适用 Chromium 的节点跳过、1 失败 |
| macOS arm64，Python 3.11.18 和 3.15.2，UTC 后端 | 两个独立环境各 835/835，SQLite 均为 3.54.1 |
| 断网 Linux arm64，Python 3.13.18，UTC | 常规后端 834/834、独占默认峰值 1/1、Chromium 351/351，SQLite 为 3.40.1 |

WebKit 首发失败是医护答复回执场景中，患者仍在等待第二条问题的回复，测试却要求出现「给随访护士留言」。同一归档独立重复五次，两次通过、三次在同一行失败。调整慢读取的前置状态后，原位置恢复正常，撤掉忙时保护的负对照仍能抓到旧缺陷。该阶段的五次重复另在医生手动刷新时观察到已展开原文被收起一次。后续另用受控的新计划 GET 复现这次原文折叠，并针对医生手动更新时的展开状态修复。整套数字对应表中归档。[后续改动与复测](../../docs/iterations.md#医生手动更新计划期间展开了原答复)四个专属跳过涉及真实 TLS 合成域名解析和虚拟平台认证器。[分片计数、版本和归档摘要](results.json)

## 本机复跑

从含上述提交的完整仓库运行，以当前发布的开发依赖安装 Chromium 和 WebKit。每个引擎可以直接运行整套。不同引擎、分片或运行次数的通过项分别计数。

```sh
suite="$PWD/benchmarks/release-validation"
work=$(mktemp -d)
mkdir "$work/app" "$work/lists"
git archive 28de4a01c1c22874e37ab39110856cbc01a12b07 | tar -xf - -C "$work/app"
gzip -dc "$suite/backend-nodes.txt.gz" > "$work/lists/backend.txt"
gzip -dc "$suite/browser-nodes.txt.gz" > "$work/lists/browser.txt"
python -m venv "$work/venv"
"$work/venv/bin/pip" install -r "$work/app/requirements-v2-dev.txt" \
  -r "$work/app/requirements-v2-push.txt" -r "$work/app/requirements-v2-passkeys.txt" \
  'pytest==8.4.2' 'playwright==1.65.2' 'httpx==0.29.0'
"$work/venv/bin/python" -m playwright install chromium webkit
(cd "$work/app" && CONTINUCARE_V2_BROWSER_ENGINE=chromium "$work/venv/bin/python" -m pytest -q)
(cd "$work/app" && CONTINUCARE_V2_BROWSER_ENGINE=webkit "$work/venv/bin/python" -m pytest -q)
```

先确认所收集的用例和两份冻结名单完全相同。以下命令也能发现合并名单中的重复条目。

```sh
(cd "$work/app" && "$work/venv/bin/python" -m pytest --collect-only -q) > "$work/collected.log"
awk '/^tests_v2\/.*::/' "$work/collected.log" | LC_ALL=C sort > "$work/collected.txt"
cat "$work/lists/backend.txt" "$work/lists/browser.txt" | LC_ALL=C sort > "$work/frozen.txt"
cmp "$work/collected.txt" "$work/frozen.txt"
test "$(uniq "$work/frozen.txt" | wc -l | tr -d ' ')" = 1186
```

只验后端时可使用 `python -m pytest -q "@$work/lists/backend.txt"`。跨小版本检查使用独立的 macOS arm64 解释器与依赖环境。uv 0.13.12 仅用于获得本机未安装的解释器，安装目录与缓存置于本次临时目录，应用依赖保持一致。采用时维护仓约 9.29 万星，当天有更新，许可为 Apache-2.0 或 MIT。[uv 的 Python 管理说明](https://docs.astral.sh/uv/guides/install-python/) · [维护与许可](https://github.com/astral-sh/uv)

## 断网 Linux 复跑

在有 Docker 的 arm64 Linux 运行环境中，基于同一源码归档只读挂载运行。构建阶段下载基础镜像、系统和浏览器依赖。实测镜像使用 Debian bookworm、CPython 3.13.18、SQLite 3.40.1、Playwright 1.65.2 的 Chromium headless shell。测试阶段关闭外部网络，应用使用回环地址。以下命令承接前文已解包的文件。

```sh
mkdir "$work/build"
cp "$suite/Dockerfile" "$work/build/"
cp "$work/app/requirements-v2.txt" "$work/app/requirements-v2-passkeys.txt" \
  "$work/app/requirements-v2-push.txt" "$work/build/"
docker build -t continucare-release-check "$work/build"
peak='tests_v2/test_ward_rehearsal.py::test_two_shift_ward[peak]'
awk -v peak="$peak" '$0 != peak' "$work/lists/backend.txt" > "$work/lists/regular.txt"
docker run --rm --network none --cpus=0.9 --memory=600m --memory-swap=600m \
  -e TZ=UTC -v "$work/app:/repo:ro" -v "$work/lists:/lists:ro" \
  continucare-release-check python -m pytest -q -p no:cacheprovider @/lists/regular.txt
docker run --rm --network none --cpus=2 --memory=1986422374 --memory-swap=1986422374 \
  -e TZ=UTC -v "$work/app:/repo:ro" \
  continucare-release-check python -m pytest -q -p no:cacheprovider "$peak"
docker run --rm --network none --shm-size=384m --cpus=1.7 --memory=2g --memory-swap=2g \
  -e TZ=UTC -v "$work/app:/repo:ro" -v "$work/lists:/lists:ro" \
  continucare-release-check python -m pytest -q -p no:cacheprovider @/lists/browser.txt
```

实际浏览器运行按原收集次序每隔三项取一项，各片 117 个互斥节点，在三份独立容器中执行。复跑可串行运行整份浏览器名单。镜像中的系统包解析取决于构建时的软件源，精确实测镜像标识与运行结果一并记录。

## Linux 独占峰值和业务原件

六核、8 GiB 的 Linux 虚拟机中，常规容器的限制为 0.9 CPU、600 MiB，834 个常规节点通过。另将完整病区峰值放入空闲机器上的 2 CPU、1,986,422,374 字节容器，禁用交换。默认 96 例、48 路 HTTP 并发与压力档 192 例、96 路 HTTP 并发分别通过。原样运行各耗时 30.27、43.31 秒。在另两次加取证的运行中（32.29、43.93 秒），原号、重复次数、唯一行数为 72/72/72 和 144/144/144。逐笔核对趋势、原文和版次。两个档位各有 12、24 次丢弃首次回包后主动查询和同号重试，均落在原来的一行。峰值沿用原用例启动 Uvicorn 的方式。在普通 CLI 启用有界排队的容量另有独立对照。[原始回归与独立诊断的分项计数](linux-backend.json)

旧版在 0.9 CPU、600 MiB 的整套测试中曾收到一次病例 GET 提前断连。在同上限另做的峰值复测中，两次通过，一次最初的近况写入响应为 503，未执行到这笔原请求的常规重试，落库情况未取得。后续取证另观察到 SQLite 写锁等待到限后的 `storage_busy`。这些不同运行中的观察不足以证明首次 GET 断连的原因。最终代码在低资源的三次独立诊断中均完成，部分普通业务动作仍遇过存储忙。验收未放宽原断言。

在前述 Docker 命令中给峰值进程加 `-e CONTINUCARE_WARD_STRESS=1` 即可跑压力档。额外核对 HTTP 回执与 SQLite 原行时，可从项目根目录执行下例。插件仅观察这个合成峰值节点。其输出含次数、状态与匹配结果，复跑时间取决于实际资源。

```sh
mkdir "$work/peak-output"
docker run --rm --network none --cpus=2 --memory=1986422374 --memory-swap=1986422374 \
  -v "$work/app:/repo:ro" -v "$suite:/observe:ro" -v "$work/peak-output:/out" \
  -e TZ=UTC -e PYTHONPATH=/observe -e CC_NONBROWSER_OUT=/out -e CONTINUCARE_WARD_STRESS=1 \
  continucare-release-check python -m pytest -q -p no:cacheprovider -p peak_receipts "$peak"
```

相同 Git 归档的三个 Chromium 分片各通过 117 项，三个容器均正常退出，cgroup 的 OOM kill 均为零。此前全量的六个失败在最终整套中通过。[各分片时间、完整性和退出状态](linux-browser.json)
