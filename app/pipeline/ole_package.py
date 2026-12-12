"""PDF 原件的 OLE Package 封装（MS-CFB / MS-OLEDS），不调用 Office 或转图片。

规范：https://learn.microsoft.com/en-us/openspecs/windows_protocols/ms-cfb/
内部落地文件名使用 ASCII；原始中文名保存在工作表及对象说明中。
"""
from io import BytesIO
import math
import struct
import uuid

import olefile

FREE, END, FAT, DIF = 0xFFFFFFFF, 0xFFFFFFFE, 0xFFFFFFFD, 0xFFFFFFFC
PACKAGE_CLSID = uuid.UUID('0003000c-0000-0000-c000-000000000046').bytes_le


def _u32(*values):
    return struct.pack('<' + 'I' * len(values), *values)


def _lp(text):
    data = text.encode('ascii') + b'\0'
    return _u32(len(data)) + data


def _directory(name, kind, start, size, left=FREE, right=FREE, child=FREE):
    encoded = (name + '\0').encode('utf-16le')
    return (encoded.ljust(64, b'\0') + struct.pack('<HBBIII', len(encoded), kind, 1, left, right, child)
            + (PACKAGE_CLSID if kind == 5 else bytes(16)) + _u32(0)
            + struct.pack('<QQIQ', 0, 0, start, size))


def _compound(streams):
    # 三个流的目录树：\1CompObj 为黑色根，短名 \1Ole 在左，长名 \1Ole10Native 在右。
    sectors = [bytes(512)]  # 目录占第 0 扇区。
    chains = []

    def allocate(data):
        start = len(sectors)
        count = math.ceil(len(data) / 512)
        sectors.extend(data[i * 512:(i + 1) * 512].ljust(512, b'\0') for i in range(count))
        chains.append((start, count))
        return start

    mini, mini_fat, locations = bytearray(), [], {}
    for name, data in streams:
        if len(data) < 4096:
            first = len(mini_fat)
            count = math.ceil(len(data) / 64)
            mini.extend(data.ljust(count * 64, b'\0'))
            mini_fat.extend(first + i + 1 if i + 1 < count else END for i in range(count))
            locations[name] = (first, len(data))
        else:
            locations[name] = (allocate(data), len(data))
    mini_start = allocate(bytes(mini)) if mini else END
    mini_fat_count = math.ceil(len(mini_fat) / 128)
    mini_fat_start = allocate(_u32(*(mini_fat + [FREE] * (mini_fat_count * 128 - len(mini_fat))))) if mini_fat else END
    sectors[0] = (_directory('Root Entry', 5, mini_start, len(mini), child=2)
                  + _directory('\1Ole', 2, *locations['\1Ole'])
                  + _directory('\1CompObj', 2, *locations['\1CompObj'], left=1, right=3)
                  + _directory('\1Ole10Native', 2, *locations['\1Ole10Native']))
    body_count = len(sectors)
    fat_count, dif_count = 1, 0
    while True:
        next_fat = math.ceil((body_count + fat_count + dif_count) / 128)
        next_dif = math.ceil(max(0, next_fat - 109) / 127)
        if (next_fat, next_dif) == (fat_count, dif_count):
            break
        fat_count, dif_count = next_fat, next_dif
    fat_ids = list(range(body_count, body_count + fat_count))
    dif_ids = list(range(body_count + fat_count, body_count + fat_count + dif_count))
    fat = [FREE] * (fat_count * 128)
    fat[0] = END
    for first, count in chains:
        for i in range(count):
            fat[first + i] = first + i + 1 if i + 1 < count else END
    for index in fat_ids:
        fat[index] = FAT
    for index in dif_ids:
        fat[index] = DIF
    sectors.extend(_u32(*fat[i * 128:(i + 1) * 128]) for i in range(fat_count))
    for i in range(dif_count):
        entries = fat_ids[109 + i * 127:109 + (i + 1) * 127]
        sectors.append(_u32(*(entries + [FREE] * (127 - len(entries))),
                            dif_ids[i + 1] if i + 1 < dif_count else END))
    header = (bytes.fromhex('d0cf11e0a1b11ae1') + bytes(16)
              + struct.pack('<HHHHH', 0x3E, 3, 0xFFFE, 9, 6) + bytes(6)
              + _u32(0, fat_count, 0, 0, 4096, mini_fat_start, mini_fat_count,
                     dif_ids[0] if dif_ids else END, dif_count)
              + _u32(*(fat_ids[:109] + [FREE] * (109 - min(109, fat_count)))))
    return header + b''.join(sectors)


def unpack_pdf(blob, *, allow_legacy=False):
    """读取 Package 原件。旧版错误格式仅允许修复工具显式读取。"""
    with olefile.OleFileIO(BytesIO(blob), raise_defects=olefile.DEFECT_INCORRECT) as storage:
        data = storage.openstream('\1Ole10Native').read()
    if len(data) < 6 or struct.unpack_from('<I', data)[0] != len(data) - 4:
        raise ValueError('PDF 对象的原件数据长度错误')
    if struct.unpack_from('<H', data, 4)[0] != 2:
        raise ValueError('不是受支持的 Package 原件格式')
    pos = 6
    label_end = data.index(b'\0', pos)
    filename = data[pos:label_end].decode('ascii')
    pos = data.index(b'\0', label_end + 1) + 1
    if pos + 8 > len(data):
        raise ValueError('PDF 对象的路径元数据不完整')
    flags, kind, command_length = struct.unpack_from('<HHI', data, pos)
    pos += 8
    if command_length == 0 and flags == kind == 0 and allow_legacy:
        # 1d3023a 中遗漏长度的错误格式，Mac WPS 能容错读取，Windows 无法激活。
        pos = data.index(b'\0', pos) + 1
    else:
        if command_length < 1 or command_length > len(data) - pos or data[pos + command_length - 1] != 0:
            raise ValueError('PDF 对象的路径长度无效，Windows 无法读取')
        pos += command_length
    if pos + 4 > len(data):
        raise ValueError('PDF 对象缺少原件长度')
    size = struct.unpack_from('<I', data, pos)[0]
    pos += 4
    payload = data[pos:pos + size]
    trailer = data[pos + size:]
    if len(payload) != size or trailer not in (b'', b'\0\0'):
        raise ValueError('PDF 对象的原件不完整')
    if b'%PDF-' not in payload[:1024]:
        raise ValueError('PDF 对象不是有效的 PDF 原件')
    return filename, payload


def extract_pdf(blob):
    """严格按 Package 的长度字段提取，不能依赖 PDF 文件头扫描容错。"""
    return unpack_pdf(blob)[1]


def pack_pdf(payload, filename):
    if b'%PDF-' not in payload[:1024]:
        raise ValueError('PDF 文件头无效，不能作为 PDF 原件入表')
    if not filename.isascii() or not filename.lower().endswith('.pdf') or any(c in filename for c in '\\/:\0'):
        raise ValueError('OLE 内部文件名必须是安全的 ASCII PDF 文件名')
    name = filename.encode('ascii') + b'\0'
    path = b'C:\\Embedded\\' + name
    # 路径前是两个 WORD 标记和一个 DWORD 字节长度（含末尾 NUL）。
    # 不能用八个零占位：Windows 会把路径的前四字节误认为原件长度。
    native = (struct.pack('<H', 2) + name + path + struct.pack('<HHI', 0, 3, len(path))
              + path + _u32(len(payload)) + payload + b'\0\0')
    comp = (bytes.fromhex('0100feff030a0000ffffffff') + PACKAGE_CLSID + _lp('Package')
            + _u32(0) + _lp('Package') + _u32(0x71B239F4, 0, 0, 0))
    result = _compound([('\1Ole', _u32(0x02000001, 0, 0, 0, 0)),
                        ('\1CompObj', comp), ('\1Ole10Native', _u32(len(native)) + native)])
    if extract_pdf(result) != payload:
        raise ValueError('PDF 原件嵌入校验失败')
    return result
