"""卡片 Key 只进 .env：变量名解析、保存清空、落盘清洗（不启动 Tk）。

2026-11-29 事故：`deepseek-ocr` 不在静态映射里，保存对话框就把明文 Key
写回了 model_cards.json（git 跟踪文件）。这里锁住三条防线。
"""

import gui


class _Fake:
    """只借用被剥离出来的纯方法，不起 Tk。"""

    _card_env_names = gui.BatchOCRGUI._card_env_names
    _pool_env_for_card = gui.BatchOCRGUI._pool_env_for_card
    _pool_fallback_env = gui.BatchOCRGUI._pool_fallback_env
    _card_key_env_name = gui.BatchOCRGUI._card_key_env_name
    _scrub_card_keys = gui.BatchOCRGUI._scrub_card_keys
    _derived_env_name = staticmethod(gui.BatchOCRGUI._derived_env_name)
    _ENV_KEY_FOR_CARD = gui.BatchOCRGUI._ENV_KEY_FOR_CARD

    def __init__(self, cards=None):
        self.cards = cards or {"visual_cards": [], "text_cards": [],
                              "struct_cards": {"layers": []}}
        self.written = {}

    def _write_env(self, updates):
        self.written.update(updates)


def test_env_names_from_static_map_and_card_declaration():
    f = _Fake()
    # 静态映射
    assert f._card_env_names({"id": "mineru-ocr"}) == (
        "MINERU_API_KEYS", "MINERU_API_KEY")
    # 卡片顶层声明（u2-ocr 用的就是这种）
    assert f._card_env_names({"id": "custom_1", "api_key_env": "U2OCR_API_KEY"}) == (
        "U2OCR_API_KEY",)
    # 卡片 extra 声明（deepseek-ocr）
    assert f._card_env_names(
        {"id": "deepseek-ocr", "extra": {"api_key_env": "SILICONFLOW_EVAL_KEY"}}) == (
        "SILICONFLOW_EVAL_KEY",)
    # 新增文档级手动卡：GUI 保存的 Key 必须落到适配器读取的变量
    assert f._card_env_names({"id": "paddleocr-vl-1.8"}) == (
        "PADDLE_AISTUDIO_TOKEN",)
    assert f._card_env_names({"id": "paddleocr-vl-1.6"}) == (
        "PADDLE_AISTUDIO_TOKEN",)
    assert f._card_env_names({"id": "somark-ocr"}) == ("SOMARK_API_KEY",)
    # TeleOCR 双 Key 池：GUI 保存 Key 走池优先，单 Key 变量作兜底；
    # 静态映射优先于卡片 extra.api_key_env，否则界面改 Key 会被池覆盖。
    assert f._card_env_names({"id": "teleocr-parse", "extra": {
        "api_key_env": "TELEOCR_API_KEY"}}) == (
        "TELEOCR_API_KEYS", "TELEOCR_API_KEY")
    # 都没有 → 空
    assert f._card_env_names({"id": "custom_2"}) == ()


def test_pool_cards_expose_pool_and_fallback_env():
    """池卡能被 _pool_env_for_card 识别，_card_key_env_name 仍写单 Key 兜底。"""
    f = _Fake()
    for cid, pool in (("mineru-ocr", "MINERU_API_KEYS"),
                      ("teleocr-parse", "TELEOCR_API_KEYS")):
        card = {"id": cid}
        assert f._pool_env_for_card(card) == pool
        assert f._pool_fallback_env(card) == pool.replace("_KEYS", "_KEY")
        assert f._card_key_env_name(card) == pool.replace("_KEYS", "_KEY")


def test_single_key_var_never_returns_pool_var():
    """池卡要写单 Key 变量，不能把 Key 塞进 MINERU_API_KEYS。"""
    f = _Fake()
    assert f._card_key_env_name({"id": "mineru-ocr"}) == "MINERU_API_KEY"


def test_derived_env_name_is_stable_and_safe():
    assert gui.BatchOCRGUI._derived_env_name("custom_1795848732") == (
        "CARD_KEY_CUSTOM_1795848732")
    assert gui.BatchOCRGUI._derived_env_name("../x y") == "CARD_KEY_X_Y"


def test_scrub_moves_plaintext_keys_and_blanks_cards():
    f = _Fake({
        "visual_cards": [
            {"id": "deepseek-ocr", "api_key": "sk-leaked-1",
             "extra": {"api_key_env": "SILICONFLOW_EVAL_KEY"}},
            {"id": "custom_999", "api_key": "sk-leaked-2"},
        ],
        "text_cards": [],
        "struct_cards": {"layers": [
            {"name": "L1", "api_key": "sk-leaked-3",
             "api_key_env": "STRUCT_LLM_KEY_AMD"},
        ]},
    })
    f._scrub_card_keys()

    assert f.written == {
        "SILICONFLOW_EVAL_KEY": "sk-leaked-1",
        "CARD_KEY_CUSTOM_999": "sk-leaked-2",
        "STRUCT_LLM_KEY_AMD": "sk-leaked-3",
    }
    for card in f.cards["visual_cards"]:
        assert card["api_key"] == "", "卡片里的明文必须清空"
    assert f.cards["struct_cards"]["layers"][0]["api_key"] == ""
    # 派生变量名要写回卡片，下次保存不必再猜（只是变量名，不是 Key）
    assert f.cards["visual_cards"][1]["api_key_env"] == "CARD_KEY_CUSTOM_999"


def test_scrub_moves_judge_card_key_to_env():
    f = _Fake({
        "visual_cards": [], "text_cards": [],
        "judge_cards": [{
            "id": "jev-judge", "api_key": "judge-leak-value",
            "api_key_env": "MODELBEST_API_KEY",
        }],
        "struct_cards": {"layers": []},
    })
    f._scrub_card_keys()
    assert f.written == {"MODELBEST_API_KEY": "judge-leak-value"}
    assert f.cards["judge_cards"][0]["api_key"] == ""


def test_scrub_is_noop_when_cards_have_no_keys():
    f = _Fake({"visual_cards": [{"id": "xf-ocr", "api_key": ""}],
               "text_cards": [], "struct_cards": {"layers": []}})
    f._scrub_card_keys()
    assert f.written == {}
