"""写者优先读写锁的单元测试。"""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from exhibit_terms.filelock import FileRWLock  # noqa: E402


class FileRWLockTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.lock = FileRWLock(self.dir)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_shared_reentrant_within_process_readers(self):
        # 同进程可嵌套获取共享锁
        with self.lock.shared():
            with self.lock.shared():
                pass

    def test_writer_excludes_writer_across_processes(self):
        # 两个写者持锁区间不得重叠
        marker = os.path.join(self.dir, "state")
        with open(marker, "w") as f:
            f.write("0")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        body = (
            "import os, sys, time; sys.path.insert(0, %r)\n"
            "from exhibit_terms.filelock import FileRWLock\n"
            "d = sys.argv[1]; m = os.path.join(d, 'state'); lk = FileRWLock(d)\n"
            "with lk.exclusive():\n"
            "    with open(m) as rf:\n"
            "        assert rf.read() == '0'\n"
            "    with open(m, 'w') as wf:\n"
            "        wf.write('1')\n"
            "    time.sleep(0.3)\n"
            "    with open(m, 'w') as wf:\n"
            "        wf.write('0')\n" % root
        )
        procs = [subprocess.Popen([sys.executable, "-I", "-c", body, self.dir])
                 for _ in range(3)]
        for p in procs:
            self.assertEqual(p.wait(timeout=30), 0)

    def test_writer_not_starved_by_continuous_readers(self):
        """高频读者持续在场时，写者必须在有界时间内拿到锁。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        reader = (
            "import sys, time; sys.path.insert(0, %r)\n"
            "from exhibit_terms.filelock import FileRWLock\n"
            "lk = FileRWLock(sys.argv[1]); end = time.time() + 8\n"
            "while time.time() < end:\n"
            "    with lk.shared():\n"
            "        pass\n" % root
        )
        writer = (
            "import sys, time; sys.path.insert(0, %r)\n"
            "from exhibit_terms.filelock import FileRWLock\n"
            "lk = FileRWLock(sys.argv[1])\n"
            "t0 = time.time();\n"
            "with lk.exclusive():\n"
            "    print('%%.3f' %% (time.time() - t0))\n" % root
        )
        rp = subprocess.Popen([sys.executable, "-I", "-c", reader, self.dir])
        time.sleep(0.5)  # 让读者先跑起来
        wp = subprocess.Popen([sys.executable, "-I", "-c", writer, self.dir],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = wp.communicate(timeout=20)
            self.assertEqual(wp.returncode, 0, err)
            wait_s = float(out.decode().strip())
            self.assertLess(wait_s, 5.0, wait_s)
        finally:
            rp.wait(timeout=20)


if __name__ == "__main__":
    unittest.main(verbosity=2)
