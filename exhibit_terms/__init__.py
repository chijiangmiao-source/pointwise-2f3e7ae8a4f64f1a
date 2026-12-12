"""博物馆展签术语本地服务。

公开接口：``open_store(path)`` 返回的对象支持
``apply`` / ``pin`` / ``render`` / ``release`` / ``compact`` / ``close``。
"""

from .store import open_store, Store

__all__ = ["open_store", "Store"]
