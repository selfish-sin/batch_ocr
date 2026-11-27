"""自动封面回归：没有封面图时按书名生成可复现的封面并进 EPUB。

锁住这些事：
1. 生成物是 1200×1800 JPEG，同名缓存复用（不重复渲染、不产生一堆文件）；
2. 书名/作者/章数/字数不同 → 不同缓存名，同书 → 同一张（可复现）；
3. 找不到中文字体或渲染失败 → 返回 None，绝不抛错连坐出书；
4. 管线三档封面来源：显式传入 > 源目录同名图 > 自动生成，可一键关闭；
5. AI 背景是可选增强：无 Key 不发请求、接口炸了退程序化、成功则 bg 落盘且复用；
6. 封面脚本里不得出现「精校」字样（用户明示名不副实）。
"""

import base64
import io
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from core.epub_generator import EpubOptions
from core.generation import cover as cover_mod
from core.generation.cover import COVER_H, COVER_W, cover_ai_enabled, generate_cover
from core.generation.pipeline import GenerateOptions, generate


def _has_font() -> bool:
    return cover_mod._font_file(False) is not None or cover_mod._font_file(True) is not None


def _pages():
    return [
        {"page_num": 1, "ocr_status": "done",
         "ocr_md_text": "第一章 起\n\n正文内容。", "ocr_text": ""},
        {"page_num": 2, "ocr_status": "done",
         "ocr_md_text": "## 第二章 承\n\n更多内容。", "ocr_text": ""},
    ]


def _fake_jpeg(w: int, h: int) -> bytes:
    """内存造一张真 JPEG（接口成功响应的替身）。"""
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (48, 56, 66)).save(buf, "JPEG", quality=80)
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        return self._payload


def _ai_env():
    """在测试里显式打开 AI 路线并给一个假 Key（不读真实 .env）。"""
    return patch.dict(os.environ, {"SENSENOVA_API_KEY": "test-key",
                                   "BATCH_OCR_COVER_AI": "1"})


class CoverImageTests(unittest.TestCase):
    def test_generates_jpeg_at_expected_size(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            path = generate_cover("小王子", tmp, author="圣埃克苏佩里")
            self.assertIsNotNone(path)
            self.assertTrue(os.path.isfile(path))
            with Image.open(path) as im:
                self.assertEqual(im.size, (COVER_W, COVER_H))
                self.assertEqual(im.format, "JPEG")
            self.assertGreater(os.path.getsize(path), 10_000)

    def test_cache_reuse_and_reproducible(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        with tempfile.TemporaryDirectory() as tmp:
            first = generate_cover("百年孤独", tmp, author="马尔克斯",
                                   chapters=20, words_wan=30)
            mtime = os.stat(first).st_mtime_ns
            second = generate_cover("百年孤独", tmp, author="马尔克斯",
                                    chapters=20, words_wan=30)
            self.assertEqual(first, second, "同一本书必须复用同一张封面")
            self.assertEqual(mtime, os.stat(second).st_mtime_ns, "命中缓存不应重渲染")
            self.assertEqual(len(os.listdir(tmp)), 1, "缓存目录不应堆积临时文件")

    def test_different_books_get_different_covers(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        with tempfile.TemporaryDirectory() as tmp:
            a = generate_cover("生理学", tmp)
            b = generate_cover("药理学", tmp)
            self.assertNotEqual(a, b)
            self.assertEqual(len(os.listdir(tmp)), 2)

    def test_chapters_and_words_change_cache_identity(self):
        """底行文字进缓存摘要：章数/字数变了就是另一张封面。"""
        if not _has_font():
            self.skipTest("本机无中文字体")
        with tempfile.TemporaryDirectory() as tmp:
            a = generate_cover("小王子", tmp, author="圣埃克苏佩里",
                               chapters=9, words_wan=18)
            b = generate_cover("小王子", tmp, author="圣埃克苏佩里",
                               chapters=10, words_wan=18)
            c = generate_cover("小王子", tmp, author="圣埃克苏佩里",
                               chapters=9, words_wan=19)
            self.assertNotEqual(a, b)
            self.assertNotEqual(a, c)
            self.assertEqual(a, generate_cover("小王子", tmp, author="圣埃克苏佩里",
                                               chapters=9, words_wan=18))

    def test_no_cjk_font_degrades_to_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_font_file", lambda bold: None):
                self.assertIsNone(generate_cover("无字体书", tmp))
            self.assertEqual(os.listdir(tmp), [], "没有字体时不该留下垃圾文件")

    def test_render_failure_is_swallowed(self):
        """封面是增强项：渲染炸了只记日志，不抛给出书流程。"""
        with tempfile.TemporaryDirectory() as tmp:
            blocker = os.path.join(tmp, "not-a-dir")
            with open(blocker, "w", encoding="utf-8") as f:
                f.write("x")
            self.assertIsNone(generate_cover("坏目录书", blocker))


class CoverMetaLineTests(unittest.TestCase):
    def test_meta_line_variants(self):
        self.assertEqual(cover_mod._meta_line(9, 18), "约 18 万字 · 全 9 章")
        self.assertEqual(cover_mod._meta_line(9, None), "全 9 章")
        self.assertEqual(cover_mod._meta_line(None, 18), "约 18 万字")
        self.assertEqual(cover_mod._meta_line(None, None), "电子书")

    def test_no_jingjiao_wording_in_cover(self):
        """「精校」名不副实（用户明示）：实现里的文字字面量不得再出现这个说法。

        只扫**非 docstring 的字符串常量**——注释/文档里解释「为什么不写」是允许的，
        真正会画到封面上的字面量才算数。
        """
        import ast
        tree = ast.parse(Path(cover_mod.__file__).read_text(encoding="utf-8"))
        docs = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                text = ast.get_docstring(node, clean=False)
                if text:
                    docs.add(text)
        literals = [n.value for n in ast.walk(tree)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        offenders = [s for s in literals if s not in docs and "精校" in s]
        self.assertFalse(offenders, f"封面文字里出现了「精校」：{offenders}")


class CoverAiTests(unittest.TestCase):
    def test_cover_ai_defaults_off(self):
        """默认关：配置 false 且 env 未覆盖 → 不启用（2026-11-27 用户拍板）。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("output:\n  cover:\n    ai: false\n", encoding="utf-8")
            with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": ""}):
                self.assertFalse(cover_ai_enabled(cfg))

    def test_repo_config_defaults_off(self):
        """仓库自带 config.yaml 必须保持默认关。"""
        with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": ""}):
            self.assertFalse(cover_ai_enabled())

    def test_cover_ai_config_can_turn_on(self):
        """勾上后配置 true → 启用。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("output:\n  cover:\n    ai: true\n", encoding="utf-8")
            with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": ""}):
                self.assertTrue(cover_ai_enabled(cfg))

    def test_cover_ai_env_overrides_config(self):
        """环境变量是临时覆盖，优先级高于 config.yaml。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.yaml"
            cfg.write_text("output:\n  cover:\n    ai: true\n", encoding="utf-8")
            with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": "0"}):
                self.assertFalse(cover_ai_enabled(cfg))
            with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": "1"}):
                self.assertTrue(cover_ai_enabled(cfg))

    def test_missing_or_broken_config_fails_closed(self):
        """配置缺失/坏 YAML 一律按关，不让开关问题连坐出书。"""
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "missing.yaml"
            broken = Path(td) / "broken.yaml"
            broken.write_text("output: [oops\n", encoding="utf-8")
            with patch.dict(os.environ, {"BATCH_OCR_COVER_AI": ""}):
                self.assertFalse(cover_ai_enabled(missing))
                self.assertFalse(cover_ai_enabled(broken))

    def test_no_key_never_touches_network(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_env_ready", lambda: None), \
                    patch.dict(os.environ, {"SENSENOVA_API_KEY": "",
                                            "BATCH_OCR_COVER_AI": "1"}), \
                    patch("requests.post") as post:
                path = generate_cover("无 Key 的书", tmp, chapters=3)
            post.assert_not_called()
            self.assertIsNotNone(path)
            self.assertFalse((Path(tmp) / "bg").exists(), "没走 AI 就不该建 bg 缓存")

    def test_ai_disabled_by_env_flag(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_env_ready", lambda: None), \
                    patch.dict(os.environ, {"SENSENOVA_API_KEY": "test-key",
                                            "BATCH_OCR_COVER_AI": "0"}), \
                    patch("requests.post") as post:
                path = generate_cover("关掉 AI 的书", tmp)
            post.assert_not_called()
            self.assertIsNotNone(path)

    def test_ai_failure_falls_back_to_procedural(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        from PIL import Image
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_env_ready", lambda: None), _ai_env(), \
                    patch("requests.post",
                          side_effect=RuntimeError("read timeout")):
                path = generate_cover("接口炸了", tmp, chapters=2)
            self.assertIsNotNone(path)
            with Image.open(path) as im:
                self.assertEqual(im.size, (COVER_W, COVER_H))
            self.assertFalse((Path(tmp) / "bg").exists())

    def test_ai_success_renders_ai_cover_and_caches_bg(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        from PIL import Image
        bg = _fake_jpeg(1024, 1536)
        resp = _FakeResponse(200, {"data": [{"b64_json": base64.b64encode(bg).decode()}]})
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_env_ready", lambda: None), _ai_env(), \
                    patch("requests.post", return_value=resp) as post:
                path = generate_cover("AI 封面书", tmp, author="某作者", chapters=5,
                                      words_wan=12)
                self.assertEqual(post.call_count, 1)
                cached = list((Path(tmp) / "bg").glob("*.png"))
                self.assertEqual(len(cached), 1, "bg 背景应落盘复用")
                self.assertEqual(cached[0].read_bytes(), bg)
                with Image.open(path) as im:
                    self.assertEqual(im.size, (COVER_W, COVER_H))
                    self.assertEqual(im.format, "JPEG")
                # 换章数 → 另一张封面，但背景命中缓存，不再请求接口
                other = generate_cover("AI 封面书", tmp, author="某作者", chapters=6,
                                       words_wan=12)
                self.assertNotEqual(path, other)
                self.assertEqual(post.call_count, 1, "bg 缓存命中时不得重复请求")

    def test_ai_non_200_falls_back(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        resp = _FakeResponse(500, {}, text="boom")
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(cover_mod, "_env_ready", lambda: None), _ai_env(), \
                    patch("requests.post", return_value=resp):
                path = generate_cover("五百错误书", tmp)
            self.assertIsNotNone(path)
            self.assertFalse((Path(tmp) / "bg").exists())


class CoverTypographyTests(unittest.TestCase):
    def test_bracket_group_not_split_across_lines(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        font = cover_mod._load_font(136, bold=True) or cover_mod._load_font(136, bold=False)
        lines = cover_mod._wrap_title("生理学（第9版）人卫十四五 王庭槐", font, 840)
        self.assertTrue(any("（第9版）" in ln for ln in lines),
                        f"括号组被劈开：{lines}")
        for ln in lines:
            self.assertNotIn(ln[0], "、，。；：！？）", f"标点出现在行首：{lines}")

    def test_very_long_title_truncated_to_max_lines(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        fitted = cover_mod._fit_title("超长书名测试" * 20)
        self.assertIsNotNone(fitted)
        _, lines, _ = fitted
        self.assertLessEqual(len(lines), cover_mod._TITLE_MAX_LINES)
        self.assertTrue(lines[-1].endswith("…"), f"超长书名应截断：{lines}")

    def test_markdown_noise_stripped(self):
        self.assertEqual(cover_mod._normalize_title("##  **书名**  `x`"), "书名 x")

    def test_vertical_comma_becomes_middle_dot(self):
        self.assertEqual(cover_mod._vclean("身份、城市与记忆"), "身份·城市与记忆")
        self.assertEqual(cover_mod._vclean("梅洛-庞蒂"), "梅洛庞蒂")

    def test_vertical_lone_last_column_balanced(self):
        """竖排末列孤字 → ceil 均分（7+1 → 4+4）。"""
        cols = cover_mod._vcolumns("法哲学原理黑格", 134, 1220, 1.3)
        self.assertEqual("".join(cols), "法哲学原理黑格")
        self.assertNotEqual(len(cols[-1]), 1, f"末列不应只剩一个字：{cols}")


class PipelineCoverTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name
        self.addCleanup(self.td.cleanup)

    def _run(self, title, **kw):
        return generate(self.tmp, title, _pages(),
                        GenerateOptions(epub=True, structure="none", **kw))

    def test_auto_cover_embedded_in_epub(self):
        if not _has_font():
            self.skipTest("本机无中文字体")
        result = self._run("小王子,圣埃克苏佩里")
        self.assertEqual(result["report"]["cover"]["mode"], "generated")
        with zipfile.ZipFile(result["epub"]) as z:
            names = z.namelist()
            self.assertIn("OEBPS/Images/cover.jpg", names)
            opf = z.read("OEBPS/content.opf").decode("utf-8")
        self.assertIn('properties="cover-image"', opf)
        self.assertIn('<meta name="cover" content="cover"/>', opf)

    def test_auto_cover_can_be_disabled(self):
        result = self._run("无封面书", epub_options=EpubOptions(auto_cover=False))
        self.assertEqual(result["report"]["cover"]["mode"], "none")
        with zipfile.ZipFile(result["epub"]) as z:
            self.assertFalse([n for n in z.namelist() if "Images/cover" in n])

    def test_source_dir_cover_wins_over_generated(self):
        from PIL import Image
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        Image.new("RGB", (300, 450), (200, 180, 150)).save(
            os.path.join(src, "有封面图的书.png"))
        result = self._run("有封面图的书", file_path=os.path.join(src, "有封面图的书.pdf"))
        self.assertEqual(result["report"]["cover"]["mode"], "source_file")
        with zipfile.ZipFile(result["epub"]) as z:
            self.assertIn("OEBPS/Images/cover.png", z.namelist())

    def test_shared_cover_jpg_is_not_reused_across_books(self):
        """目录里泛化的 cover.jpg 不得套给该目录下所有书（串封面）。"""
        if not _has_font():
            self.skipTest("本机无中文字体")
        from PIL import Image
        src = os.path.join(self.tmp, "shared")
        os.makedirs(src)
        Image.new("RGB", (300, 450), (200, 180, 150)).save(os.path.join(src, "cover.jpg"))
        result = self._run("另一本书", file_path=os.path.join(src, "另一本书.pdf"))
        self.assertEqual(result["report"]["cover"]["mode"], "generated")

    def test_explicit_cover_path_has_top_priority(self):
        from PIL import Image
        src = os.path.join(self.tmp, "src2")
        os.makedirs(src)
        Image.new("RGB", (300, 450), (10, 20, 30)).save(os.path.join(src, "cover.jpg"))
        custom = os.path.join(self.tmp, "custom.jpg")
        Image.new("RGB", (300, 450), (90, 90, 90)).save(custom)
        result = self._run("指定封面书", file_path=os.path.join(src, "书.pdf"),
                           cover_path=custom)
        self.assertEqual(result["report"]["cover"]["mode"], "explicit")
        with zipfile.ZipFile(result["epub"]) as z:
            self.assertEqual(z.read("OEBPS/Images/cover.jpg"),
                             open(custom, "rb").read())


if __name__ == "__main__":
    unittest.main()
