"""scan_directory 路径扫描测试：竖线分隔 + 含分号文件名兼容。"""

import os
import tempfile
import unittest

from core.scanner import scan_directory


class ScanDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _touch(self, name):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x" * 2048)  # >2KB，过 min_size=0
        return p

    def test_single_file_with_semicolon_in_name(self):
        """文件名含分号（书名「作者;作者」很常见）→ 当单文件处理，不被拆碎。"""
        path = self._touch(
            "法国文化史  卷3 -- 让·皮埃尔·里乌,让·弗朗索瓦·西里内利著;朱静译.pdf")
        files = scan_directory(path)
        self.assertEqual(files, [os.path.normpath(path)])

    def test_multiple_paths_separated_by_pipe(self):
        """竖线分隔多路径 → 各自独立扫描（不用分号：Windows 文件名允许 ; 会拆坏）。"""
        p1 = self._touch("a.pdf")
        p2 = self._touch("b.pdf")
        files = scan_directory(f"{p1}|{p2}")
        self.assertEqual(len(files), 2)
        self.assertIn(os.path.normpath(p1), files)
        self.assertIn(os.path.normpath(p2), files)

    def test_mixed_dir_and_file_with_semicolon_name(self):
        """混合：文件夹|含分号文件 → 两者都扫到。"""
        sub = os.path.join(self.tmp, "sub")
        os.makedirs(sub)
        self._touch("sub/c.pdf")
        semi = self._touch("让·里乌;让-弗朗索瓦 西里内利 主编.pdf")
        files = scan_directory(f"{sub}|{semi}")
        self.assertIn(os.path.normpath(os.path.join(sub, "c.pdf")), files)
        self.assertIn(os.path.normpath(semi), files)


if __name__ == "__main__":
    unittest.main()
