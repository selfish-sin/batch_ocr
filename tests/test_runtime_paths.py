"""运行时路径契约：源码态不变、冻结态可写/只读分叉。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from core import runtime_paths as rp

ROOT = Path(__file__).resolve().parents[1]


def test_source_mode_paths_unchanged():
    assert rp.is_frozen() is False
    assert rp.resource_root() == ROOT
    assert rp.writable_root() == ROOT
    assert rp.default_output_dir() == Path.cwd() / "output"
    assert rp.ensure_runtime_files() == []


def test_frozen_mode_splits_resource_and_writable(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle"
    app_dir = tmp_path / "app"
    bundle.mkdir()
    app_dir.mkdir()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(app_dir / "BatchOCR.exe"))

    assert rp.is_frozen() is True
    assert rp.resource_root() == bundle
    assert rp.writable_root() == app_dir
    assert rp.default_output_dir() == app_dir / "output"


def test_frozen_bootstrap_copies_defaults_without_overwrite(monkeypatch, tmp_path):
    bundle = tmp_path / "bundle"
    app_dir = tmp_path / "app"
    bundle.mkdir()
    app_dir.mkdir()
    (bundle / "config.yaml").write_text("bundle-config", encoding="utf-8")
    (bundle / "model_cards.json").write_text('{"bundle": true}', encoding="utf-8")
    (bundle / ".env.example").write_text("STRUCT_LLM_API_KEY=\n", encoding="utf-8")
    (bundle / ".env").write_text("SECRET=must-not-copy\n", encoding="utf-8")
    # 用户已改过的配置：首次复制必须跳过，不能被包内默认覆盖
    (app_dir / "config.yaml").write_text("user-config", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(app_dir / "BatchOCR.exe"))

    copied = rp.ensure_runtime_files()

    assert copied == ["model_cards.json", ".env.example"]
    assert (app_dir / "config.yaml").read_text(encoding="utf-8") == "user-config"
    assert (app_dir / "model_cards.json").read_text(encoding="utf-8") == '{"bundle": true}'
    assert (app_dir / ".env.example").exists()
    assert not (app_dir / ".env").exists(), "真实 Key 文件绝不能由包内复制生成"


@pytest.mark.parametrize("name", ["config.yaml", "model_cards.json", ".env.example"])
def test_frozen_bootstrap_idempotent(monkeypatch, tmp_path, name):
    bundle = tmp_path / "bundle"
    app_dir = tmp_path / "app"
    bundle.mkdir()
    app_dir.mkdir()
    (bundle / name).write_text("bundle", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    monkeypatch.setattr(sys, "executable", str(app_dir / "BatchOCR.exe"))

    assert rp.ensure_runtime_files() == [name]
    assert rp.ensure_runtime_files() == []
