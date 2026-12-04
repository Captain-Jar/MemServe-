"""命令行入口：serve / mcp-stdio 两个子命令（02-整体架构设计.md §4）。

serve：bootstrap 六步启动序列（T1.7）；mcp-stdio：D3 薄代理（T3.6），
启动先探测主服务，不在运行则明确报错退出（禁静默失败 / 禁自行另起实例）。
"""

import argparse
import sys


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="memserve",
        description="MemServe：可治理的长期记忆服务（单命令启动，先回收后监听）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # serve：服务本体（裸机日常开发 / 容器 CMD 均走此入口）
    p_serve = sub.add_parser("serve", help="启动服务（先回收 running 任务，后开始监听）")
    p_serve.add_argument("--config", default="memserve.toml", help="TOML 配置路径（默认 memserve.toml）")
    p_serve.add_argument("--host", default=None, help="覆盖配置中的监听地址（容器内用 0.0.0.0）")
    p_serve.add_argument("--port", type=int, default=None, help="覆盖配置中的监听端口")

    # mcp-stdio：薄代理，由 MCP 客户端拉起；要求主服务已在运行（D3，T3.6 落地）
    p_stdio = sub.add_parser("mcp-stdio", help="MCP stdio 薄代理（由 MCP 客户端拉起，要求主服务已运行）")
    p_stdio.add_argument("--base-url", default=None, help="主服务地址（默认 MEMSERVE_BASE_URL 或 http://127.0.0.1:8000）")
    p_stdio.add_argument("--key", default=None, help="调用方 Key（默认环境变量 MEMSERVE_CALLER_KEY）")
    return parser


def main(argv=None):
    args = _build_parser().parse_args(argv)
    if args.command == "serve":
        try:
            from memserve.runtime import bootstrap
        except ImportError:
            print("启动编排尚未实现（计划 T1.7）：当前为包骨架，仅验证 CLI 与依赖安装。", file=sys.stderr)
            return 2
        return bootstrap.run(config_path=args.config, host=args.host, port=args.port)
    if args.command == "mcp-stdio":
        from memserve.adapters import mcp_stdio
        forwarded = []
        if args.base_url is not None:
            forwarded += ["--base-url", args.base_url]
        if args.key is not None:
            forwarded += ["--key", args.key]
        return mcp_stdio.main(forwarded)
    return 2


if __name__ == "__main__":
    sys.exit(main())
