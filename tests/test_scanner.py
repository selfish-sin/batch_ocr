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

    def test_underscore_dir_is_not_scanned(self):
        """下划线目录不参与批次（放排除件的约定位置，见坑点 63）。"""
        sub = os.path.join(self.tmp, "_排除出批次_测试")
        os.makedirs(sub)
        self._touch("_排除出批次_测试/skip.pdf")
        keep = self._touch("keep.pdf")
        files = scan_directory(self.tmp)
        self.assertIn(os.path.normpath(keep), files)
        self.assertNotIn(os.path.normpath(os.path.join(sub, "skip.pdf")), files)

    def test_mixed_dir_and_file_with_semicolon_name(self):
        """混合：文件夹|含分号文件 → 两者都扫到。"""
        sub = os.path.join(self.tmp, "sub")
        os.makedirs(sub)
        self._touch("sub/c.pdf")
        semi = self._touch("让·里乌;让-弗朗索瓦 西里内利 主编.pdf")
        files = scan_directory(f"{sub}|{semi}")
        self.assertIn(os.path.normpath(os.path.join(sub, "c.pdf")), files)
        self.assertIn(os.path.normpath(semi), files)


class RejectedSizeTests(unittest.TestCase):
    """体积过滤必须可见：静默丢 >1GB 的书，用户只会看到"这批怎么少了一本"。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def _touch(self, name, size=2048):
        p = os.path.join(self.tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("x" * size)
        return p

    def test_oversized_file_reported_not_silently_dropped(self):
        big = self._touch("big.pdf", size=3000)  # 3KB > max_size=1KB
        rejected: list = []
        files = scan_directory(self.tmp, max_size=1, rejected=rejected)
        self.assertEqual(files, [])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(os.path.normpath(rejected[0][0]), os.path.normpath(big))
        self.assertGreater(rejected[0][1], 1)

    def test_rejected_records_across_pipe_paths(self):
        sub = os.path.join(self.tmp, "sub")
        os.makedirs(sub)
        big = os.path.join(sub, "b.pdf")
        with open(big, "w", encoding="utf-8") as f:
            f.write("x" * 3000)
        ok = self._touch("ok.pdf", size=100)  # <1KB，过 max_size=1
        rejected: list = []
        files = scan_directory(f"{sub}|{self.tmp}", max_size=1, rejected=rejected)
        # sub 的 b.pdf 超限记 1 条；self.tmp 递归又会见到同一个 b.pdf 再记 1 条
        self.assertEqual(files, [os.path.normpath(ok)])
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all("b.pdf" in p for p, _ in rejected))

    def test_default_call_unchanged(self):
        """不传 rejected 的老调用方行为不变（返回 None 参数，零影响）。"""
        ok = self._touch("ok.pdf")
        self.assertEqual(scan_directory(self.tmp), [os.path.normpath(ok)])

    def test_wrong_extension_not_reported_as_rejected(self):
        """扩展名不对是正常过滤，不算「被体积卡掉的书」。"""
        self._touch("notes.txt")
        rejected: list = []
        scan_directory(self.tmp, max_size=1, rejected=rejected)
        self.assertEqual(rejected, [])


if __name__ == "__main__":
    unittest.main()
