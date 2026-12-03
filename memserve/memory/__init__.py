"""记忆域（M07 路由 / M08 合并 / M09 裁决 / M10 状态机与治理 / M11 打分 / M14 清理）。

对外接口文件：lifecycle.py、edit.py、tags.py、forget.py、router.py、scoring.py（02 §3）。
解耦约束：全库仅 lifecycle.py 可写 state 字段；本包不得 import retrieval（M07 候选检索走 runtime 向量原语）。
"""
