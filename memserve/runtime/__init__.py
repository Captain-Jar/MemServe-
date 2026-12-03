"""基座（M16 配置与时钟 / M17 持久化访问层）。

对外接口文件：config.py、clock.py、store.py、repositories.py（02 §3）。
业务模块不得绕过 M17 直写 DB、不得直调系统时间函数（datetime.now / time.time 等，D7；静态检查见 tests/unit/test_no_direct_time.py）。
migrations.py 为设计期 DDL 脚本（可独立执行导出 scripts/sql/schema.sql，勿手改导出物）。
"""
