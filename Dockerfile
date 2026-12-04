# MemServe 统一镜像：技术验证与部署同一镜像（02-整体架构设计.md §5 D9 三档形态；日常开发在裸机）
# 基准镜像已裁决：python:3.13-slim（与开发机 3.13 对齐；必装依赖均有 manylinux wheel，无需 gcc）
FROM python:3.13-slim

WORKDIR /app

# uv 引导安装（仅此步用国内索引；项目依赖统一读 pyproject.toml 的 [[tool.uv.index]]，不散落 -i）
RUN pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ uv

# 先装依赖再拷源码：利用构建缓存，仅 pyproject.toml / uv.lock 变更才重建（D9 重建规则）
COPY pyproject.toml uv.lock README.md ./
COPY memserve ./memserve
# 可编辑安装（server 全量 extras）：指向 /app/memserve，配合源码 bind mount 实现「改代码只重启进程不重建镜像」
RUN uv pip install --system --no-cache-dir -e ".[server]"

# 静态前端（console/ 内容 MS4 实现，当前为占位目录）
COPY console ./console

# 非 root 运行（T1.7）：建普通用户并持有 /app（含 data 目录——named volume 首次挂载
# 会复制镜像内目录属主；已存在的旧卷需一次性 chown，见 docs/06-verify/T1.7-bootstrap启动验收.md）
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data /app/verify-data \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000
# 单进程单 worker（D2）；先回收后监听由 bootstrap 保证（T1.7）
CMD ["memserve", "serve", "--host", "0.0.0.0"]
