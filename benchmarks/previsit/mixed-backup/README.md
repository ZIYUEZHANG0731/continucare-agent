# 匿名诊前字段组合的混合版本备份验证

独立验收从 `0841af09fb4321488e80dd9d01bac437bf6a9099` 和候选源树各启动一个本机 Uvicorn 进程，并用两个版本各自的官方 `--pilot --db ... --backup-to ...` 命令操作合成长期库。先封存 [验收协议](PROTOCOL.md)，随后读取候选。所有写入仅发生在一次性库，源码和报告都在隔离目录。

## 复现

旧 operator 的全库复制会把新建的 `orthopedic_prompt_shape_counts` 带入导出数据库。它的显式清理名单早于这张表，仍能成功执行完整性检查和正常备份。实测旧副本包含原库全部非零桶，恢复后新版终端仍读得到。新版 operator 自带的显式清理产出空组合。两版产物的病例、计划、诊前轮次和事件、工作区提示决策摘要均与源库相同，完整性及外键检查通过。两份恢复库的原终端凭据均返回 401，终端凭新合成凭据可核对原签发，旧病例已按备份规定停用。源库匿名组合原样保留。

滚动混跑期间旧进程正常保存业务事件，且新版可读。新版看见来自旧版的同形状草稿，再保存同一组字段时，该动作不构成它观察到的组合变更。旧端成功写入的新形状也不会形成匿名桶。同号跨进程重发返回原业务回执，真实并发的两次运行分别观察到旧版本先写和新版本先写。两者都只有一个事件；前者匿名计数为 0，后者为 1。新版暂停状态对两个默认版本的提示界面一致可见。新版处理暂停状态下的不同形状计入单独的停用桶。部署中需要带覆盖范围解释此汇总，混跑期保留已观察样本，无需追补历史草稿。

## 最小修改和有效范围

在 `pilot_recovery.sql` 建立 `followup_backup_snapshots` 后创建 `AFTER INSERT` 触发器。发布版旧 operator 已会向**复制后的数据库**写入此标记。复制会随源库复制触发器，因此旧和新 operator 生成的新备份均为空桶。分离的守护候选已通过全新库启动、旧库升级、同时运行两版、两个版本导出和独立恢复。必须使用此定义顺序，因 `ortho_previsit.sql` 在快照表之前加载，放在那里会漏验全新库。候选自带的新版显式清理可继续保留。

旧产物打开时只安装触发器，原有匿名桶仍在，此边界同样实测。把该恢复库再用新版正式备份，或在安装触发器后用已测的旧 operator 再正式备份，所得新副本为空，原恢复库保持原样。本报告验证两个具体官方实现及其 SQLite 构造，覆盖有快照标记的导出路径。任意文件级复制、其它历史版本、其它站点和环境未纳入本地对照。

## 复跑

把本包放入单独临时目录，`REPOSITORY` 为生产证据所对应的项目 Git 仓库，`CANDIDATE` 为待验证的未加触发器候选源码目录。用同一仓库的[首版诊前复跑说明](../profile-evaluation/README.md)还原候选，将说明中的 `$run_dir/app` 作为 `CANDIDATE`。候选相关文件 SHA-256 见 `profile-candidate.sha256`。按现有项目支持 Python 安装本机依赖即可。程序会运行版本各自的正常 CLI，工作库、合成凭据、HTTP 进程日志均会随临时目录清理。

```sh
mkdir old new guarded
git -C "$REPOSITORY" archive 0841af09fb4321488e80dd9d01bac437bf6a9099 | tar -x -C old
rsync -a --exclude=.git --exclude=.venv --exclude=__pycache__ "$CANDIDATE/" new/
rsync -a new/ guarded/
git -C guarded apply ../schema-guard.patch
python -m venv .venv
. .venv/bin/activate
python -m pip install -r old/requirements-v2.txt 'httpx>=0.28,<1'
python replay_mixed.py --old old --new new --output baseline.replay.json
python replay_mixed.py --old old --new guarded --guarded --output guard.replay.json
python replay_mixed.py --old old --new new --restore-with guarded --output legacy.replay.json
```

三个随包报告包含匿名桶、进程权限结果、业务摘要、SQLite 检查和备份实验状态。并发抢先的版本由实际时序决定，报告以原回执和一个事件计幂等，允许相应匿名桶有 0 或 1 次。
