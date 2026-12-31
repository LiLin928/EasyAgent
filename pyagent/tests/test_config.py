"""M2 配置装配验收测试。

对应 specs/02-config.md §11 的 7 条验收标准 + 边界情形。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pyagent.config import (
    BootOptions,
    BundleSpec,
    ComposedConfig,
    ConfigError,
    Entry,
    Patch,
    PatchOrigin,
    boot,
    compose,
    dump_config,
)
from pyagent.config.patch import apply_patches, find_by_id
from pyagent.config.types import BundleSpec as _BS  # noqa: F401
from pyagent.config.yaml_loader import load_patch_file, parse_patch_list
from pyagent.kernel import Context, FiberState


def _bundles_dir() -> Path:
    import pyagent.config as cfg

    return Path(cfg.__file__).parent / "bundles"


def _base_bundles() -> list[BundleSpec]:
    d = _bundles_dir()
    return [BundleSpec("base", str(d / "base.yml"))]


def _three_bundles() -> list[BundleSpec]:
    d = _bundles_dir()
    return [
        BundleSpec("base", str(d / "base.yml")),
        BundleSpec("sandbox", str(d / "sandbox.yml")),
        BundleSpec("web", str(d / "web.yml")),
    ]


# ---------------------------------------------------------------------------
# 1. 空根配置 + 三个 bundle → 能生成完整条目树
# ---------------------------------------------------------------------------

def test_empty_root_plus_three_bundles_produces_full_tree():
    composed = compose(BootOptions(bundles=_three_bundles()))
    ids = [e.id for e in composed.entries]
    assert ids == [
        "kernel", "session", "llm", "tools", "agent", "prompt", "skill",
        "plan",
        "subagent",
        "projects",
        "sandbox", "approval", "fs",
        "server", "web",
    ]
    # 每个条目都带来源
    assert all(e.origin is not None for e in composed.entries)
    assert composed.entries[0].origin.layer == "bundle"


# ---------------------------------------------------------------------------
# 2. 四层 patch 依次覆盖，后者胜出
# ---------------------------------------------------------------------------

def test_four_layers_last_wins(tmp_path: Path):
    profile = tmp_path / "profile.cordis.patch.yml"
    profile.write_text(
        "- id: agent\n  config: { maxParallelToolCalls: 2, maxTurns: 20 }\n",
        encoding="utf-8",
    )
    home = tmp_path / "home.cordis.patch.yml"
    home.write_text(
        "- id: agent\n  config: { maxParallelToolCalls: 3, maxTurns: 20 }\n",
        encoding="utf-8",
    )
    overlay = tmp_path / "overlay.yml"
    overlay.write_text(
        "- id: agent\n  config: { maxParallelToolCalls: 1, maxTurns: 20 }\n",
        encoding="utf-8",
    )

    composed = compose(BootOptions(
        bundles=_base_bundles(),
        profile_patch=str(profile),
        home_patch=str(home),
        overlays=[str(overlay)],
    ))
    agent = composed.by_id("agent")
    assert agent is not None
    assert agent.config["maxParallelToolCalls"] == 1   # overlay 最后胜出
    # 来源也应是最后一个覆盖它的层
    assert agent.origin.layer == "overlay"


# ---------------------------------------------------------------------------
# 3. config 整块替换：patch 只给部分字段时其余字段丢失（预期行为）
# ---------------------------------------------------------------------------

def test_config_replacement_drops_omitted_fields(tmp_path: Path):
    overlay = tmp_path / "o.yml"
    overlay.write_text("- id: agent\n  config: { maxParallelToolCalls: 2 }\n",
                       encoding="utf-8")
    composed = compose(BootOptions(bundles=_base_bundles(), overlays=[str(overlay)]))
    agent = composed.by_id("agent")
    assert agent.config == {"maxParallelToolCalls": 2}
    # base 原本的 maxTurns 被整块替换掉了（这是设计行为）
    assert "maxTurns" not in agent.config


# ---------------------------------------------------------------------------
# 4. 同层 patch 能定位到本层刚 insert 的行（立即建索引）
# ---------------------------------------------------------------------------

def test_same_layer_patch_targets_just_inserted_entry(tmp_path: Path):
    patch_file = tmp_path / "same_layer.yml"
    patch_file.write_text(
        "- insert:\n"
        "    - id: newthing\n"
        "      name: some.module\n"
        "      config: { a: 1 }\n"
        "- id: newthing\n"
        "  config: { a: 2 }\n",
        encoding="utf-8",
    )
    composed = compose(BootOptions(bundles=[], overlays=[str(patch_file)]))
    entry = composed.by_id("newthing")
    assert entry is not None
    assert entry.config == {"a": 2}


# ---------------------------------------------------------------------------
# 5. name 断言不匹配时跳过并 warn，不误改
# ---------------------------------------------------------------------------

def test_name_mismatch_skips_and_warns(tmp_path: Path):
    warnings, warn = _collect()
    patches = [
        Patch(insert=[Entry(id="x", name="correct.module", config={"v": 1})]),
        Patch(id="x", name="wrong.module", config={"v": 99}),
    ]
    result = apply_patches([], patches, warn)
    entry = find_by_id(result, "x")
    assert entry is not None
    assert entry.config == {"v": 1}              # 未被错误修改
    assert any("name" in w and "wrong.module" in w for w in warnings)


def test_missing_target_warns_not_fails():
    warnings, warn = _collect()
    result = apply_patches([], [Patch(id="nope", config={"a": 1})], warn)
    assert result == []
    assert any("not found" in w for w in warnings)


def test_patch_without_id_warns():
    warnings, warn = _collect()
    apply_patches([], [Patch(config={"a": 1})], warn)
    assert any("id is required" in w for w in warnings)


# ---------------------------------------------------------------------------
# 6. --dump-config 输出与 boot() 内部条目深比较相等
# ---------------------------------------------------------------------------

def test_dump_config_equals_boot_internal_entries(tmp_path: Path):
    overlay = tmp_path / "o.yml"
    overlay.write_text("- id: tools\n  config: { mode: 'ptc' }\n", encoding="utf-8")
    options = BootOptions(bundles=_base_bundles(), overlays=[str(overlay)])

    composed = compose(options)
    text = dump_config(composed)

    # 解析 dump 回来的 YAML，逐条与内部条目比较
    import yaml
    dumped = yaml.safe_load(text)
    assert dumped is not None
    assert len(dumped) == len(composed.entries)
    for raw, entry in zip(dumped, composed.entries):
        assert raw["id"] == entry.id
        assert raw["name"] == entry.name
        assert raw.get("config") == entry.config
        assert bool(raw.get("disabled", False)) == entry.disabled

    # boot() 走同一条 compose 路径：比较 boot 结果与 compose 结果
    result = boot(options)
    assert [e.id for e in result.composed.entries] == [e.id for e in composed.entries]
    assert [e.config for e in result.composed.entries] == [e.config for e in composed.entries]


# ---------------------------------------------------------------------------
# 7. 删掉 llm 条目后，启动不崩溃，readiness 报告显示 agent 为 pending
# ---------------------------------------------------------------------------

def test_remove_llm_keeps_agent_pending_and_boot_succeeds(tmp_path: Path):
    overlay = tmp_path / "no-llm.yml"
    overlay.write_text(
        "- insert:\n"
        "    - id: agent\n"
        "      name: pyagent.examples.agent_plugin\n"
        "      config: { maxParallelToolCalls: 4 }\n",
        encoding="utf-8",
    )
    # 先确认 base 的 llm 存在，再禁用：直接不用 llm —— 用禁用方式
    # 用 overlay 显式 disabled 掉 llm
    overlay.write_text(
        "- id: llm\n  disabled: true\n",
        encoding="utf-8",
    )
    options = BootOptions(bundles=_base_bundles(), overlays=[str(overlay)])
    composed = compose(options)
    assert composed.by_id("llm").disabled is True

    result = boot(options)   # 不崩溃
    readiness = {r["id"]: r for r in result.readiness()}
    assert readiness["agent"]["state"] == FiberState.PENDING.value
    assert "llm" in readiness["agent"]["inject"]
    # 其它无关条目仍能 ACTIVE
    assert readiness["tools"]["state"] == FiberState.ACTIVE.value
    # pending 报告里能列出 agent
    assert any(p["id"] == "agent" for p in result.pending())


# ---------------------------------------------------------------------------
# 附加：boot 全量三 bundle 可加载
# ---------------------------------------------------------------------------

def test_boot_with_all_bundles_all_active():
    composed = compose(BootOptions(bundles=_three_bundles()))
    assert all(not e.disabled for e in composed.entries)

    result = boot(BootOptions(bundles=_three_bundles()))
    assert len(result.failed) == 0, result.failed
    states = {r["id"]: r["state"] for r in result.readiness()}
    for eid in ("kernel", "session", "llm", "tools", "agent", "prompt",
                "sandbox", "approval", "fs", "server", "web"):
        assert states[eid] == FiberState.ACTIVE.value, (eid, states[eid])
    assert result.ctx.try_resolve("agents") is not None
    assert result.ctx.try_resolve("web_server") is not None


# ---------------------------------------------------------------------------
# 附加：YAML 语法错误带文件与行号
# ---------------------------------------------------------------------------

def test_yaml_syntax_error_reports_file_and_line(tmp_path: Path):
    bad = tmp_path / "bad.yml"
    bad.write_text("- id: x\n  config: [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError) as exc:
        load_patch_file(str(bad))
    msg = str(exc.value)
    assert str(bad) in msg
    assert "line" in msg.lower() or ":" in msg


# ---------------------------------------------------------------------------
# 附加：重复 id 失败
# ---------------------------------------------------------------------------

def test_duplicate_id_fails(tmp_path: Path):
    f = tmp_path / "dup.yml"
    f.write_text(
        "- insert:\n"
        "    - id: same\n      name: a\n"
        "    - id: same\n      name: b\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError) as exc:
        compose(BootOptions(overlays=[str(f)]))
    assert "duplicate" in str(exc.value)


# ---------------------------------------------------------------------------
# 附加：group 内条目定位
# ---------------------------------------------------------------------------

def test_group_entries_patchable():
    patches = [
        Patch(insert=[Entry(id="grp", name="g", group=True, config=[])]),
        Patch(insert=[Entry(id="child", name="c", config={"v": 1}), ], id="grp"),
        Patch(id="child", config={"v": 2}),
    ]
    warnings, warn = _collect()
    result = apply_patches([], patches, warn)
    child = find_by_id(result, "child")
    assert child is not None
    assert child.config == {"v": 2}


# ---------------------------------------------------------------------------
# 附加：YAML 解析 → 数据类往返
# ---------------------------------------------------------------------------

def test_yaml_patch_parse_roundtrip(tmp_path: Path):
    f = tmp_path / "p.yml"
    f.write_text(
        "- insert:\n"
        "    - id: a\n      name: m\n      config: { k: v }\n"
        "- id: a\n  disabled: true\n",
        encoding="utf-8",
    )
    patches = load_patch_file(str(f))
    assert len(patches) == 2
    assert patches[0].insert is not None and patches[0].insert[0].id == "a"
    assert patches[1].id == "a" and patches[1].disabled is True


# ---------------------------------------------------------------------------
# 附加：origin 记录
# ---------------------------------------------------------------------------

def test_origin_recorded_per_layer(tmp_path: Path):
    profile = tmp_path / "p.yml"
    profile.write_text("- id: llm\n  config: { provider: x }\n", encoding="utf-8")
    composed = compose(BootOptions(bundles=_base_bundles(), profile_patch=str(profile)))
    llm = composed.by_id("llm")
    assert llm.origin.layer == "profile"
    assert str(profile) in llm.origin.source


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _collect():
    warnings: list[str] = []
    return warnings, warnings.append
