"""规模与资源预算测量（独立脚本，便于按 BUDGET_SCALE 调整）。"""
import os
import resource
import shutil
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from exhibit_terms import open_store
from exhibit_terms.pager import SEG_PREFIX


def rss_mib():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def main(scale):
    d = tempfile.mkdtemp(prefix="budget_")
    try:
        t0 = time.time()
        s = open_store(d)
        batch = 20000
        n = 0
        pins = []
        thresholds = [scale // 3, 2 * scale // 3, scale]
        ti = 0
        while n < scale:
            m = {}
            for j in range(batch):
                idx = n + j
                m["museumterm%08d" % idx] = "r%d" % idx
            s.apply(m)
            n += batch
            while ti < len(thresholds) and n >= thresholds[ti]:
                pins.append(s.pin())
                ti += 1
        assert len(pins) == 3, pins
        load_rss = rss_mib()
        print("loaded %d terms in %.1fs; peak RSS so far %.1f MiB"
              % (scale, time.time() - t0, load_rss))

        total_bytes = 0
        for name in os.listdir(d):
            if name.startswith(SEG_PREFIX):
                total_bytes += os.path.getsize(os.path.join(d, name))
        print("segment bytes: %.1f MiB; files: %d"
              % (total_bytes / 1048576,
                 len([x for x in os.listdir(d) if x.startswith(SEG_PREFIX)])))

        # 5 万次零散变更（每批 100 条）
        t1 = time.time()
        for i in range(500):
            s.apply({"scatter%07d" % k: "z"
                     for k in range(i * 100, (i + 1) * 100)})
        print("50k scatter edits in %.1fs; peak RSS %.1f MiB"
              % (time.time() - t1, rss_mib()))
        s.close()

        # 重开：模拟次日录音进程，只用一个冻结版，处理 ≤256 字符
        t2 = time.time()
        s2 = open_store(d)
        open_rss = rss_mib()
        text = "x" + "museumterm%08d" % 100 + "y" * 230
        assert len(text) <= 256, len(text)
        s2.pager.reset_counters()
        out, recs = s2.render(text, edition=pins[0])
        assert len(recs) == 1, recs
        read_b = s2.pager.bytes_read
        read_calls = s2.pager.physical_reads
        print("reopen+render in %.2fs; open RSS %.1f MiB; "
              "physical page reads %d; bytes read %d (%.3f MiB)"
              % (time.time() - t2, open_rss, read_calls, read_b,
                 read_b / 1048576))
        print("BUDGET read<=1MiB:", read_b <= 1048576,
              " RSS<=96MiB:", open_rss <= 96)
        s2.close()
        return read_b <= 1048576 and open_rss <= 96 and load_rss <= 96
    finally:
        shutil.rmtree(d)


if __name__ == "__main__":
    scale = int(sys.argv[1]) if len(sys.argv) > 1 else 200000
    ok = main(scale)
    sys.exit(0 if ok else 1)
