"""接入层（M01 三端适配器 / M02 鉴权与隔离）。

对外接口文件：http_routes.py、mcp_server.py、sdk.py、context.py（02 §3）。
sdk.py 仅依赖 httpx，不得 import 服务端内部模块。
"""
