"""分页基数树（radix trie）。

设计要点
========
* 每个节点代表一条入边：边标签（原词的一段）存在子节点上，根节点标签为空串。
* 节点打包在 4096 字节的页内；子节点过多时转为排序的链页（chain page）。
* 页一旦写入即不可变；修改走写时复制（COW），旧版术语（冻结版）因此永远可用。
* 字符一律按 Python ``str``（Unicode 码点）处理，落盘时标签与替换值用 UTF-8 编码，
  因此长度与替换范围都以*字符*计，天然支持多字节字符。
"""

from __future__ import annotations

import bisect
import collections
import struct

PAGE_SIZE = 4096
PAGE_HEADER = 8
TYPE_NODE = 1
TYPE_CHAIN = 2

# 链页头：类型 H + 已用 H + 记录数 H + 下一页 I（小端无填充，共 8 字节）
CHAIN_HEADER = 8
# 链页每条记录：码点 uint32 + 段 uint16 + 页 uint16 + 页内偏移 uint16 = 10 字节
CHAIN_RECORD = 10
CHAIN_CAP = (PAGE_SIZE - CHAIN_HEADER) // CHAIN_RECORD

# 普通节点内联子节点上限（超过则转链页，保证单节点总能放进一页）
INLINE_MAX = 200

_NULL = 0


# --------------------------------------------------------------------------- #
# 引用编码
# --------------------------------------------------------------------------- #
def encode_pageref(seg: int, page: int) -> int:
    return (seg << 16) | page


def decode_pageref(ref: int) -> tuple[int, int]:
    return ref >> 16, ref & 0xFFFF


def encode_noderef(seg: int, page: int, off: int) -> int:
    return (seg << 32) | (page << 16) | off


def decode_noderef(ref: int) -> tuple[int, int, int]:
    return (ref >> 32) & 0xFFFF, (ref >> 16) & 0xFFFF, ref & 0xFFFF


# --------------------------------------------------------------------------- #
# 只读侧的数据结构
# --------------------------------------------------------------------------- #
class Node:
    __slots__ = ("off", "label", "value", "chain", "kids")

    def __init__(self, off, label, value, chain, kids):
        self.off = off            # 页内偏移
        self.label = label        # str，入边标签
        self.value = value        # None=非终点；str（含空串）=终点替换值
        self.chain = chain        # None 或链头 PageRef
        self.kids = kids          # [(首码点, NodeRef)]，按码点排序


class ChainPage:
    __slots__ = ("recs", "next_ref")

    def __init__(self, recs, next_ref):
        self.recs = recs                      # [(cp, NodeRef)] 有序
        self.next_ref = next_ref              # 下一页 PageRef，0 表示结束


class _NodePayload:
    """打包页解析结果。"""
    __slots__ = ("nodes", "off_index")

    def __init__(self, nodes):
        self.nodes = nodes
        self.off_index = {n.off: n for n in nodes}


# --------------------------------------------------------------------------- #
# 节点编码 / 页解码
# --------------------------------------------------------------------------- #
def _encode_node(label: str, value, chain_ref, kid_recs) -> bytes:
    """把一个节点编码为字节串。kid_recs 为已排序的 [(cp, NodeRef)]。"""
    parts = []
    flags = 0
    if value is not None:
        flags |= 0x01
    if chain_ref is not None:
        flags |= 0x02
    parts.append(struct.pack("<B", flags))

    label_b = label.encode("utf-8")
    if len(label_b) > 0xFFFF:
        raise ValueError("术语标签过长，超出单页容量")
    parts.append(struct.pack("<H", len(label_b)))
    parts.append(label_b)

    if value is not None:
        val_b = value.encode("utf-8")
        if len(val_b) > 0xFFFFFFFF:
            raise ValueError("替换值过长")
        parts.append(struct.pack("<I", len(val_b)))
        parts.append(val_b)

    if chain_ref is not None:
        parts.append(struct.pack("<I", chain_ref))
    else:
        parts.append(struct.pack("<H", len(kid_recs)))
        for cp, nref in kid_recs:
            seg, page, off = decode_noderef(nref)
            parts.append(struct.pack("<IHHH", cp, seg, page, off))
    return b"".join(parts)


def parse_page(data: bytes):
    ptype, _used = struct.unpack_from("<HH", data, 0)
    if ptype == TYPE_CHAIN:
        # 与写入端 pack_into("<HHI", ..., TYPE_CHAIN, n, next_ref) 对应
        _, n, next_ref = struct.unpack_from("<HHI", data, 0)
        recs = []
        pos = CHAIN_HEADER
        for _ in range(n):
            cp, seg, page, off = struct.unpack_from("<IHHH", data, pos)
            recs.append((cp, encode_noderef(seg, page, off)))
            pos += CHAIN_RECORD
        return ChainPage(recs, next_ref)

    if ptype != TYPE_NODE:
        raise ValueError("未知页类型: %r" % ptype)
    nodes = []
    pos = PAGE_HEADER
    end = struct.unpack_from("<H", data, 2)[0]
    while pos < end:
        off = pos
        (flags,) = struct.unpack_from("<B", data, pos)
        pos += 1
        (llen,) = struct.unpack_from("<H", data, pos)
        pos += 2
        label = data[pos:pos + llen].decode("utf-8")
        pos += llen
        if flags & 0x01:
            (vlen,) = struct.unpack_from("<I", data, pos)
            pos += 4
            value = data[pos:pos + vlen].decode("utf-8")
            pos += vlen
        else:
            value = None
        if flags & 0x02:
            (chain_ref,) = struct.unpack_from("<I", data, pos)
            pos += 4
            nodes.append(Node(off, label, value, chain_ref, ()))
        else:
            (nkid,) = struct.unpack_from("<H", data, pos)
            pos += 2
            kids = []
            for _ in range(nkid):
                cp, seg, page, koff = struct.unpack_from("<IHHH", data, pos)
                kids.append((cp, encode_noderef(seg, page, koff)))
                pos += CHAIN_RECORD
            nodes.append(Node(off, label, value, None, kids))
    return _NodePayload(nodes)


# --------------------------------------------------------------------------- #
# 只读检索
# --------------------------------------------------------------------------- #
def _dispatch(pager, node: Node, cp: int):
    """在节点的子节点中按首码点定位，返回 NodeRef 或 None。"""
    if node.chain is not None:
        ref = node.chain
        while ref != _NULL:
            seg, page = decode_pageref(ref)
            cp_obj = pager.read_page(seg, page)
            if not isinstance(cp_obj, ChainPage):
                raise ValueError("链引用指向了非链页")
            recs = cp_obj.recs
            # recs 按码点全局有序；用哑元组直接二分，避免每次构造键列表
            idx = bisect.bisect_left(recs, (cp, -1))
            if idx < len(recs) and recs[idx][0] == cp:
                return recs[idx][1]
            if idx < len(recs):
                return None  # 落在本页区间内却没命中
            ref = cp_obj.next_ref
        return None
    kids = node.kids
    idx = bisect.bisect_left(kids, (cp, -1))
    if idx < len(kids) and kids[idx][0] == cp:
        return kids[idx][1]
    return None


def load_node(pager, nref: int) -> Node:
    seg, page, off = decode_noderef(nref)
    payload = pager.read_page(seg, page)
    if not isinstance(payload, _NodePayload):
        raise ValueError("节点引用指向了非节点页")
    return payload.off_index[off]


def _longest_match(pager, root_ref: int, text: str, start: int):
    """从 start 出发走树，返回 (终点位置, 原词, 替换值) 或 None。

    沿同一条路径取*最深*的终点，即同一起点多个原词命中时取最长者。
    """
    node = load_node(pager, root_ref)
    pos = start
    n = len(text)
    last = None
    while True:
        if node.value is not None:
            last = (pos, text[start:pos], node.value)
        if pos >= n:
            break
        kid_ref = _dispatch(pager, node, ord(text[pos]))
        if kid_ref is None:
            break
        kid = load_node(pager, kid_ref)
        label = kid.label
        end = pos + len(label)
        if end > n or text[pos:end] != label:
            break
        node = kid
        pos = end
    return last


def render(pager, root_ref, text: str):
    """按左→右、最长匹配、不二次扫描的规则转换文本。"""
    if not isinstance(text, str):
        raise TypeError("render 只接受字符串")
    if root_ref is None:
        return text, []
    out = []
    records = []
    i = 0
    n = len(text)
    while i < n:
        hit = _longest_match(pager, root_ref, text, i)
        if hit is None:
            out.append(text[i])  # 未匹配字符照留
            i += 1
            continue
        end, old_term, replacement = hit
        out.append(replacement)  # 替换值可为空串；替换后的文字不会再参与替换
        records.append(((i, end), old_term, replacement))
        i = end
    return "".join(out), records


# --------------------------------------------------------------------------- #
# 写入侧：可变 builder 树（COW，带深度换出以限制内存）
# --------------------------------------------------------------------------- #
class Builder:
    __slots__ = ("label", "value", "kids", "old_ref", "dirty",
                 "parent", "slot_cp", "depth", "resident", "seq")

    def __init__(self, label, value, parent, slot_cp, depth, seq):
        self.label = label
        self.value = value
        # kids: int 码点 -> Builder（驻留）或 int NodeRef（已换出/未改动）
        self.kids = {}
        self.old_ref = None
        self.dirty = False
        self.parent = parent
        self.slot_cp = slot_cp
        self.depth = depth
        self.resident = True
        self.seq = seq


class BuilderTree:
    """一批 mapping 的全部修改在一棵 builder 树上完成，提交时整体落盘。

    驻留管理用 FIFO 队列：超过上限就从最老的驻留节点里挑出"没有驻留后代"
    的子树落盘。换出节点保留 parent 回链以便安全摘除；之后再被修改时，
    按普通 COW 重新载入并重写，旧页仍服务于冻结版。
    """

    def __init__(self, pager, root_ref, evict_high=4000):
        self.pager = pager
        self.evict_high = evict_high
        self._seq = 0
        self._queue = collections.deque()   # 驻留 Builder（含根）
        self._resident_count = 0
        if root_ref is None:
            self.root = Builder("", None, None, 0, 0, self._next_seq())
        else:
            root_node = load_node(pager, root_ref)
            self.root = self._materialize(root_node, None, 0, 0)
            self.root.old_ref = root_ref
        self._resident_count = 1

    def _next_seq(self):
        self._seq += 1
        return self._seq

    # -- 载入 / 驻留管理 --------------------------------------------------- #
    def _materialize(self, node: Node, parent, slot_cp, depth) -> Builder:
        b = Builder(node.label, node.value, parent, slot_cp, depth,
                    self._next_seq())
        if node.chain is not None:
            ref = node.chain
            while ref != _NULL:
                seg, page = decode_pageref(ref)
                chain = pager_read_chain(self.pager, seg, page)
                for cp, nref in chain.recs:
                    b.kids[cp] = nref
                ref = chain.next_ref
        else:
            for cp, nref in node.kids:
                b.kids[cp] = nref
        self._register(b)
        return b

    def _register(self, b: Builder):
        b.resident = True
        self._resident_count += 1
        self._queue.append(b)

    def _load_child(self, parent: Builder, cp: int):
        slot = parent.kids.get(cp)
        if isinstance(slot, Builder):
            return slot
        if slot is None:
            return None
        node = load_node(self.pager, slot)
        b = self._materialize(node, parent, cp, parent.depth + 1)
        b.old_ref = slot
        parent.kids[cp] = b
        self._evict_if_needed()
        return b

    def _evict_if_needed(self):
        """驻留超限时，落盘最老的、无驻留后代的子树（根除外）。"""
        while self._resident_count > self.evict_high:
            victim = None
            skipped = 0
            qlen = len(self._queue)
            for _ in range(qlen):
                b = self._queue.popleft()
                if b is self.root or not b.resident:
                    continue
                if any(isinstance(c, Builder) for c in b.kids.values()):
                    # 还有驻留后代，放到队尾稍后再看
                    self._queue.append(b)
                    skipped += 1
                    continue
                victim = b
                break
            if victim is None:
                # 全部都是带驻留后代的内部节点；把跳过的还回去，等下次
                if skipped == 0:
                    return
                continue
            self._flush_subtree(victim)

    def _flush_subtree(self, b: Builder) -> int:
        kid_refs = []
        for cp in sorted(b.kids):
            child = b.kids[cp]
            if isinstance(child, Builder):
                kid_refs.append((cp, self._flush_subtree(child)))
            else:
                kid_refs.append((cp, child))
        nref = write_node(self.pager, b.label, b.value, kid_refs)
        b.resident = False
        self._resident_count -= 1
        if b.parent is not None:
            b.parent.kids[b.slot_cp] = nref
        return nref

    # -- 增删改 ------------------------------------------------------------ #
    def insert(self, key: str, value: str) -> None:
        self._insert(self.root, key, value)
        self._evict_if_needed()

    def _insert(self, b: Builder, key: str, value: str) -> None:
        cp = ord(key[0])
        kid = self._load_child(b, cp)
        if kid is None:
            leaf = Builder(key, value, b, cp, b.depth + 1, self._next_seq())
            leaf.dirty = True
            b.kids[cp] = leaf
            self._register(leaf)
            b.dirty = True
            return
        label = kid.label
        p = _common_prefix(label, key)
        if p == len(label):
            if p == len(key):
                if kid.value != value:
                    kid.value = value
                    kid.dirty = True
                    b.dirty = True
            else:
                self._insert(kid, key[p:], value)
                b.dirty = True
            return
        # 需要分裂：新建中间节点 mid
        mid_value = value if p == len(key) else None
        mid = Builder(label[:p], mid_value, b, cp, b.depth + 1,
                      self._next_seq())
        mid.dirty = True
        kid.label = label[p:]
        kid.parent = mid
        kid.slot_cp = ord(kid.label[0])
        kid.depth = mid.depth + 1
        mid.kids[kid.slot_cp] = kid
        if p < len(key):
            leaf = Builder(key[p:], value, mid, ord(key[p]),
                           mid.depth + 1, self._next_seq())
            leaf.dirty = True
            mid.kids[leaf.slot_cp] = leaf
            self._register(leaf)
        b.kids[cp] = mid
        self._register(mid)
        b.dirty = True

    def delete(self, key: str) -> bool:
        found = self._delete(self.root, key)
        if found:
            self._evict_if_needed()
        return found

    def _delete(self, b: Builder, key: str) -> bool:
        cp = ord(key[0])
        kid = self._load_child(b, cp)
        if kid is None:
            return False
        label = kid.label
        p = _common_prefix(label, key)
        if p != len(label) or p > len(key):
            return False
        if p == len(key):
            if kid.value is None:
                return False
            kid.value = None
            kid.dirty = True
            if not kid.kids:
                del b.kids[cp]
            b.dirty = True
            return True
        ok = self._delete(kid, key[p:])
        if ok:
            if kid.value is None and not kid.kids:
                del b.kids[cp]
            b.dirty = True
        return ok

    # -- 提交 -------------------------------------------------------------- #
    def flush(self) -> int:
        return self._flush_subtree(self.root)


def pager_read_chain(pager, seg, page) -> ChainPage:
    obj = pager.read_page(seg, page)
    if not isinstance(obj, ChainPage):
        raise ValueError("期望链页")
    return obj


def _common_prefix(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


# --------------------------------------------------------------------------- #
# 页写入
# --------------------------------------------------------------------------- #
def write_chain_pages(pager, recs) -> int:
    """把有序 (cp, NodeRef) 记录写成链页，返回链头 PageRef。"""
    chunks = [recs[i:i + CHAIN_CAP]
              for i in range(0, len(recs), CHAIN_CAP)]
    next_ref = _NULL
    head = _NULL
    last = len(chunks) - 1
    for idx in range(last, -1, -1):
        chunk = chunks[idx]
        buf = bytearray(PAGE_SIZE)
        struct.pack_into("<HHI", buf, 0, TYPE_CHAIN, len(chunk), next_ref)
        pos = CHAIN_HEADER
        for cp, nref in chunk:
            seg, page, off = decode_noderef(nref)
            struct.pack_into("<IHHH", buf, pos, cp, seg, page, off)
            pos += CHAIN_RECORD
        seg, page = pager.alloc_page()
        pager.write_page(seg, page, bytes(buf[:pos]))
        head = encode_pageref(seg, page)
        next_ref = head
    return head


def write_node(pager, label: str, value, kid_recs) -> int:
    """写一个节点（必要时自动转链页），返回 NodeRef。"""
    chain_ref = None
    inline = kid_recs
    if len(kid_recs) > INLINE_MAX:
        chain_ref = write_chain_pages(pager, kid_recs)
        inline = []
    encoded = _encode_node(label, value, chain_ref, inline)
    if len(encoded) > PAGE_SIZE - PAGE_HEADER:
        raise ValueError("单个节点超出页容量")
    seg, page, off = pager.append_node_bytes(encoded)
    return encode_noderef(seg, page, off)
