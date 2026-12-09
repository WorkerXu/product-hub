"""Pure-Python MaxMind DB v2 reader using only the Python standard library.

Supports IPv4 and IPv6 lookup trees, 24/28/32-bit records, data section
pointers, extended types, and Windows-safe mmap lifecycle cleanup.
"""

from __future__ import annotations

import ipaddress
import mmap
from pathlib import Path
import struct
import threading
from typing import Any

METADATA_MARKER = b"\xab\xcd\xefMaxMind.com"
_DATA_SECTION_SEPARATOR_LEN = 16
_MAX_POINTER_DEPTH = 16


class MMDBError(ValueError):
    """Raised when a MaxMind DB file is malformed or unsupported."""


class MMDBReader:
    """Thread-safe read-only MaxMind DB v2 reader backed by mmap."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._file = self.path.open("rb")
        self._closed = False
        try:
            self._file_size = self._file.seek(0, 2)
            if self._file_size <= 0:
                raise MMDBError(f"MMDB 文件为空：{self.path}")
            self._file.seek(0)
            self._buf: mmap.mmap | None = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
            meta_offset = self._find_metadata_offset()
            self._metadata_start = meta_offset
            metadata, _ = self._decode_value(meta_offset, base_offset=meta_offset)
            if not isinstance(metadata, dict):
                raise MMDBError("MMDB metadata 格式无效。")

            major = int(metadata.get("binary_format_major_version") or 0)
            if major != 2:
                raise MMDBError(f"不支持的 MMDB 版本：{major}")

            self.metadata: dict[str, Any] = metadata
            self.node_count = int(metadata["node_count"])
            self.record_size = int(metadata["record_size"])
            self.ip_version = int(metadata["ip_version"])
            self.database_type = str(metadata.get("database_type") or "")
            self.build_epoch = int(metadata.get("build_epoch") or 0)

            if self.record_size not in (24, 28, 32):
                raise MMDBError(f"不支持的 MMDB record_size：{self.record_size}")
            if self.ip_version not in (4, 6):
                raise MMDBError(f"不支持的 MMDB ip_version：{self.ip_version}")

            self._node_byte_size = (self.record_size * 2) // 8
            self._search_tree_size = self.node_count * self._node_byte_size
            self._data_section_start = self._search_tree_size + _DATA_SECTION_SEPARATOR_LEN
            if self._data_section_start > self._metadata_start:
                raise MMDBError("MMDB 搜索树边界超出文件长度。")

            self._ipv4_start_node, self._ipv4_shortcut = self._compute_ipv4_start()
        except Exception:
            self.close()
            raise

    def __enter__(self) -> MMDBReader:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            buf = getattr(self, "_buf", None)
            self._buf = None
            if buf is not None:
                try:
                    buf.close()
                except Exception:
                    pass
            file_obj = getattr(self, "_file", None)
            if file_obj is not None:
                try:
                    file_obj.close()
                except Exception:
                    pass

    def _find_metadata_offset(self) -> int:
        assert self._buf is not None
        window = min(self._file_size, 128 * 1024)
        start = self._file_size - window
        tail = self._buf[start:self._file_size]
        pos = tail.rfind(METADATA_MARKER)
        if pos < 0:
            raise MMDBError("未找到有效的 MaxMind DB 元数据标记。")
        return start + pos + len(METADATA_MARKER)

    def _read_record(self, node_num: int, bit: int) -> int:
        assert self._buf is not None
        offset = node_num * self._node_byte_size
        chunk = self._buf[offset:offset + self._node_byte_size]
        if self.record_size == 24:
            part = chunk[:3] if bit == 0 else chunk[3:6]
            return int.from_bytes(part, "big")
        if self.record_size == 28:
            mid = chunk[3]
            if bit == 0:
                return ((mid >> 4) << 24) | (chunk[0] << 16) | (chunk[1] << 8) | chunk[2]
            return ((mid & 0x0F) << 24) | (chunk[4] << 16) | (chunk[5] << 8) | chunk[6]
        part = chunk[:4] if bit == 0 else chunk[4:8]
        return int.from_bytes(part, "big")

    def _compute_ipv4_start(self) -> tuple[int, int | None]:
        if self.ip_version != 6 or self.node_count == 0:
            return 0, None
        node = 0
        for _ in range(96):
            if node >= self.node_count:
                return node, node
            node = self._read_record(node, 0)
        return node, None

    def _decode_size(self, ctrl_size: int, offset: int) -> tuple[int, int]:
        assert self._buf is not None
        if ctrl_size < 29:
            return ctrl_size, offset
        if ctrl_size == 29:
            return 29 + self._buf[offset], offset + 1
        if ctrl_size == 30:
            return 285 + int.from_bytes(self._buf[offset:offset + 2], "big"), offset + 2
        return 65821 + int.from_bytes(self._buf[offset:offset + 3], "big"), offset + 3

    def _decode_value(
        self, offset: int, *, base_offset: int, depth: int = 0
    ) -> tuple[Any, int]:
        assert self._buf is not None
        if depth > _MAX_POINTER_DEPTH:
            raise MMDBError("MMDB 指针嵌套层级过深。")
        if offset < 0 or offset >= self._file_size:
            raise MMDBError(f"MMDB 数据偏移越界：{offset}")

        ctrl = self._buf[offset]
        offset += 1
        dtype = ctrl >> 5

        if dtype == 0:
            dtype = self._buf[offset] + 7
            offset += 1

        if dtype == 1:
            # Pointer offset is relative to the beginning of the active data section.
            ptr_size = (ctrl >> 3) & 0x3
            prefix = ctrl & 0x7
            if ptr_size == 0:
                rel = (prefix << 8) | self._buf[offset]
                offset += 1
            elif ptr_size == 1:
                rel = ((prefix << 16) | int.from_bytes(self._buf[offset:offset + 2], "big")) + 2048
                offset += 2
            elif ptr_size == 2:
                rel = ((prefix << 24) | int.from_bytes(self._buf[offset:offset + 3], "big")) + 526336
                offset += 3
            else:
                rel = int.from_bytes(self._buf[offset:offset + 4], "big")
                offset += 4
            value, _ = self._decode_value(base_offset + rel, base_offset=base_offset, depth=depth + 1)
            return value, offset

        ctrl_size = ctrl & 0x1F
        if dtype == 14:
            return bool(ctrl_size), offset
        if dtype == 13:
            return None, offset

        size, offset = self._decode_size(ctrl_size, offset)

        if dtype == 2:
            end = offset + size
            return bytes(self._buf[offset:end]).decode("utf-8"), end
        if dtype == 3:
            if size != 8:
                raise MMDBError(f"MMDB double 长度无效：{size}")
            end = offset + 8
            return struct.unpack(">d", self._buf[offset:end])[0], end
        if dtype == 4:
            end = offset + size
            return bytes(self._buf[offset:end]), end
        if dtype in (5, 6, 9, 10):
            end = offset + size
            return int.from_bytes(self._buf[offset:end], "big"), end
        if dtype == 8:
            end = offset + size
            return int.from_bytes(self._buf[offset:end], "big", signed=(size == 4)), end
        if dtype == 15:
            if size != 4:
                raise MMDBError(f"MMDB float 长度无效：{size}")
            end = offset + 4
            return struct.unpack(">f", self._buf[offset:end])[0], end
        if dtype == 7:
            result: dict[str, Any] = {}
            for _ in range(size):
                key, offset = self._decode_value(offset, base_offset=base_offset, depth=depth)
                val, offset = self._decode_value(offset, base_offset=base_offset, depth=depth)
                result[str(key)] = val
            return result, offset
        if dtype == 11:
            items: list[Any] = []
            for _ in range(size):
                item, offset = self._decode_value(offset, base_offset=base_offset, depth=depth)
                items.append(item)
            return items, offset
        if dtype == 12:
            # Data cache container type is informational.
            return None, offset

        raise MMDBError(f"未知的 MMDB 数据类型：{dtype}")

    def lookup(self, ip_str: str) -> dict[str, Any] | None:
        """Look up raw GeoIP record for an IPv4 or IPv6 address."""
        addr = ipaddress.ip_address(ip_str.strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped

        with self._lock:
            if self._closed or self._buf is None:
                raise MMDBError("MMDB reader 已关闭。")
            if self.node_count == 0:
                return None

            if isinstance(addr, ipaddress.IPv4Address):
                if self._ipv4_shortcut is not None:
                    record = self._ipv4_shortcut
                else:
                    node = self._ipv4_start_node
                    raw_int = int(addr)
                    record = node
                    for shift in range(31, -1, -1):
                        if node >= self.node_count:
                            record = node
                            break
                        bit = (raw_int >> shift) & 1
                        node = self._read_record(node, bit)
                        record = node
            else:
                if self.ip_version == 4:
                    return None
                node = 0
                raw_int = int(addr)
                record = 0
                for shift in range(127, -1, -1):
                    if node >= self.node_count:
                        record = node
                        break
                    bit = (raw_int >> shift) & 1
                    node = self._read_record(node, bit)
                    record = node

            if record == self.node_count:
                return None
            if record < self.node_count:
                return None

            data_offset = (record - self.node_count) - _DATA_SECTION_SEPARATOR_LEN
            if data_offset < 0:
                raise MMDBError(f"MMDB 记录偏移无效：{record}")
            abs_offset = self._data_section_start + data_offset
            value, _ = self._decode_value(abs_offset, base_offset=self._data_section_start)
            return value if isinstance(value, dict) else None

    def lookup_geo(self, ip_str: str) -> tuple[str | None, str | None]:
        """Extract `(country_iso_code, iana_timezone)` from GeoLite2/GeoIP2 City records."""
        record = self.lookup(ip_str)
        if not record:
            return None, None

        country_obj = record.get("country") or record.get("registered_country") or {}
        country_code = None
        if isinstance(country_obj, dict):
            iso = country_obj.get("iso_code")
            if isinstance(iso, str) and iso.strip():
                country_code = iso.strip().upper()

        timezone_id = None
        location_obj = record.get("location")
        if isinstance(location_obj, dict):
            tz = location_obj.get("time_zone")
            if isinstance(tz, str) and tz.strip():
                timezone_id = tz.strip()

        return country_code, timezone_id


def validate_mmdb_file(path: str | Path) -> dict[str, Any]:
    """Open and verify an MMDB file's metadata, closing its handle immediately."""
    with MMDBReader(path) as reader:
        return {
            "databaseType": reader.database_type,
            "buildEpoch": reader.build_epoch,
            "ipVersion": reader.ip_version,
            "nodeCount": reader.node_count,
        }
