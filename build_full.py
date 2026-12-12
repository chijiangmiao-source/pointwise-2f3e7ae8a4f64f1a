"""构建持久化的全量库，供独立进程核对重开预算与 pin 增量成本。"""
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from exhibit_terms import open_store
from exhibit_terms.pager import SEG_PREFIX

D = sys.argv[1]
scale = int(sys.argv[2]) if len(sys.argv) > 2 else 2000000
shutil.rmtree(D, ignore_errors=True)
os.makedirs(D)
s = open_store(D)
batch = 20000
n = 0
pins = []
thresholds = [scale // 3, 2 * scale // 3, scale]
ti = 0
while n < scale:
    m = {"museumterm%08d" % (n + j): "r%d" % (n + j) for j in range(batch)}
    s.apply(m)
    n += batch
    while ti < len(thresholds) and n >= thresholds[ti]:
        before = sum(os.path.getsize(os.path.join(D, f))
                     for f in os.listdir(D) if f.startswith(SEG_PREFIX))
        pins.append(s.pin())
        after = sum(os.path.getsize(os.path.join(D, f))
                    for f in os.listdir(D) if f.startswith(SEG_PREFIX))
        print("pin %d: segment growth %d bytes (store total %.1f MiB)"
              % (pins[-1], after - before, after / 1048576))
for i in range(500):
    s.apply({"scatter%07d" % k: "z"
             for k in range(i * 100, (i + 1) * 100)})
s.close()
print("EDITIONS", " ".join(map(str, pins)))
print("DIR", D)
