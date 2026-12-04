# 测试约定（实现阶段）

测试目录结构（02-整体架构设计.md §4）：`unit/` 按包单测（M05/M17 专项对齐 01-功能模块梳理.md §9）、`integration/` 跨模块接缝（01 §5.3 的 25 条）、`ac/` 102 条 AC 验收用例（对齐 docs/02-design/00-AC测试映射.md）。

## 强制约定

1. **并发类 AC 必须显式设置 worker 并发 ≥2**（2026-12-04 裁决）：AC-025-1 / AC-025-2 / AC-025-3 的测试用例必须在配置中显式设置 `internal.worker_concurrency >= 2`，**不得依赖配置默认值**。理由：`worker_concurrency = 1` 时竞态根本无法触发，用例会「通过」但什么都没验证。配置层允许 ≥1 是为调试与降级（裁决保留），测试侧不适用该宽松口径。
2. **时间一律经可注入时钟**：测试用 `FakeClock`（runtime/clock.py）显式推进，不用 freezegun、不 patch 系统时间（D7）；`memserve/` 下直调系统时间由 test_no_direct_time.py 静态拦截。
3. **存储直连判据**：同一 SQLite 文件只读连接（URI mode=ro，G7/G12 口径），判据字段（content_history / last_seen_at / tags / source_task_id 等）直读确认，不经业务接口自证。
4. **mock 注入走 M05 边界**：LLM/embedding mock 经 llm/mock.py 注入面（记录调用次数与毫秒时间戳），不在业务模块内 patch。
5. **33 项默认值防写歪**：test_config_defaults.py 逐项独立断言（不用循环），与需求文档第 7 节双向核对；改默认值必须先核对冻结需求，对不上先报告。

## 运行方式

- 裸机（日常开发档）：`uv run pytest tests/unit -q`
- 容器（技术验证档，性能/兼容性数字以此为准，D9）：镜像只含运行时（tests/docs/scripts 等被 .dockerignore 排除），仓库级一致性测试需补挂载；pytest 不在 server extras 内，运行时临时安装（`--rm` 容器即弃）。**镜像非 root（T1.7），`uv pip install --system` 无权限——用 `--target /tmp/pydeps` + PYTHONPATH**（T2.9 实测修正）。Git Bash 下必须加 `MSYS_NO_PATHCONV=1`，否则 `-v` 的容器侧路径会被 MSYS 改写成 Windows 路径导致挂载失效（2026-12-04 实测踩坑）：

  ```bash
  MSYS_NO_PATHCONV=1 docker compose run --rm --no-deps \
    -v ./tests:/app/tests -v ./docs:/app/docs -v ./scripts:/app/scripts \
    -v ./memserve.toml.example:/app/memserve.toml.example:ro \
    -v ./CLAUDE.md:/app/CLAUDE.md:ro -v ./Dockerfile:/app/Dockerfile:ro \
    -v ./docker-compose.yml:/app/docker-compose.yml:ro -v ./.dockerignore:/app/.dockerignore:ro \
    memserve bash -c "uv pip install --target /tmp/pydeps --no-cache-dir pytest pytest-asyncio pytest-cov >/dev/null 2>&1 && PYTHONPATH=/tmp/pydeps python -m pytest tests/unit -q"
  ```

- 集成测试（tests/integration，T2.9）：完整装配（真实存储/向量/线程 + mock 模型，禁外部网络）；
  容器内 DB 落验收命名卷 /app/verify-data（与生产同存储形态，exercise WAL + named volume），
  裸机落 pytest tmp_path。运行：`uv run pytest tests/integration -q`（裸机）或上述容器命令
  改 `tests/integration`。验收卷属主：镜像已建 /app/verify-data（新卷首挂复制属主）；
  既有旧卷需一次性 `docker compose run --rm --no-deps --user root memserve chown appuser:appuser /app/verify-data`。

  基准与压测脚本归 memserve/eval/（T1.6 起）。
