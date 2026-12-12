"""术语库本地服务。

存储布局（目录即库）
====================
``manifest.json``
    原子替换的清单：当前根、各冻结版根引用、段页数、下一个版号。
``seg_NNNNN``
    不可变分页段文件；写时复制只追加新页，冻结版因此永远指向旧页。
``.rlock_*``
    跨进程的写者优先读写锁（见 filelock.py）：写操作排他、render 共享，
    且高频读者不会让写者饿死。

崩溃安全
========
* 页随写随刷头部，段尾部半写页在重开时按清单页数截断。
* 清单走 tmp + ``os.replace`` + 目录 fsync；未提交的一批改动整体不可见。
* 整理出新段、提交清单后再清理旧段；中途强停只会留下无人引用的孤儿段。
* 锁基于 ``flock``，进程异常退出时内核自动释放，不会残留死锁。
"""

from __future__ import annotations

import json
import os
import threading

from . import trie
from .filelock import FileRWLock
from .pager import Pager, CompactPager, SEG_PREFIX

MANIFEST = "manifest.json"
MANIFEST_TMP = "manifest.tmp"
LEGACY_LOCK = "lock"


class Store:
    def __init__(self, path: str):
        self.path = os.path.abspath(path)
        os.makedirs(self.path, exist_ok=True)
        if not os.path.isdir(self.path):
            raise NotADirectoryError(path)
        self._lock = threading.RLock()
        self._closed = False
        self.pager = Pager(self.path)
        self.rwlock = FileRWLock(self.path)
        self.manifest = self._read_manifest()
        # 注意：打开时不清理任何段——读者可能与写者并发，只有持排他锁、
        # 重读最新清单后才能安全回收，见 _sweep_orphan_segments_locked。

    # -- 清单与锁 ----------------------------------------------------------- #
    def _manifest_path(self) -> str:
        return os.path.join(self.path, MANIFEST)

    def _read_manifest(self) -> dict:
        mp = self._manifest_path()
        if not os.path.exists(mp):
            return {
                "version": 1,
                "next_edition": 1,
                "active_seg": None,
                "seg_pages": {},
                "current_root": None,
                "editions": {},
            }
        with open(mp, "r", encoding="utf-8") as f:
            return json.load(f)

    def _write_manifest(self, manifest: dict) -> None:
        tmp = os.path.join(self.path, MANIFEST_TMP)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(manifest, f, separators=(",", ":"), sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._manifest_path())
        dfd = os.open(self.path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)

    def _sweep_orphan_segments_locked(self):
        """清单是唯一事实来源；清掉它不再引用的段和崩溃残留的暂存段。

        只能在已持排他锁、且刚刚重读清单后调用。
        """
        live = {int(k) for k in self.manifest.get("seg_pages", {})}
        for name in os.listdir(self.path):
            path = os.path.join(self.path, name)
            if name == LEGACY_LOCK:
                # 旧版本的单锁文件已被写者优先读写锁取代
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            elif name.startswith(SEG_PREFIX + "tmp_"):
                suffix = name[len(SEG_PREFIX) + 4:]
                if suffix.isdigit():
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass
            elif name.startswith(SEG_PREFIX) \
                    and name[len(SEG_PREFIX):].isdigit():
                seg = int(name[len(SEG_PREFIX):])
                if seg not in live:
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        pass

    def _ensure_writable(self):
        if not self.pager.writable:
            seg_pages = {int(k): v for k, v in
                         self.manifest["seg_pages"].items()}
            active = self.manifest.get("active_seg")
            self.pager.begin_write(seg_pages, active)

    def _check_open(self):
        if self._closed:
            raise ValueError("术语库已关闭")

    # -- apply -------------------------------------------------------------- #
    def apply(self, mapping) -> None:
        """整批登记术语。值为 str 则新增/更正，为 None 则移除原词。

        整批原子：先校验全部条目，任一条非法则一条都不落地。
        空原词必须整批拒绝。
        """
        self._check_open()
        if not hasattr(mapping, "items"):
            raise TypeError("mapping 必须是 原词->替换词/None 的映射")
        items = list(mapping.items())
        for key, value in items:
            if not isinstance(key, str) or len(key) == 0:
                raise ValueError("空原词非法，整批拒绝")
            if value is not None and not isinstance(value, str):
                raise TypeError("替换词必须是字符串或 None")
        with self._lock, self.rwlock.exclusive():
            self.manifest = self._read_manifest()
            self._sweep_orphan_segments_locked()
            self._ensure_writable()
            tree = trie.BuilderTree(self.pager,
                                    self.manifest["current_root"])
            for key, value in items:
                if value is None:
                    tree.delete(key)
                else:
                    tree.insert(key, value)
            new_root = tree.flush()
            self.pager.fsync()
            new_manifest = dict(self.manifest)
            new_manifest["current_root"] = new_root
            new_manifest["active_seg"] = self.pager.alloc_seg
            new_manifest["seg_pages"] = dict(self.pager.seg_pages)
            self._write_manifest(new_manifest)
            self.manifest = new_manifest

    # -- 冻结版 ------------------------------------------------------------- #
    def pin(self) -> int:
        """冻结当前术语版，返回冻结编号（从 1 开始递增）。"""
        self._check_open()
        with self._lock, self.rwlock.exclusive():
            self.manifest = self._read_manifest()
            self._sweep_orphan_segments_locked()
            self._ensure_writable()
            tree = trie.BuilderTree(self.pager,
                                    self.manifest["current_root"])
            root_ref = tree.flush()  # 空库也落一个空根节点
            self.pager.fsync()
            edition = self.manifest["next_edition"]
            new_manifest = dict(self.manifest)
            new_manifest["next_edition"] = edition + 1
            new_manifest["current_root"] = root_ref
            editions = dict(self.manifest.get("editions", {}))
            editions[str(edition)] = root_ref
            new_manifest["editions"] = editions
            new_manifest["active_seg"] = self.pager.alloc_seg
            new_manifest["seg_pages"] = dict(self.pager.seg_pages)
            self._write_manifest(new_manifest)
            self.manifest = new_manifest
            return edition

    def release(self, edition: int) -> None:
        """释放冻结版；编号未知或已释放时抛 KeyError。"""
        self._check_open()
        key = str(edition)
        with self._lock, self.rwlock.exclusive():
            self.manifest = self._read_manifest()
            self._sweep_orphan_segments_locked()
            editions = dict(self.manifest.get("editions", {}))
            if key not in editions:
                raise KeyError(edition)
            del editions[key]
            new_manifest = dict(self.manifest)
            new_manifest["editions"] = editions
            self._write_manifest(new_manifest)
            self.manifest = new_manifest

    # -- render ------------------------------------------------------------- #
    def _root_for(self, edition, manifest: dict) -> int:
        if edition is None:
            root = manifest.get("current_root")
            if root is None:
                raise ValueError("术语库为空，尚无可用版本")
            return root
        key = str(edition)
        editions = manifest.get("editions", {})
        if key not in editions:
            raise KeyError(edition)
        return editions[key]

    def render(self, text: str, edition=None):
        """按版转换文本，返回 (新文本, 替换记录列表)。

        记录为 ``((起点, 终点), 原词, 替换词)``，位置以输入*字符*计、
        终点为排他边界（与切片一致）。render 全程持共享锁，
        与并发的 apply/compact 互不破坏。
        """
        self._check_open()
        if not isinstance(text, str):
            raise TypeError("render 只接受字符串")
        if text == "":
            return "", []
        with self._lock, self.rwlock.shared():
            manifest = self._read_manifest()
            root_ref = self._root_for(edition, manifest)
            self.pager.reset_counters()
            return trie.render(self.pager, root_ref, text)

    # -- 整理 --------------------------------------------------------------- #
    def compact(self) -> None:
        """重写所有仍被引用的页，回收各冻结版不再需要的旧页。"""
        self._check_open()
        with self._lock, self.rwlock.exclusive():
            self.manifest = self._read_manifest()
            self._sweep_orphan_segments_locked()
            if self.manifest.get("current_root") is None \
                    and not self.manifest.get("editions"):
                return
            src_pager = self.pager
            base_seg = max((int(k) for k in
                            self.manifest.get("seg_pages", {})),
                           default=0)
            dst = CompactPager(self.path, base_seg)
            memo = {}  # 旧 NodeRef -> 新 NodeRef，保留跨版本共享子树

            def copy_node(old_ref: int) -> int:
                if old_ref in memo:
                    return memo[old_ref]
                node = trie.load_node(src_pager, old_ref)
                new_kids = []
                if node.chain is not None:
                    ref = node.chain
                    while ref != 0:
                        seg, page = trie.decode_pageref(ref)
                        chain = src_pager.read_page(seg, page)
                        if not isinstance(chain, trie.ChainPage):
                            raise ValueError("链引用损坏")
                        for cp, kid_ref in chain.recs:
                            new_kids.append((cp, copy_node(kid_ref)))
                        ref = chain.next_ref
                else:
                    for cp, kid_ref in node.kids:
                        new_kids.append((cp, copy_node(kid_ref)))
                new_ref = trie.write_node(dst, node.label, node.value,
                                          sorted(new_kids))
                memo[old_ref] = new_ref
                return new_ref

            new_editions = {}
            for key, ref in self.manifest["editions"].items():
                new_editions[key] = copy_node(ref)
            cur_ref = self.manifest["current_root"]
            new_current = copy_node(cur_ref) if cur_ref is not None else None
            dst.finish()

            # 段号在写入时就是最终号；暂存文件原子改名，引用无需重映射
            for final_seg in sorted(dst.seg_pages):
                os.replace(dst.tmp_path(final_seg),
                           dst.final_path(final_seg))

            new_manifest = {
                "version": 1,
                "next_edition": self.manifest["next_edition"],
                "active_seg": max(dst.seg_pages),
                "seg_pages": {str(s): p for s, p in
                              dst.seg_pages.items()},
                "current_root": new_current,
                "editions": new_editions,
            }
            dfd = os.open(self.path, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
            self._write_manifest(new_manifest)

            # 旧段已不在清单中，尽快删除；删不掉也只留下次启动清理的孤儿
            live = {int(k) for k in new_manifest["seg_pages"]}
            for name in os.listdir(self.path):
                if (name.startswith(SEG_PREFIX)
                        and name[len(SEG_PREFIX):].isdigit()
                        and int(name[len(SEG_PREFIX):]) not in live):
                    try:
                        os.unlink(os.path.join(self.path, name))
                    except FileNotFoundError:
                        pass
            self.manifest = new_manifest
            self.pager.close()
            self.pager = Pager(self.path)

    # -- 关闭 --------------------------------------------------------------- #
    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.pager.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def open_store(path: str) -> Store:
    """打开（必要时创建）术语库目录，返回服务对象。"""
    return Store(path)
