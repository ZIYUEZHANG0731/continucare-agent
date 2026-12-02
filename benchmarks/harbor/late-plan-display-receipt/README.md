# 复诊日期显示回执跨改签

任务固定在公开提交 `50164c6285f083d1099144c6c8c19f25838d8a76`。手机日期完整进入前台视口后，原版显示回执若在医生签发新版之后才到达，原样代码返回 409，患者回看时缺少原日期。独立宿主回放在 Chromium 和 WebKit 均复现了这个顺序。参考修复给同一合成流程返回 204，历史中有一条原日期及其签发时间。 [固定公开源码](https://github.com/ZIYUEZHANG0731/continucare-agent/tree/50164c6285f083d1099144c6c8c19f25838d8a76)

题面给出已有 HTTP 路由与请求格式。验收逐条检查正常当前回执与只加载未显示的对照、换版后及时到达、恰好五分钟和超出一毫秒、连续签发、错版证明和入口换发、进程重启后的继续确认及幂等回放、停用恢复、院内当前授权及原记录的医院与患者主体。一条流程内要全部成立。验证器通过独立回环 HTTP 服务使用临时 SQLite、合成角色和医院桩。旧主体不一致的模拟仅写入一次性的合成导入库。

| 宿主版本 | 完整通过 | 奖励 |
| --- | ---: | ---: |
| 原样提交 | 5/10 | 0 |
| 接受旧版有效回执但没有首次改签时限 | 8/10 | 0 |
| 用最近一次签发作为时限起点 | 9/10 | 0 |
| 按首次替换和原始授权校验 | 10/10 | 1 |

上述评分来自宿主运行。[分流程结果](host-results.json)

```sh
python host_check.py --repo /path/to/continucare-agent --output /tmp/date-history-host.json
```

环境用固定发布归档和 Python 依赖，运行时只需要回环。多阶段镜像从源码阶段取应用、必要运行配置和署名。教育及临床资料位均加载自编合成占位；既有评测数据留在任务工作镜像之外。测试及参考修复在 Harbor 的独立目录下。容器验收需在 Harbor 运行环境另行执行。 [Harbor 任务结构与奖励字段](https://docs.harborframework.com/tasks/overview)

```sh
harbor run --path late-plan-display-receipt --agent nop
harbor run --path late-plan-display-receipt --agent oracle
```
