"""模型网关（M05）：LLM 提取 / 矛盾判定 / embedding 向量化统一出口。

对外接口文件：gateway.py、errors.py、mock.py（02 §3）。
业务模块不得绕过本包直连模型 API；embedding 默认外部 OpenAI 兼容 API（D4）。
"""
