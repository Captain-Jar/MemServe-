"""embedding.dim 语义单测（2026-12-04 修订，落实 03 §4.1「不硬编码 512」）。

口径：
- dim 默认 None：不参与启动校验，以 schema_meta.embedding_dim 为准；
- 显式填值：作为期望值校验，与 meta 不一致拒绝启动（报错文案固定）；
- meta 尚无维度（从未向量化）：返回配置值（None 表示待首次向量化写入 meta）。
比对原语 = vectors.resolve_embedding_dim（bootstrap T1.7 消费）。
"""

import pytest

from memserve.runtime.config import Config, ConfigError, load_config
from memserve.runtime.store import Store
from memserve.runtime.vectors import resolve_embedding_dim


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "dim.db")
    yield s
    s.close()


def _set_meta_dim(store, dim: int):
    with store.transaction() as conn:
        conn.execute(
            "INSERT INTO schema_meta (meta_key, meta_value) VALUES ('embedding_dim', ?)",
            (str(dim),),
        )


# ---------- 配置面 ----------


def test_default_dim_is_none():
    """默认 None，不硬编码 512（03 §4.1）。"""
    assert Config().embedding.dim is None


def test_toml_dim_omitted_loads_as_none(tmp_path):
    f = tmp_path / "memserve.toml"
    f.write_text('[embedding]\nmodel = "BAAI/bge-small-zh-v1.5"\n', encoding="utf-8")
    assert load_config(f).embedding.dim is None


def test_explicit_dim_still_positive(tmp_path):
    """显式填值仍受 ge=1 护栏：dim=0 加载期报错。"""
    f = tmp_path / "bad.toml"
    f.write_text("[embedding]\ndim = 0\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_config(f)
    assert "embedding.dim" in str(exc_info.value)


# ---------- 启动比对原语 ----------


def test_no_meta_returns_configured(store):
    """从未向量化：meta 无键 → 返回配置值（None = 待首次向量化写入）。"""
    assert resolve_embedding_dim(store, None) is None
    assert resolve_embedding_dim(store, 512) == 512


def test_meta_present_dim_none_skips_check(store):
    """dim=None 不参与校验：以 meta 为准，任意 meta 维度都不报错。"""
    _set_meta_dim(store, 1024)
    assert resolve_embedding_dim(store, None) == 1024


def test_meta_present_dim_match(store):
    _set_meta_dim(store, 512)
    assert resolve_embedding_dim(store, 512) == 512


def test_meta_present_dim_mismatch_rejects(store):
    """显式 dim 与 meta 不一致 → 拒绝启动，报错文案固定（03 §4.2 步 3）。"""
    _set_meta_dim(store, 512)
    with pytest.raises(ConfigError) as exc_info:
        resolve_embedding_dim(store, 768)
    assert str(exc_info.value) == (
        "配置 dim=768 与 meta 维度 512 不一致；若确认更换模型，请执行全量重建"
    )
