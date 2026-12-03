"""M16 全局唯一可注入时钟（架构 D7，T1.3）。

口径：
- now_ms() 返回 Unix 毫秒（UTC），与数据库 INTEGER 毫秒口径一致（03 §2 时间戳约定），
  不做任何时区换算；展示层转换不在本模块职责内。
- 业务代码一律经 Clock 实例取时，禁止直调系统时间函数与 SQL 的 CURRENT_TIMESTAMP /
  date('now')（静态检查：tests/unit/test_no_direct_time.py）。
- 时钟实例通过依赖注入传递（构造函数 / 函数参数），**不用全局单例**——
  否则测试之间互相污染（D7 / 需求「全局唯一可注入时钟」指同一部署内共用一个实例，
  而非进程级全局变量）。

覆盖范围（七类时间逻辑全部从本模块取时，D7 验收物「时间逻辑清单 × 注入点核对表」的清单侧）：
1. 衰减 / 新鲜度（M11 scoring）
2. 保留期（M04 retain_until 设置 / M14 期满清理：failed 7d、extracted 90d、archived 30d、deleted 7d）
3. 退避（M04 next_retry_at = 失败时刻 + 基数×倍率^n）
4. 租约（M04 running 租约与续约、超时回收）
5. 幂等键保留期（M03 expires_at / M14 过期清理，7d）
6. content_hash 窗口（M03 去重窗口，24h）
7. 清理周期（M14 清理循环，24h）

实现：SystemClock（生产，读系统时间）；FakeClock（测试模式，固定起点 + advance 推进，
由 #33 时间注入开关启用，M16 bootstrap 装配）。
"""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """时钟协议：业务模块只依赖本协议，不依赖具体实现。"""

    def now_ms(self) -> int:
        """当前 Unix 毫秒（UTC）。"""
        ...


class SystemClock:
    """生产实现：读系统时间。time_ns 整除避免浮点精度损失。"""

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000


class FakeClock:
    """测试实现：可设固定起点，advance(ms) 显式推进；实例间互不影响。"""

    def __init__(self, start_ms: int = 0):
        if not isinstance(start_ms, int) or isinstance(start_ms, bool):
            raise TypeError(f"start_ms 应为整数毫秒，实际={start_ms!r}")
        self._now_ms = start_ms

    def now_ms(self) -> int:
        return self._now_ms

    def advance(self, ms: int) -> int:
        """推进虚拟时钟 ms 毫秒（不允许负值），返回推进后的时刻。"""
        if not isinstance(ms, int) or isinstance(ms, bool):
            raise TypeError(f"advance 应为整数毫秒，实际={ms!r}")
        if ms < 0:
            raise ValueError(f"advance 不允许负值：期望 >= 0，实际={ms}")
        self._now_ms += ms
        return self._now_ms
