# 数据与运行资产（公开仓库不包含大文件）

为保持 Git 仓库轻量，以下**合成数据大文件与派生运行资产**不随源码分发，放在 GitHub Releases 的
`data-v2`（或等效）资产中。源码中仍保留基线轻量目录/评测 JSON（`data/baseline_v2/eval/`、`corpus_v2/generated/`）。

## 需要的资产

| Release 资产名 | 放置位置 | 用途 |
|---|---|---|
| `sentinelops_data_v2.sqlite` | `data/baseline_v2/sentinelops_data_v2.sqlite` | v2 冻结 SQLite（约 398MB）；指标/异常/合同/工单快照只读来源 |
| `sentinelops_runtime_v2.tar.gz` | 解压到 `data/` 后得到 `data/runtime_v2/` | 合同库、合同原文件、块级/向量索引等派生资产；Chat/RAG/合同/报告/E2E 需要 |
| `experience.sqlite` | `data/experience/experience.sqlite` | 已发布 15 张经验卡的治理库种子；`/experience` 与 E2E 需要 |

> 这些文件都在 `.gitignore` 中，**不要提交**。`data/runtime_v2/` 应与 `sentinelops_data_v2.sqlite` 同一版本；
> 若只做离线单测，部分依赖冻结数据/运行资产的用例会自动 skip，其余单测可运行。

## 一键下载

三个资产已发布在 [data-v2 Release](https://github.com/Marlicon/sentinel-ops/releases/tag/data-v2)（仓库仍为 Private 时需先公开或使用已认证下载；公开后可直接用下面命令）：

```powershell
python -X utf8 scripts/fetch_public_data.py --base-url "https://github.com/Marlicon/sentinel-ops/releases/download/data-v2"
```

也可以把 `base-url` 设为本地目录（例如你已把三个资产放在 D 盘某目录）：

```powershell
python -X utf8 scripts/fetch_public_data.py --base-url "D:\sentinelops-data-v2"
```

脚本会下载/复制并解压到 `data/` 对应位置；已存在文件默认跳过（`--force` 覆盖）。
资产改名或分多次发布时，用 `--only baseline|runtime|experience` 只取某一部分，并手动放置对应文件。

## 资产制作参考（维护者）

在可运行、通过测试的私有工作树中打包：

```powershell
# 1) baseline SQLite
#    源：data/baseline_v2/sentinelops_data_v2.sqlite
# 2) runtime 派生目录（含 contracts.sqlite / chunk_index.sqlite / contracts/ 等）
tar -czf sentinelops_runtime_v2.tar.gz -C data runtime_v2
# 3) 经验治理库（已发布 active 卡）
#    源：data/experience/experience.sqlite
```

发布前用 `sha256sum`/`Get-FileHash` 记录校验值；不要打包 `.env`、真实模型 key、`data/actions.db`、
`data/conversations.sqlite`、`data/reports.db` 或任何本地开发库。

## 不含在 Release 的本地运行库

首次运行后应用会生成 `data/actions.db`、`data/conversations.sqlite`、`data/agent_runs.sqlite`、
`data/auth_sessions.sqlite`、`data/reports.db`、`data/experience/` 等运行状态；它们都是本机数据，
**不要提交或随 Release 分发**。E2E 使用自己的 `e2e/.tmp/run-*` 隔离目录，不读取/修改这些本地运行库。
