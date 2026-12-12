"""分页存储：仅追加段文件 + 有界 LRU 页缓存。

* 一个段就是一个 ``seg_NNNNN`` 文件，按 PAGE_SIZE 定长分页。
* 页一旦写入即不可变；分配器只在活动段末尾追加，写满开新段。
* 读取走 LRU 缓存；``physical_reads`` 统计真实 pread 次数，用于核对读取预算。
"""

from __future__ import annotations

import os
from collections import OrderedDict

from . import trie

SEG_PREFIX = "seg_"
SEG_PAGE_CAP = 60000  # 单段约 246 MiB，写满即开新段


class Pager:
    def __init__(self, directory, cache_pages=96):
        self.dir = directory
        self._fds = {}                    # seg -> 文件对象
        self._cache = OrderedDict()       # (seg,page) -> 解析后的页对象
        self.cache_limit = cache_pages
        self.physical_reads = 0
        self.bytes_read = 0
        # 分配状态（仅写模式使用）
        self.alloc_seg = None
        self.alloc_seg_pages = 0
        self.seg_pages = {}               # seg -> 已分配页数
        self._node_tail = bytearray()     # 活动段当前打包页里未写完的节点
        self._node_page = None
        self._node_off = trie.PAGE_HEADER
        self.writable = False

    # -- 段文件 ------------------------------------------------------------- #
    def seg_path(self, seg: int) -> str:
        return os.path.join(self.dir, "%s%05d" % (SEG_PREFIX, seg))

    def _open_fd(self, seg: int):
        fd = self._fds.get(seg)
        if fd is not None:
            return fd
        flag = "r+b" if self.writable else "rb"
        fd = open(self.seg_path(seg), flag)
        self._fds[seg] = fd
        return fd

    def begin_write(self, seg_pages, active_seg=None):
        """按 manifest 恢复分配状态；对活动段尾部做崩溃修复。"""
        self.writable = True
        # 该进程此前可能以只读方式渲染过，缓存的 fd 是只读的；统一升级
        for seg, ro_fd in list(self._fds.items()):
            if not ro_fd.writable():
                ro_fd.close()
                self._fds[seg] = open(self.seg_path(seg), "r+b")
        self.seg_pages = dict(seg_pages)
        if active_seg is None:
            active_seg = max(seg_pages) if seg_pages else self._new_segment()
        # 截断活动段尾部的半写页（崩溃残留）
        fd = self._open_fd(active_seg)
        good_len = self.seg_pages[active_seg] * trie.PAGE_SIZE
        fd.truncate(good_len)
        self.alloc_seg = active_seg
        self.alloc_seg_pages = self.seg_pages[active_seg]
        # 恢复活动段打包页的未写完内容
        if self.alloc_seg_pages > 0:
            page = self.alloc_seg_pages - 1
            data = self._raw_read(active_seg, page)
            used = int.from_bytes(data[2:4], "little")
            if used > trie.PAGE_HEADER:
                self._node_page = page
                self._node_off = used
                self._node_tail = bytearray(data[trie.PAGE_HEADER:used])

    def _new_segment(self) -> int:
        seg = max(self.seg_pages, default=0) + 1
        self.seg_pages[seg] = 0
        fd = open(self.seg_path(seg), "w+b")
        self._fds[seg] = fd
        self.alloc_seg = seg
        self.alloc_seg_pages = 0
        self._node_tail = bytearray()
        self._node_page = None
        self._node_off = trie.PAGE_HEADER
        return seg

    # -- 读 ----------------------------------------------------------------- #
    def _raw_read(self, seg: int, page: int) -> bytes:
        fd = self._open_fd(seg)
        fd.seek(page * trie.PAGE_SIZE)
        data = fd.read(trie.PAGE_SIZE)
        self.physical_reads += 1
        self.bytes_read += len(data)
        if len(data) < trie.PAGE_SIZE:
            data = data + b"\x00" * (trie.PAGE_SIZE - len(data))
        return data

    def read_page(self, seg: int, page: int):
        key = (seg, page)
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            return cached
        obj = trie.parse_page(self._raw_read(seg, page))
        self._cache[key] = obj
        self._cache.move_to_end(key)
        while len(self._cache) > self.cache_limit:
            self._cache.popitem(last=False)
        return obj

    def reset_counters(self):
        self.physical_reads = 0
        self.bytes_read = 0

    # -- 写 ----------------------------------------------------------------- #
    def _flush_packed_header(self):
        """把当前打包页的头部（含 used 长度）写回。"""
        if self._node_page is None:
            return
        fd = self._open_fd(self.alloc_seg)
        used = trie.PAGE_HEADER + len(self._node_tail)
        fd.seek(self._node_page * trie.PAGE_SIZE)
        fd.write(bytes([trie.TYPE_NODE, 0]) + used.to_bytes(2, "little")
                 + b"\x00" * 4)

    def alloc_page(self):
        """分配一整页（给链页等使用），返回 (seg, page)。"""
        self._flush_packed_header()
        self._node_tail = bytearray()
        self._node_page = None
        self._node_off = trie.PAGE_HEADER
        if self.alloc_seg_pages >= SEG_PAGE_CAP:
            self._new_segment()
        seg = self.alloc_seg
        page = self.alloc_seg_pages
        self.alloc_seg_pages += 1
        self.seg_pages[seg] = self.alloc_seg_pages
        return seg, page

    def write_page(self, seg: int, page: int, data: bytes):
        if len(data) < trie.PAGE_SIZE:
            data = data + b"\x00" * (trie.PAGE_SIZE - len(data))
        fd = self._open_fd(seg)
        fd.seek(page * trie.PAGE_SIZE)
        fd.write(data)
        # 页内容变了，丢弃可能存在的旧解析结果
        self._cache.pop((seg, page), None)

    def append_node_bytes(self, encoded: bytes):
        """把一个节点的字节追加进打包页，返回 (seg, page, off)。

        装不下就封页开新页；页头的 used 字段随写随更新，保证崩溃后
        重开仍能解析已落盘的节点。
        """
        need = len(encoded)
        if (self._node_page is None
                or self._node_off + need > trie.PAGE_SIZE):
            if self.alloc_seg_pages >= SEG_PAGE_CAP:
                self._new_segment()
            seg = self.alloc_seg
            page = self.alloc_seg_pages
            self.alloc_seg_pages += 1
            self.seg_pages[seg] = self.alloc_seg_pages
            fd = self._open_fd(seg)
            fd.seek(page * trie.PAGE_SIZE)
            fd.write(b"\x00" * trie.PAGE_SIZE)
            self._node_page = page
            self._node_tail = bytearray()
            self._node_off = trie.PAGE_HEADER
        seg = self.alloc_seg
        page = self._node_page
        off = self._node_off
        fd = self._open_fd(seg)
        fd.seek(page * trie.PAGE_SIZE + off)
        fd.write(encoded)
        self._node_tail.extend(encoded)
        self._node_off += need
        self._flush_packed_header()
        # 同页追加后，旧解析结果作废
        self._cache.pop((seg, page), None)
        return seg, page, off

    def fsync(self):
        for fd in self._fds.values():
            fd.flush()
            os.fsync(fd.fileno())

    def close(self):
        for fd in self._fds.values():
            try:
                fd.close()
            except OSError:
                pass
        self._fds.clear()
        self._cache.clear()


class CompactPager:
    """整理时使用的全新只写分页器。

    引用一律使用*最终段号*（``base_seg + 本地序号``），文件先以
    ``seg_tmp_<最终号>`` 暂存，提交清单后再原子改名，因此页内无需重映射。
    """

    def __init__(self, directory, base_seg):
        self.dir = directory
        self.base_seg = base_seg
        self._fd = None
        self._all_fds = {}
        self.local_seg = 0
        self.seg = None          # 当前最终段号
        self.pages = 0
        self._node_tail = bytearray()
        self._node_page = None
        self._node_off = trie.PAGE_HEADER
        self.seg_pages = {}      # 最终段号 -> 页数

    def tmp_path(self, final_seg: int) -> str:
        return os.path.join(self.dir, "%stmp_%05d" % (SEG_PREFIX, final_seg))

    def final_path(self, final_seg: int) -> str:
        return os.path.join(self.dir, "%s%05d" % (SEG_PREFIX, final_seg))

    def _rotate(self):
        if self._fd is not None:
            self._fd.flush()
            os.fsync(self._fd.fileno())
        self.local_seg += 1
        self.seg = self.base_seg + self.local_seg
        self.pages = 0
        self.seg_pages[self.seg] = 0
        self._fd = open(self.tmp_path(self.seg), "w+b")
        self._all_fds[self.seg] = self._fd
        self._node_tail = bytearray()
        self._node_page = None
        self._node_off = trie.PAGE_HEADER

    def _ensure_space(self, need):
        if self._fd is None:
            self._rotate()
        if self._node_page is not None and self._node_off + need <= trie.PAGE_SIZE:
            return
        if self._node_page is None or self.pages >= SEG_PAGE_CAP:
            self._rotate()
        seg = self.seg
        page = self.pages
        self.pages += 1
        self.seg_pages[seg] = self.pages
        self._fd.seek(page * trie.PAGE_SIZE)
        self._fd.write(b"\x00" * trie.PAGE_SIZE)
        self._node_page = page
        self._node_tail = bytearray()
        self._node_off = trie.PAGE_HEADER

    def _flush_header(self):
        used = trie.PAGE_HEADER + len(self._node_tail)
        self._fd.seek(self._node_page * trie.PAGE_SIZE)
        self._fd.write(bytes([trie.TYPE_NODE, 0])
                       + used.to_bytes(2, "little") + b"\x00" * 4)

    def append_node_bytes(self, encoded: bytes):
        self._ensure_space(len(encoded))
        seg, page, off = self.seg, self._node_page, self._node_off
        self._fd.seek(page * trie.PAGE_SIZE + off)
        self._fd.write(encoded)
        self._node_tail.extend(encoded)
        self._node_off += len(encoded)
        self._flush_header()
        return seg, page, off

    def alloc_page(self):
        # 先封掉当前打包页
        self._node_tail = bytearray()
        self._node_page = None
        self._node_off = trie.PAGE_HEADER
        if self._fd is None or self.pages >= SEG_PAGE_CAP:
            self._rotate()
        seg, page = self.seg, self.pages
        self.pages += 1
        self.seg_pages[seg] = self.pages
        self._fd.seek(page * trie.PAGE_SIZE)
        self._fd.write(b"\x00" * trie.PAGE_SIZE)
        return seg, page

    def write_page(self, seg: int, page: int, data: bytes):
        if len(data) < trie.PAGE_SIZE:
            data = data + b"\x00" * trie.PAGE_SIZE
        fd = self._all_fds[seg]
        fd.seek(page * trie.PAGE_SIZE)
        fd.write(data)

    def finish(self):
        if self._fd is not None:
            self._flush_header()
        for fd in self._all_fds.values():
            fd.flush()
            os.fsync(fd.fileno())
            fd.close()
        self._all_fds.clear()
        self._fd = None
