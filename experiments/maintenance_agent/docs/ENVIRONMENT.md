# 环境契约（M20）

本轮不安装 PostgreSQL，也不伪造安装记录。下面是**实测事实**与**目标环境**的区分。

## 一、本机实测（2026-11-21）

| 项 | 事实 | 验证方式 |
|---|---|---|
| 解释器 A | `D:/anaconda/python.exe` 3.9.13，含 pytest 8.4.2、PyMuPDF 1.26.5、fastapi 0.128.8 | `python -V` / `import` |
| 解释器 B | 项目 `.venv` 3.9.13，`include-system-site-packages = false`，**缺 pytest 与 fitz** | `.venv/Scripts/python.exe -V`、doctor |
| PostgreSQL | `127.0.0.1:5432` 与 `:5433` 均拒绝连接；`psql` 不在 PATH | socket 探测 + `where psql` |
| psycopg | 未安装 | `importlib.import_module("psycopg")` |
| langgraph | 未安装；`D:/work/_lgtarget` 下有 0.5.4，但**只有** `checkpoint/base|memory|serde`，没有 `sqlite` / `postgres` 后端 | `PYTHONPATH=D:/work/_lgtarget python -c ...` |
| 外网 | PyPI 不可达，`uv pip install` 报 `tls handshake eof` | `uv pip install --target ... psycopg-binary` |
| uv 缓存 | 默认缓存目录不可写（ACL 拒绝）；`UV_CACHE_DIR` 指到 `$TEMP` 后可运行，但仍无外网 | 两次 `uv python list` |

## 二、因此 R01 的边界

- **可以**：只读证据链、PDF 页核验、授权台账、自检、反例。全部在本机实测通过。
- **不可以**：任何依赖 PostgreSQL 的 Case 持久化、LangGraph 检查点、跨进程恢复。
  这些不是"没写"，是"本机没有运行条件"，留到 R03 并需先解决联网或离线安装包。

## 三、目标环境（R03 之前必须落地）

```text
Python   3.12.x            # M20 原计划；当前 3.9 是遗留原因，非设计选择
PostgreSQL 16.x           # 本地实例，独立 database + 独立 role
psycopg  3.2.x            # [binary]
langgraph 0.5.x           # 与 langgraph-checkpoint-postgres 成对锁定
```

迁移与回退要求（R03 执行，不是本轮）：

1. 空库 `CREATE DATABASE partresolver_r03` → 跑迁移 → 跑回退 → 再跑迁移，全程可重复。
2. 迁移脚本只做加法；回退用独立 down 脚本，不用 `DROP SCHEMA public CASCADE`。
3. 数据库角色分离：`pr_app`（读写业务表）、`pr_readonly`（只读证据投影）。
4. 检查点表与业务表分 schema，避免回滚业务时连检查点一起丢。

## 四、阻塞项与下轮切入点

| 阻塞 | 影响 | 下轮切入点 |
|---|---|---|
| 无外网 / 无离线 wheel 仓库 | 装不了 psycopg、langgraph checkpointer | 负责人提供离线 wheel 或开放 PyPI 镜像；否则 R03 只能继续用 SQLite 检查点并声明降级 |
| 无 PostgreSQL 服务 | Case 持久化无法跨进程验证 | 装本地 PG 或用 Docker；二者都需要先解决上一条 |
| 支架未授权 | 支架正向场景无法交付 | 负责人或工程核验人签署配置/装配/位号/图纸页/BOM 行，见 `PENDING:BRACKET-AUTHORIZATION` |
