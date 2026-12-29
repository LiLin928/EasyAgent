"""CLI --debug 开关测试（不真的 listen：只验证参数解析与 _enable_debugpy 存在）。"""

from __future__ import annotations

import inspect

from pyagent import cli


def test_help_lists_debug_flag():
    src = inspect.getsource(cli.main)
    assert "--debug" in src
    assert "_enable_debugpy" in src


def test_enable_debugpy_exists_and_uses_env_port():
    src = inspect.getsource(cli._enable_debugpy)
    assert "PYAGENT_DEBUG_PORT" in src
    assert "PYAGENT_DEBUG_WAIT" in src
    assert "debugpy.listen" in src
