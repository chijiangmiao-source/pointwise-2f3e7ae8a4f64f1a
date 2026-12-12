"""端到端演示：术语登记、冻结、按版转换、强停恢复与资源预算。

可重复运行；会自建临时目录并在结束后清理。
"""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

from exhibit_terms import open_store  # noqa: E402


def section(title):
    print("\n=== %s ===" % title)


def main():
    d = tempfile.mkdtemp(prefix="exhibit_demo_")
    print("store dir:", d)
    try:
        s = open_store(d)

        section("整批登记术语（含多字节、空替换值）")
        s.apply({"青花瓷": "青花", "青花瓷瓶": "青花瓶", "展柜": "",
                 "museum": "博物馆"})
        text = "一件青花瓷与青花瓷瓶在展柜中，museum"
        new_text, records = s.render(text)
        print("输入:", text)
        print("输出:", new_text)
        for (a, b), old, repl in records:
            print("  范围[%d:%d] 原词=%r 替换=%r 字符校验=%r"
                  % (a, b, old, repl, text[a:b] == old))

        section("冻结第 1 版后改词；旧版恒定、新版用最长合法匹配")
        ed1 = s.pin()
        print("pin -> 冻结版", ed1)
        # 同一批：删长词，替换其较短前缀
        s.apply({"青花瓷瓶": None, "青花瓷": "QC"})
        cur, _ = s.render("青花瓷瓶")
        old, _ = s.render("青花瓷瓶", edition=ed1)
        print("新版 render('青花瓷瓶') =", cur, "（长词已删，命中前缀）")
        print("旧版 render('青花瓷瓶') =", old, "（冻结内容不变）")

        section("强停后重开：已确认批次与冻结编号仍可用")
        s.close()
        worker = (
            "import sys; sys.path.insert(0, %r)\n"
            "from exhibit_terms import open_store\n"
            "st = open_store(sys.argv[1]); i = 0\n"
            "while True:\n"
            "    st.apply({'临时%%d' %% i: 'x'}); i += 1\n"
            % ROOT
        )
        p = subprocess.Popen([sys.executable, "-I", "-c", worker, d])
        time.sleep(1.5)
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        print("工作进程已被 SIGKILL（返回码 %d）" % p.returncode)
        s2 = open_store(d)
        recovered, recs2 = s2.render("青花瓷瓶", edition=ed1)
        print("重开后用冻结版 %d 渲染：%r，记录 %d 条，强停未破坏已确认版本"
              % (ed1, recovered, len(recs2)))
        assert recovered == old

        section("整理 compact 后各版仍正确，且无暂存文件残留")
        s2.apply({"新增": "n"})
        s2.compact()
        print("compact 后旧版:", s2.render("青花瓷瓶", edition=ed1)[0],
              " 新版:", s2.render("青花瓷瓶")[0])
        assert not any("tmp" in n for n in os.listdir(d))
        s2.close()

        section("读取预算（重开后渲染 ≤256 字符）")
        s3 = open_store(d)
        probe = "青花瓷瓶" + "z" * 251
        assert len(probe) <= 256
        s3.pager.reset_counters()
        s3.render(probe, edition=ed1)
        print("物理读页 %d，实际文件读取 %d 字节（预算 1 MiB）"
              % (s3.pager.physical_reads, s3.pager.bytes_read))
        assert s3.pager.bytes_read <= 1024 * 1024
        s3.close()

        print("\nDEMO OK")
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    main()
