"""控制台静态契约测试（T4.1）：迁移完整性 / 安全边界 / 真实 API 数据源 / 静态伺服。

固化任务 §一/§三 的硬约束：mock 已删、相对路径、sessionStorage（禁 localStorage）、
401 清空跳转、Key 不进 URL；静态伺服经 TestClient 实测（根挂载不遮蔽 API 路由）。
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from memserve.adapters.http_app import create_app
from memserve.ingest.intake import Intake
from memserve.ingest.queue import TaskQueue
from memserve.runtime import bootstrap
from memserve.runtime.clock import FakeClock
from memserve.runtime.config import Config
from memserve.runtime.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
CONSOLE = REPO_ROOT / "console"
PAGES = ["index.html", "memories.html", "memory-detail.html", "source.html",
         "conflicts.html", "tasks-failed.html", "task-query.html"]


def test_migration_seven_pages_and_assets():
    for page in PAGES:
        assert (CONSOLE / page).is_file(), page
    assert (CONSOLE / "assets" / "app.js").is_file()
    assert (CONSOLE / "assets" / "style.css").is_file()
    assert (CONSOLE / "README.md").is_file()
    assert not (CONSOLE / "assets" / "mock-data.js").exists()  # mock 必须删除
    assert not (REPO_ROOT / "docs" / "02-design" / "prototype").exists()  # 原目录删除


def test_pages_reference_app_js_not_mock():
    for page in PAGES:
        src = (CONSOLE / page).read_text(encoding="utf-8")
        assert "assets/app.js" in src, page
        assert "mock-data" not in src, page


def test_app_js_security_boundaries():
    src = (CONSOLE / "assets" / "app.js").read_text(encoding="utf-8")
    assert "sessionStorage" in src                 # Key 存 sessionStorage
    assert "localStorage" not in src               # 禁持久残留
    assert "fetch(" in src                         # 真实 API 数据源
    assert "/admin/whoami" in src                  # 登录真实校验
    assert "MS_DATA" not in src                    # mock 数据层零残留
    # 相对路径：不得硬编码任何域名/端口/协议绝对地址
    assert not re.search(r"https?://", src), "app.js 含绝对 URL（必须相对路径）"
    assert "localhost" not in src and "127.0.0.1" not in src
    # 401 处理：清空 + 跳回登录页
    assert re.search(r"status === 401[\s\S]{0,200}auth\.clear\(\)[\s\S]{0,100}index\.html", src)
    # Key 不进 URL：所有 fetch 路径不含 key 参数（Bearer 头携带）
    assert "Bearer" in src
    assert not re.search(r"[?&](key|admin_key)=", src)


def test_app_js_error_states_show_code_and_message():
    """错误态展示后端 code + message（不吞错）；三态函数存在。"""
    src = (CONSOLE / "assets" / "app.js").read_text(encoding="utf-8")
    assert "e.code" in src and "e.message" in src
    assert "加载中" in src          # 加载态
    assert "empty" in src           # 空态（原型样式类）
    assert "err-404" in src         # 错误态（原型样式类）


@pytest.fixture
def client(tmp_path):
    cfg = Config(internal={"mock": True}, keys=[{"key": "admin-key", "role": "admin"}])
    clock = FakeClock(start_ms=1_700_000_000_000)
    store = Store(tmp_path / "console.db")
    intake = Intake(store, cfg, clock)
    queue = TaskQueue(store, cfg)
    state = bootstrap.StartupState()
    app = create_app(state, store, cfg, clock, intake, queue)
    with TestClient(app) as c:
        yield SimpleNamespace(client=c, store=store)


def test_static_serving_pages(client):
    r = client.client.get("/")
    assert r.status_code == 200 and "MemServe" in r.text  # html=True → index.html
    for page in PAGES[1:]:
        assert client.client.get(f"/{page}").status_code == 200, page
    assert client.client.get("/assets/app.js").status_code == 200
    assert client.client.get("/assets/style.css").status_code == 200
    assert client.client.get("/assets/mock-data.js").status_code == 404  # mock 不可达


def test_static_mount_does_not_shadow_api(client):
    assert client.client.get("/healthz").status_code == 200
    assert client.client.get("/healthz").json()["status"] == "ok"
    r = client.client.get("/admin/whoami", headers={"Authorization": "Bearer admin-key"})
    assert r.status_code == 200 and r.json()["data"] == {"role": "admin"}
    # 未注册 API 路径仍 404（静态兜底不产生假 200）
    assert client.client.get("/v1/nonexistent").status_code == 404