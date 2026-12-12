"""跨进程的写者优先读写锁（基于 ``flock`` 三文件）。

单一 ``flock`` 文件的问题：在 Linux 上，已排队的排他等待者**不会**阻止
新的共享（SH）请求，于是高频读者可以让写者无限期饿死。这里用经典的
Courtois 写者优先方案，三个文件各司其职：

* ``wmutex``  写者之间互斥，并充当"有写者在等待/活动"的门闸；
* ``readtry`` 读者门闸：写者先在它上面排队，新读者到此即被挡住；
* ``resource`` 真正的读写互斥资源。

读者：SH(readtry) → SH(resource) → 释放 readtry。
写者：EX(wmutex) → EX(readtry) → EX(resource)，全部完成后逆序释放。

这样一旦写者开始等待，后续读者都会停在 readtry 上，写者只需等待
*已经在场*的读者离场，等待有界、不饿死，也不会死锁。
进程异常退出时内核自动释放全部 flock，因此崩溃安全。
"""

from __future__ import annotations

import contextlib
import fcntl
import os

_FILES = ("wmutex", "readtry", "resource")


class FileRWLock:
    def __init__(self, directory: str):
        self.dir = directory
        self._paths = {name: os.path.join(directory, ".rlock_" + name)
                       for name in _FILES}
        for p in self._paths.values():
            fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o644)
            os.close(fd)

    def _acquire(self, name: str, exclusive: bool) -> int:
        fd = os.open(self._paths[name], os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        return fd

    @contextlib.contextmanager
    def shared(self):
        gate = self._acquire("readtry", False)
        try:
            res = self._acquire("resource", False)
            try:
                yield
            finally:
                fcntl.flock(res, fcntl.LOCK_UN)
                os.close(res)
        finally:
            fcntl.flock(gate, fcntl.LOCK_UN)
            os.close(gate)

    @contextlib.contextmanager
    def exclusive(self):
        # 1) 写者互斥：同一时刻只有一个写者能进入
        wm = self._acquire("wmutex", True)
        try:
            # 2) 挡住门闸：此后新读者停在 readtry，无法再进入 resource
            gate = self._acquire("readtry", True)
            try:
                # 3) 等待在场读者全部退出，独占资源
                res = self._acquire("resource", True)
                try:
                    yield
                finally:
                    fcntl.flock(res, fcntl.LOCK_UN)
                    os.close(res)
            finally:
                fcntl.flock(gate, fcntl.LOCK_UN)
                os.close(gate)
        finally:
            fcntl.flock(wm, fcntl.LOCK_UN)
            os.close(wm)
