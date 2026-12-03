"""时钟单测（T1.3）：固定时刻 / advance 推进 / 实例隔离 / 生产实现口径。"""

import time

import pytest

from memserve.runtime.clock import FakeClock, SystemClock


def test_fake_clock_fixed_start():
    """固定起点返回该值（Unix 毫秒口径）。"""
    clock = FakeClock(start_ms=1_700_000_000_000)
    assert clock.now_ms() == 1_700_000_000_000
    # 不推进时多次读取不变（虚拟时钟不随系统时间走）
    assert clock.now_ms() == 1_700_000_000_000


def test_fake_clock_advance_one_hour():
    """advance(3600_000) 后 +1 小时。"""
    clock = FakeClock(start_ms=1_700_000_000_000)
    clock.advance(3_600_000)
    assert clock.now_ms() == 1_700_000_000_000 + 3_600_000


def test_fake_clock_advance_accumulates():
    clock = FakeClock(start_ms=0)
    clock.advance(1000)
    clock.advance(500)
    assert clock.now_ms() == 1500
    assert clock.advance(0) == 1500  # 推进 0 合法，时刻不变


def test_fake_clock_instances_independent():
    """两个实例互不影响（不用全局单例的理由）。"""
    a = FakeClock(start_ms=1000)
    b = FakeClock(start_ms=2000)
    a.advance(5000)
    assert a.now_ms() == 6000
    assert b.now_ms() == 2000


def test_fake_clock_rejects_negative_and_non_int():
    clock = FakeClock(start_ms=0)
    with pytest.raises(ValueError):
        clock.advance(-1)
    with pytest.raises(TypeError):
        clock.advance(1.5)
    with pytest.raises(TypeError):
        FakeClock(start_ms="0")


def test_system_clock_unix_ms():
    """生产实现：Unix 毫秒，与系统时间一致（容差 1s），不做时区换算。"""
    before = time.time_ns() // 1_000_000
    value = SystemClock().now_ms()
    after = time.time_ns() // 1_000_000
    assert before <= value <= after
    assert isinstance(value, int)
