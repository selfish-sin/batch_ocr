"""拖拽导入多选回归（2026-09-05 用户反馈「拖拽只能一个一个拖」）。

TkDND 的 DND_FILES 数据：多路径以空格分隔，含空格的路径用 {} 包裹。
旧实现把无花括号的多路径整串当一个路径 → os.path.exists 失败 →
多选拖入被静默整批丢弃；混合场景下不带 {} 的尾部路径也被跳过。
"""
import unittest

from gui import parse_tkdnd_files


class ParseTkDndFilesTests(unittest.TestCase):
    def test_single_plain(self):
        self.assertEqual(parse_tkdnd_files("C:/books/a.pdf"), ["C:/books/a.pdf"])

    def test_single_braced(self):
        self.assertEqual(
            parse_tkdnd_files("{C:/my dir/a b.pdf}"), ["C:/my dir/a b.pdf"])

    def test_multiple_plain(self):
        # 旧实现的直接 bug 场景：整串被当成一个路径
        self.assertEqual(
            parse_tkdnd_files("C:/a.pdf C:/b.pdf C:/c.pdf"),
            ["C:/a.pdf", "C:/b.pdf", "C:/c.pdf"])

    def test_multiple_braced(self):
        self.assertEqual(
            parse_tkdnd_files("{C:/my dir/a.pdf} {C:/my dir/b.pdf}"),
            ["C:/my dir/a.pdf", "C:/my dir/b.pdf"])

    def test_mixed_braced_and_plain(self):
        # 旧实现按 } 切分后丢掉不带 { 的尾部条目
        self.assertEqual(
            parse_tkdnd_files("{C:/my dir/a.pdf} C:/b.pdf"),
            ["C:/my dir/a.pdf", "C:/b.pdf"])

    def test_empty_and_none(self):
        self.assertEqual(parse_tkdnd_files(""), [])
        self.assertEqual(parse_tkdnd_files(None), [])


if __name__ == "__main__":
    unittest.main()
