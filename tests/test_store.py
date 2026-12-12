"""契约级测试。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from exhibit_terms import open_store  # noqa: E402


class TrieSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = open_store(self.dir)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir)

    def test_left_to_right_longest_and_passthrough(self):
        self.store.apply({"a": "1", "ab": "2", "abc": "3", "bc": "4"})
        out, recs = self.store.render("zabcab")
        self.assertEqual(out, "z32")
        self.assertEqual(recs, [
            ((1, 4), "abc", "3"),
            ((4, 6), "ab", "2"),
        ])

    def test_replacement_not_rescanned(self):
        self.store.apply({"a": "bc", "bc": "X"})
        out, recs = self.store.render("a")
        # 替换出的 bc 不得再次参与替换
        self.assertEqual(out, "bc")
        self.assertEqual(recs, [((0, 1), "a", "bc")])

    def test_empty_replacement(self):
        self.store.apply({"ab": "", "a": "Q"})
        out, recs = self.store.render("xab")
        self.assertEqual(out, "x")
        self.assertEqual(recs, [((1, 3), "ab", "")])

    def test_multibyte_char_positions(self):
        self.store.apply({"猫": "cat", "猫咪": "kitten"})
        text = "a猫b猫咪c"
        out, recs = self.store.render(text)
        self.assertEqual(out, "acatbkittenc")
        self.assertEqual(recs, [
            ((1, 2), "猫", "cat"),
            ((3, 5), "猫咪", "kitten"),
        ])
        for (s, e), term, _ in recs:
            self.assertEqual(text[s:e], term)

    def test_empty_text_and_empty_store(self):
        self.assertEqual(self.store.render(""), ("", []))
        with self.assertRaises(ValueError):
            self.store.render("x")

    def test_empty_key_rejects_whole_batch(self):
        self.store.apply({"good": "G"})
        with self.assertRaises(ValueError):
            self.store.apply({"": "bad", "good": "changed"})
        out, recs = self.store.render("good")
        self.assertEqual(out, "G")

    def test_non_string_key_rejected(self):
        with self.assertRaises((TypeError, ValueError)):
            self.store.apply({1: "x"})
        with self.assertRaises(TypeError):
            self.store.apply({"k": 5})

    def test_same_batch_delete_longer_replace_prefix(self):
        self.store.apply({"abcde": "L", "ab": "S"})
        self.store.pin()
        self.store.apply({"abcde": None, "ab": "T"})
        out, recs = self.store.render("abcde")
        self.assertEqual(out, "Tcde")
        self.assertEqual(recs, [((0, 2), "ab", "T")])

    def test_delete_nonexistent_is_ok(self):
        self.store.apply({"a": "1"})
        self.store.apply({"zzz": None})
        out, _ = self.store.render("a")
        self.assertEqual(out, "1")

    def test_overwrite_and_terminal_merge(self):
        self.store.apply({"abc": "1"})
        self.store.apply({"ab": "2"})
        out, _ = self.store.render("abc")
        self.assertEqual(out, "1")
        self.store.apply({"abc": "3"})
        out, recs = self.store.render("abc")
        self.assertEqual(out, "3")
        self.assertEqual(recs[0][1], "abc")


class EditionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = open_store(self.dir)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir)

    def test_pin_render_release_cycle(self):
        self.store.apply({"a": "v1"})
        e1 = self.store.pin()
        self.assertEqual(e1, 1)
        self.store.apply({"a": "v2"})
        e2 = self.store.pin()
        self.assertEqual(e2, 2)
        self.assertEqual(self.store.render("a", edition=e1)[0], "v1")
        self.assertEqual(self.store.render("a", edition=e2)[0], "v2")
        self.assertEqual(self.store.render("a")[0], "v2")
        self.store.release(e1)
        with self.assertRaises(KeyError):
            self.store.render("a", edition=e1)
        with self.assertRaises(KeyError):
            self.store.release(e1)

    def test_editions_survive_reopen(self):
        self.store.apply({"term": "v1"})
        e1 = self.store.pin()
        self.store.apply({"term": "v2"})
        self.store.pin()
        self.store.close()
        s = open_store(self.dir)
        try:
            self.assertEqual(s.render("term", edition=e1)[0], "v1")
            self.assertEqual(s.render("term")[0], "v2")
        finally:
            s.close()

    def test_pin_empty_store(self):
        e = self.store.pin()
        self.assertEqual(self.store.render("", edition=e), ("", []))
        self.store.apply({"x": "y"})
        self.assertEqual(self.store.render("x", edition=e), ("x", []))


class CompactTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = open_store(self.dir)

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.dir)

    def test_compact_preserves_all_editions(self):
        self.store.apply({"abc": "1", "abd": "2", "ab": "3"})
        e1 = self.store.pin()
        self.store.apply({"abc": None, "ab": "9"})
        e2 = self.store.pin()
        before1 = self.store.render("xabcd", edition=e1)
        before2 = self.store.render("xabcd", edition=e2)
        before_cur = self.store.render("xabcd")

        old_files = set(os.listdir(self.dir))
        self.store.compact()
        new_files = set(os.listdir(self.dir))

        self.assertEqual(self.store.render("xabcd", edition=e1), before1)
        self.assertEqual(self.store.render("xabcd", edition=e2), before2)
        self.assertEqual(self.store.render("xabcd"), before_cur)
        # 不应有暂存文件残留
        self.assertFalse(any("tmp" in n for n in new_files))

        self.store.close()
        s = open_store(self.dir)
        try:
            self.assertEqual(s.render("xabcd", edition=e1), before1)
            self.assertEqual(s.render("xabcd", edition=e2), before2)
        finally:
            s.close()

    def test_repeated_compact(self):
        for i in range(3):
            self.store.apply({"k%d" % i: "v%d" % i})
            self.store.pin()
            self.store.compact()
        out, _ = self.store.render("k0k1k2")
        self.assertEqual(out, "v0v1v2")

    def test_compact_when_current_empty_but_edition_kept(self):
        self.store.apply({"abc": "1"})
        ed = self.store.pin()
        # 当前版删空，但冻结版仍在
        self.store.apply({"abc": None})
        self.store.compact()  # 不应因 current_root 为 None 而崩溃
        self.assertEqual(self.store.render("abc", edition=ed)[0], "1")
        self.assertEqual(self.store.render("abc")[0], "abc")

    def test_compact_empty_store_is_noop(self):
        self.store.compact()
        self.assertEqual(self.store.render(""), ("", []))

    def test_chain_spans_multiple_pages(self):
        # 1000 个不同首码点，超过单链页容量 408，必须分多页且 next 正确
        n = 1000
        chars = [chr(0x400 + i) for i in range(n)]
        self.store.apply({c: "v%04d" % i for i, c in enumerate(chars)})
        joined = "".join(chars)
        expected = "".join("v%04d" % i for i in range(n))
        out, recs = self.store.render(joined)
        self.assertEqual(out, expected)
        self.assertEqual(len(recs), n)
        # 首尾与中间各取一个，确保跨链页都能命中
        self.assertEqual(self.store.render(chars[0])[0], "v0000")
        self.assertEqual(self.store.render(chars[n // 2])[0],
                         "v%04d" % (n // 2))
        self.assertEqual(self.store.render(chars[-1])[0],
                         "v%04d" % (n - 1))
        self.store.pin()
        self.store.compact()
        self.assertEqual(self.store.render(joined)[0], expected)

    def test_high_fanout_chain_pages_and_compact(self):
        # 300 个不同首码点的单字词，强制节点转链页（阈值 200）
        chars = [chr(0x100 + i) for i in range(300)]
        self.store.apply({c: "v%03d" % i for i, c in enumerate(chars)})
        joined = "".join(chars)
        expected = "".join("v%03d" % i for i in range(300))
        out, recs = self.store.render(joined)
        self.assertEqual(out, expected)
        self.assertEqual(len(recs), 300)
        ed = self.store.pin()
        # 整理会重写链页，引用必须仍然有效
        self.store.compact()
        out2, recs2 = self.store.render(joined, edition=ed)
        self.assertEqual(out2, expected)
        self.assertEqual(len(recs2), 300)
        # 重开后链页路径依旧正确
        self.store.close()
        s = open_store(self.dir)
        try:
            self.assertEqual(s.render(joined, edition=ed)[0], expected)
        finally:
            s.close()
        self.store = open_store(self.dir)

    def test_long_lived_reader_survives_concurrent_compacts(self):
        """读者进程持有冻结版并间歇渲染；另一进程多次改词+整理，
        读者始终能读到一致的冻结内容（共享锁保证段不被它可见的版本回收）。"""
        self.store.apply({"anchor": "A1", "other": "O1"})
        ed = self.store.pin()
        self.store.close()

        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        reader = (
            "import os, sys, time; sys.path.insert(0, %r)\n"
            "from exhibit_terms import open_store\n"
            "s = open_store(sys.argv[1]); end = time.time() + 10\n"
            "while time.time() < end:\n"
            "    out, recs = s.render('anchor other', edition=%d)\n"
            "    assert out == 'A1 O1', out\n"
            "    time.sleep(0.02)\n"
            "s.close(); print('reader ok')\n" % (root, ed)
        )
        writer = (
            "import os, sys; sys.path.insert(0, %r)\n"
            "from exhibit_terms import open_store\n"
            "s = open_store(sys.argv[1])\n"
            "for i in range(8):\n"
            "    s.apply({'other': 'O%%d' %% i, 'new%%d' %% i: 'n'})\n"
            "    s.compact()\n"
            "s.close(); print('writer ok')\n" % root
        )
        rp = subprocess.Popen([sys.executable, "-I", "-c", reader, self.dir],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        wp = subprocess.Popen([sys.executable, "-I", "-c", writer, self.dir],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            wcode = wp.wait(timeout=60)
            wout, werr = wp.communicate(timeout=10)
            self.assertEqual(wcode, 0, werr)
            out, err = rp.communicate(timeout=30)
            self.assertEqual(rp.returncode, 0, err)
            self.assertIn(b"reader ok", out)
        except BaseException:
            for p in (wp, rp):
                if p.poll() is None:
                    p.kill()
            for p in (wp, rp):
                try:
                    p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            raise


class ConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_reader_and_writer_processes(self):
        # 写者进程持续改动；读者进程持旧冻结版渲染，必须始终成功
        writer = r'''
import os, sys, time
sys.path.insert(0, %r)
from exhibit_terms import open_store
d = sys.argv[1]
s = open_store(d)
s.pin()
for i in range(60):
    s.apply({"term%%d" %% i: "v%%d" %% i, "shared": "w%%d" %% i})
    if i %% 10 == 0:
        s.compact()
s.close()
''' % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        reader = r'''
import sys
sys.path.insert(0, %r)
from exhibit_terms import open_store
d = sys.argv[1]
s = open_store(d)
ed = s.pin()
deadline = 0
import time
end = time.time() + 6
n = 0
while time.time() < end:
    out, recs = s.render("shared term0 x", edition=ed)
    assert isinstance(out, str)
    n += 1
print("renders:", n)
s.close()
''' % os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

        wp = subprocess.Popen([sys.executable, "-I", "-c", writer, self.dir],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        rp = subprocess.Popen([sys.executable, "-I", "-c", reader, self.dir],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            wcode = wp.wait(timeout=60)
            wout, werr = wp.communicate(timeout=10)
            self.assertEqual(wcode, 0, werr)
            out, err = rp.communicate(timeout=60)
            self.assertEqual(rp.returncode, 0, err)
            self.assertIn(b"renders:", out)
        except BaseException:
            # 任何失败都回收子进程，避免成为持锁的孤儿干扰后续用例
            for p in (wp, rp):
                if p.poll() is None:
                    p.kill()
            for p in (wp, rp):
                try:
                    p.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
            raise

    def test_threads_serialize(self):
        s = open_store(self.dir)
        errors = []

        def worker(tid):
            try:
                for i in range(50):
                    s.apply({"k%d-%d" % (tid, i): str(i)})
                    s.render("k%d-%d" % (tid, i))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertFalse(errors)
        s.close()


class CrashTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _killed_worker(self, body):
        import signal
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        code = (
            "import sys; sys.path.insert(0, %r)\n" % root
            + body
        )
        p = subprocess.Popen([sys.executable, "-I", "-c", code, self.dir],
                             stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        # 等它真正进入工作循环；若提前退出则把错误暴露出来
        deadline = time.time() + 10
        while time.time() < deadline:
            rc = p.poll()
            if rc is not None:
                out, err = p.communicate()
                self.fail("worker exited early rc=%r\n%s\n%s"
                          % (rc, out.decode(errors="replace"),
                             err.decode(errors="replace")))
            time.sleep(0.1)
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        p.communicate()  # 回收管道，避免 ResourceWarning
        self.assertLess(p.returncode, 0)

    def test_kill_during_apply_keeps_confirmed_editions(self):
        # 先确认一批与一个冻结版
        setup = open_store(self.dir)
        setup.apply({"keep": "K", "abc": "1"})
        edition = setup.pin()
        setup.close()

        body = '''
import time
from exhibit_terms import open_store
s = open_store(sys.argv[1])
i = 0
while True:
    s.apply({"loop%d" % i: "x", "abc": "v%d" % i})
    i += 1
'''
        self._killed_worker(body)

        s = open_store(self.dir)
        try:
            # 已确认的冻结编号仍可用且内容不变
            out, recs = s.render("keep abc", edition=edition)
            self.assertEqual(out, "K 1")
            self.assertEqual(recs[1], ((5, 8), "abc", "1"))
            # 当前版本身也必须可正常打开渲染（无半写页）
            out2, _ = s.render("keep")
            self.assertEqual(out2, "K")
        finally:
            s.close()

    def test_kill_during_compact_keeps_old_editions(self):
        setup = open_store(self.dir)
        setup.apply({"abc": "1", "abd": "2"})
        edition = setup.pin()
        setup.apply({"abc": "9"})
        setup.close()

        body = '''
from exhibit_terms import open_store
while True:
    s = open_store(sys.argv[1])
    s.compact()
    s.close()
'''
        self._killed_worker(body)

        files = os.listdir(self.dir)
        s = open_store(self.dir)
        try:
            out, _ = s.render("abc", edition=edition)
            self.assertEqual(out, "1")
            out, _ = s.render("abc")
            self.assertEqual(out, "9")
            # 重开本身不删文件（并发安全）；下一次持锁写入会清掉暂存段
            s.apply({"extra": "e"})
            self.assertFalse(any("tmp" in n for n in os.listdir(self.dir)))
            self.assertEqual(s.render("abc", edition=edition)[0], "1")
        finally:
            s.close()
        # 写操作之后暂存段已被清掉
        self.assertFalse(any("tmp" in n for n in os.listdir(self.dir)))


class BudgetTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_render_budget_on_reopen(self):
        """共享前缀原词 + 3 冻结版；重开后渲染 ≤256 字符，
        实际文件读取 ≤1 MiB。默认 20 万条保持快速；
        可用 BUDGET_SCALE=2000000 跑题面全量。"""
        scale = int(os.environ.get("BUDGET_SCALE", "200000"))
        s = open_store(self.dir)
        # 分小批写入，避免单次 mapping 巨大
        batch = 20000
        n = 0
        edition_pins = []
        thresholds = [scale // 3, 2 * scale // 3, scale]
        ti = 0
        while n < scale:
            m = {}
            for j in range(batch):
                idx = n + j
                # 大量共享开头：前缀 + 序号
                m["museumterm%08d" % idx] = "r%d" % idx
            s.apply(m)
            n += batch
            while ti < len(thresholds) and n >= thresholds[ti]:
                edition_pins.append(s.pin())
                ti += 1
        self.assertEqual(len(edition_pins), 3)
        s.close()

        s = open_store(self.dir)
        try:
            text = "x" + "museumterm%08d" % 100 + "y" * 230
            self.assertLessEqual(len(text), 256)
            s.pager.reset_counters()
            out, recs = s.render(text, edition=edition_pins[0])
            self.assertEqual(len(recs), 1)
            self.assertLessEqual(s.pager.bytes_read, 1024 * 1024,
                                 s.pager.bytes_read)
            self.assertLessEqual(s.pager.physical_reads,
                                 1024 * 1024 // 4096)
            # 再做 5 万次零散变更后重开，预算依旧成立
            for i in range(500):
                m = {"scatter%07d" % k: "z"
                     for k in range(i * 100, (i + 1) * 100)}
                s.apply(m)
            s.close()
            s = open_store(self.dir)
            s.pager.reset_counters()
            out, recs = s.render(text, edition=edition_pins[0])
            self.assertEqual(len(recs), 1)
            self.assertLessEqual(s.pager.bytes_read, 1024 * 1024)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
