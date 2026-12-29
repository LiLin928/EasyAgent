"""pyagent.config — 配置装配（空根 + 有序 patch 层叠）。

对应 dsh: packages/boot/app-boot/、vendor/include/。

对外入口：``compose()`` / ``boot()`` / ``dump_config()``。
"""

from .boot import (
    PROFILE_ROOT_CONFIG,
    BootResult,
    ComposedConfig,
    boot,
    compose,
    dump_config,
    resolve_plugin,
)
from .types import BootOptions, BundleSpec, Entry, Patch, PatchOrigin
from .yaml_loader import ConfigError, load_patch_file, load_yaml_document, parse_patch_list

__all__ = [
    "PROFILE_ROOT_CONFIG",
    "BootResult",
    "ComposedConfig",
    "boot",
    "compose",
    "dump_config",
    "resolve_plugin",
    "BootOptions",
    "BundleSpec",
    "Entry",
    "Patch",
    "PatchOrigin",
    "ConfigError",
    "load_patch_file",
    "load_yaml_document",
    "parse_patch_list",
]
