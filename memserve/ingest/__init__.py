"""写入侧（M03 受理与幂等 / M04 队列与调度 / M06 提取流水线）。

对外接口文件：intake.py、queue.py（02 §3）。
解耦约束 1：queue.py / scheduler.py 不得 import worker.py / extract.py（同包不豁免）。
"""
