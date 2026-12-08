"""决策配置的前台入口回归（2026-12-04 起并入「模型」页第一屏）。

历史：12-01 因 Jev 管理区埋在模型页结构层下方、用户找不到，做成独立页签；
12-04 用户要求合并回模型页，因此本测试改为锁住：不再有独立页签，
Jev 判分与整页复核控件都挂在模型页、且在结构层之前（第一屏可见）。
"""

import json

import tkinter as tk
from tkinter import ttk

import gui

SAMPLE_CONFIG = """ocr:
  engines:
    auto_dispatch:
      lane_order: ["mineru-ocr"]
      max_lanes: 2
"""


def _descendants(widget):
    out = []
    for child in widget.winfo_children():
        out.append(child)
        out.extend(_descendants(child))
    return out


def _texts(widgets):
    texts = []
    for widget in widgets:
        try:
            text = str(widget.cget("text"))
        except Exception:
            continue
        if text:
            texts.append(text)
    return texts


def _combo_values(widgets):
    """收集所有下拉框的可选值（2026-12-04 起模型选择挪到卡片行）。"""
    values = []
    for widget in widgets:
        if isinstance(widget, ttk.Combobox):
            try:
                values.extend(str(v) for v in widget.cget("values"))
            except Exception:
                continue
    return values


def test_decision_tab_exposes_jev_controls(tmp_path, monkeypatch):
    try:
        root = tk.Tk()
    except Exception:
        import pytest
        pytest.skip("无可用 Tcl/Tk 环境")
    root.withdraw()

    cards = {
        "visual_cards": [{"id": "mineru-ocr", "name": "MinerU", "builtin": True}],
        "text_cards": [],
        "struct_cards": {"layers": []},
        "judge_cards": [{
            "id": "jev-judge", "name": "Jev", "api_key": "", "model_id": "MiniCPM-OCR-Jev",
            "api_key_env": "MODELBEST_API_KEY", "extra": {"threshold": 0.5, "mode": "jev"},
        }, {
            "id": "jev-judge-2", "name": "备选判分卡", "api_key": "",
            "model_id": "other-vlm", "api_key_env": "MODELBEST_API_KEY",
            "extra": {"threshold": 0.5, "mode": "generic"},
        }, {
            "id": "page-review", "name": "整页复核（VLM）", "api_key": "",
            "model_id": "mimo-v2.6-flash", "api_key_env": "TOKENRHYTHM_API_KEY",
            "extra": {"pages": 10, "threshold": 0.3},
        }],
        "slots": {"ocr": "mineru-ocr"},
        "removed_builtins": [],
    }
    cards_path = tmp_path / "cards.json"
    cards_path.write_text(json.dumps(cards, ensure_ascii=False), encoding="utf-8")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(SAMPLE_CONFIG, encoding="utf-8")

    monkeypatch.setattr(gui, "MODEL_CARDS_FILE", str(cards_path))
    monkeypatch.setattr(gui, "ENV_FILE", str(tmp_path / ".env"))
    monkeypatch.setattr(gui, "_GUI_CONFIG_FILE", str(config_path))
    monkeypatch.setattr(gui, "HISTORY_FILE", str(tmp_path / "history.json"))
    monkeypatch.setattr(gui, "SKIP_SIGNAL_FILE", str(tmp_path / "skip_signal"))
    monkeypatch.setattr(gui, "PAUSE_SIGNAL_FILE", str(tmp_path / "pause_signal"))
    monkeypatch.setattr(gui, "TrayIcon", None)
    monkeypatch.setattr(gui, "create_show_event", lambda: None)
    monkeypatch.setattr(gui, "_load_gui_config", lambda: {
        "tray": {"enabled": False, "close_to_tray": False},
        "notifications": {"enabled": False, "min_interval_seconds": 10},
        "batches": {"max_concurrent": 4},
    })

    app = gui.BatchOCRGUI(root)
    try:
        root.update_idletasks()
        tab_names = [app.notebook.tab(t, "text").strip()
                     for t in app.notebook.tabs()]
        assert "决策" not in tab_names, "决策配置已并回模型页，不应再有独立页签"

        decision_widgets = _descendants(app.tab_model)
        assert app._judge_body in decision_widgets, "Jev 区必须挂在模型页下"
        decision_texts = _texts(decision_widgets)
        combo_values = _combo_values(decision_widgets)
        # 模型选择在卡片行的下拉里（值不在 Label 文本上）
        assert any("MiniCPM-OCR-Jev" in v for v in combo_values)
        assert any("通过阈值" in t for t in decision_texts)
        assert any(t.strip() == "测试" for t in decision_texts)
        # 2026-12-04：多卡切换 + 整页复核也必须在同一页签可见
        assert any("当前生效" in t for t in decision_texts)
        assert any(t.strip() == "设为当前" for t in decision_texts)
        assert app._review_body in decision_widgets, "整页复核区必须挂在模型页下"
        assert any("mimo-v2.6-flash" in v for v in combo_values)

        # 第一屏可见：判分区必须在结构层之前 pack（否则重蹈 12-01「找不到」）
        children = app.tab_model.winfo_children()
        judge_idx = next(i for i, w in enumerate(children) if w is app._judge_frame)
        struct_idx = next(i for i, w in enumerate(children) if w is app._struct_frame)
        assert judge_idx < struct_idx, "决策区必须排在结构层之前"

        # 切换当前卡：core 仍取第一张启用的判分卡
        app._set_current_judge(app.cards["judge_cards"][1])
        assert app._judge_card()["id"] == "jev-judge-2"
        assert app.cards["judge_cards"][0]["id"] == "jev-judge-2"

        model_texts = _texts(_descendants(app.tab_model))
        assert not any("打开决策页" in t for t in model_texts), "跨页跳转提示应已移除"

        # 判分卡模型下拉直接列出结构层已配模型（2026-12-04 用户诉求）
        app.cards["struct_cards"]["layers"].append({
            "id": "llm-test1", "name": "池卡", "model": "pool-vlm",
            "base_url": "https://pool.example/v1/chat/completions",
            "api_key_env": "POOL_KEY", "enabled": True,
        })
        assert "pool-vlm" in app._llm_model_options()
        layer = app._struct_model_by_id("pool-vlm")
        assert layer["api_key_env"] == "POOL_KEY"
        # 打开判分卡编辑器：模型下拉必须含结构层模型，无「引用模型池卡」那一行
        app._edit_judge_card(app.cards["judge_cards"][0])
        dialogs = [w for w in root.winfo_children() if isinstance(w, tk.Toplevel)]
        dlg = dialogs[-1]
        try:
            texts = _texts(_descendants(dlg))
            assert not any("引用模型池卡" in t for t in texts)
            assert not any("须支持视觉输入" in t for t in texts)
            combos = [w for w in _descendants(dlg) if isinstance(w, ttk.Combobox)]
            pool_combo = next(c for c in combos if "pool-vlm" in c["values"])
            # 主动选中结构层模型 → Base URL 与 Key 环境变量自动带出
            pool_combo.set("pool-vlm")
            pool_combo.event_generate("<<ComboboxSelected>>")
            dlg.update_idletasks()
            entries = [w for w in _descendants(dlg) if isinstance(w, tk.Entry)]
            values = [w.get() for w in entries]
            assert "https://pool.example/v1/chat/completions" in values, values
            assert "POOL_KEY" in values, values
        finally:
            dlg.destroy()

        # 主界面卡片行的下拉直接切模型（用户反馈「不能选择现成 LLM」= 入口太深）
        review_card = app._review_card()
        app._set_card_model(review_card, "pool-vlm", lambda: None)
        assert review_card["model_id"] == "pool-vlm"
        assert review_card["base_url"] == "https://pool.example/v1/chat/completions"
        assert review_card["api_key_env"] == "POOL_KEY"
        saved = json.loads(cards_path.read_text(encoding="utf-8"))
        saved_review = next(c for c in saved["judge_cards"]
                            if c.get("id") == "page-review")
        assert saved_review["model_id"] == "pool-vlm"

        # 开关真实生效（2026-12-08）：GUI 勾选写 model_cards.json，
        # core 读同一份卡片——不能只改界面不落文件（历史假按钮）。
        from core.jev_sampling import judge_config
        from core.page_review import review_settings
        for card in list(app.cards["judge_cards"]):
            if (card.get("id") != "page-review"
                    and card.get("type") != "page_review"):
                app._toggle_judge(card, tk.BooleanVar(value=False))
        app._toggle_judge(app._review_card(), tk.BooleanVar(value=False))
        saved = json.loads(cards_path.read_text(encoding="utf-8"))
        assert judge_config({}, cards=saved)["enabled"] is False
        assert review_settings({}, cards=saved)["enabled"] is False
        app._toggle_judge(app._review_card(), tk.BooleanVar(value=True))
        saved = json.loads(cards_path.read_text(encoding="utf-8"))
        assert review_settings({}, cards=saved)["enabled"] is True
    finally:
        root.destroy()


def test_judge_summary_text_and_snapshot_copy():
    stats = {"books": 1, "judge": {"scored": 12, "low": 3, "errors": 1}}
    assert gui.judge_summary_text(stats) == (
        "Jev 抽查 12 块，低分 3 块（建议复核），判分失败 1 块")
    assert gui.judge_summary_text({}) == ""

    snap = gui.settlement_snapshot([], [], stats, [])
    stats["judge"]["scored"] = 99
    assert snap["stats"]["judge"]["scored"] == 12
