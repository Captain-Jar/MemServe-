# V7 验证结论：tiktoken 编码下载缓存 + WAL 命名卷（通过）

| 项 | 值 |
|---|---|
| 日期 | 2026-12-04 |
| 判定 | **通过**（tiktoken 首调 ≤30s；WAL 在命名卷上全部行为正常；崩溃恢复一条不丢） |
| 环境 | 容器 `memserve:dev`（python:3.13-slim）：Python 3.13.18 / SQLite 3.46.1 / WSL2 Linux 6.18.58.1 / compose 内存上限 2g / 数据落 named volume `memserve_data:/app/data`（D9） |
| 脚本 | `scripts/verify/v7_tiktoken_wal.py`（子命令 tiktoken / wal / crash-write / crash-recover / io-compare） |
| 原始数据 | `scripts/verify/results/V7-tiktoken.json`、`V7-wal.json`、`V7-crash.json`、`V7-io.json` |
| 依据 | 02-整体架构设计.md §1.2 V7 / §5 D9；T1.4 已预检 WAL，本次补正式判定 |

## 数据路径（2026-12-04 规范修订）

- 临时库（`v7_wal.db` / `v7_crash.db` / `v7_ioprobe.db`）与 tiktoken 缓存目录默认落
  **验收专用命名卷** `memserve_verify_data:/app/verify-data`（脚本 `--data-dir` 默认值），
  **禁止写生产数据卷 `/app/data`**。验收卷与生产卷同为 named volume（同存储驱动），
  「WAL 在命名卷上」的验证口径不变；io-compare 默认对照目录相应为 `/app/verify-data` vs `/app/bindprobe`。
- 结果 JSON：容器内落 `/tmp/verify-results/V7-*.json`（`docker cp` 取出后归档 `scripts/verify/results/`）。
- 下文「验证方法」与 `results/V7-*.json` 中的 `/app/data` 为**首次执行时**的历史路径，数字有效性不变。

## 验证方法

1. **tiktoken**：清空验证专用缓存目录（named volume 上 `/app/data/tiktoken_cache_v7`）后，
   首次 `get_encoding("cl100k_base")` + encode 计时；再测缓存命中第二次调用。
2. **WAL 命名卷**：`PRAGMA journal_mode` 断言 wal；2 写线程 × 750 条（约 2KB/条）+ 2 读线程 × 500 次
   并发（每线程独立连接）；轮询 -wal 文件体积观察自动 checkpoint；`wal_checkpoint(TRUNCATE)` + `integrity_check`。
3. **崩溃演练**：写入端关自动 checkpoint（`wal_autocheckpoint=0`），提交 100 条标记数据留在 WAL，
   打印 READY 后挂起；宿主机 `docker kill --signal KILL` 杀容器（等价进程崩溃，不 close 不 checkpoint）；
   新容器打开同一 DB 验证 WAL 恢复。
4. **小 IO 对照**：同一镜像内，命名卷 `/app/data` vs bind mount `/app/bindprobe`（NTFS 源码目录挂入），
   各 500 次单行插入事务 + 500 次点查。

## 实测数据（容器内）

### tiktoken（判定 ≤30s）

| 项 | 值 |
|---|---|
| 首次调用（含下载 1,681,126 B 编码文件） | **2.97s** ✓ |
| 缓存命中第二次调用 | <0.01s |
| 缓存落点 | named volume（重启容器不重复下载） |

### WAL 命名卷（判定全部行为正常）

| 项 | 值 |
|---|---|
| journal_mode / synchronous | wal / NORMAL(1) ✓ |
| 并发（2 写 × 750 + 2 读 × 500） | 1500 条全部落库，**0 错误**，0.58s |
| wal_autocheckpoint | 1000 页（默认）；写入结束后 WAL 已被自动 checkpoint 清空（手动 TRUNCATE 时 log=0） |
| -wal 峰值体积 | 64.1MB（见下方观察项） |
| checkpoint(TRUNCATE) / integrity_check | busy=0，WAL 归零 ✓ / ok ✓ |

**观察项（非异常）**：持续读线程会推迟 passive 自动 checkpoint 的 WAL 回卷，
并发期间 -wal 峰值 64MB（2g 上限内无风险）；写停止后自动 checkpoint 正常完成。
生产读负载为 5 QPS 间歇查询，不会形成持续读压；记录备查。

### 崩溃演练（判定已提交数据一条不丢）

| 项 | 值 |
|---|---|
| SIGKILL 前 | 100 条已提交，WAL 3,675,072 B（未 checkpoint，最坏时机） |
| 重启恢复 | **100/100 条**，标记行 100/100，integrity_check ok，checkpoint busy=0 ✓ |

注：本项验证存储层崩溃恢复；任务状态启动回收（AC-005-1）归 T2.8，不在本项范围。

### 小 IO 对照（D9 决策依据，记录项非门禁）

| 落点 | 写均耗时/op | 写 P95 | 读均耗时/op | 读 P95 |
|---|---|---|---|---|
| named volume `/app/data` | 0.127ms* | 0.052ms | 0.009ms | 0.012ms |
| bind mount `/app/bindprobe`（NTFS） | 4.451ms | 5.735ms | 0.155ms | 0.169ms |

\* 写均值含首条建库/迁移开销，P95 更能代表稳态。
**bind mount 写慢约 35 倍、读慢约 17 倍**——D9「数据目录必须命名卷」决策依据坐实。

## 判定结论

**通过**。tiktoken 下载在容器网络内 3s 级（远小于 30s 时限）；WAL 在命名卷上
生效 / 并发 / checkpoint / 崩溃恢复全部正常；命名卷 vs bind mount 差距支撑 D9 挂载策略。
T1.1/T1.4 存储与容器基座维持现方案，无需回退。

## 不通过时的回退与影响面（本次未触发）

- tiktoken 超时：排查容器 DNS/出网；或预置编码文件进镜像/卷（部署项，不改业务）。
- WAL 异常：排查 Docker Desktop 存储后端（WSL2）配置；仍异常 → 数据目录改容器内可写层 +
  定期热备份到卷（**须重评备份口径**，03-数据库设计.md §11）。影响面：T1.1/T1.4。
