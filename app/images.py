"""PNG 校验与内容指纹。"""
import hashlib
import struct

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ImageError(ValueError):
    """上传图片不合法。"""


def validate_png(data, max_bytes):
    if not data:
        raise ImageError("未收到图片文件。")
    if len(data) > max_bytes:
        raise ImageError(
            f"单张图片限 2 MiB（{2 * 1024 * 1024} 字节），"
            f"实际 {len(data)} 字节。"
        )
    if not data.startswith(PNG_SIGNATURE):
        raise ImageError("只接受 PNG 图片（文件头不是 PNG 签名）。")
    # 首块必须是 IHDR：4 字节长度 + 4 字节类型 + 至少 13 字节数据
    if len(data) < 8 + 4 + 4 + 13:
        raise ImageError("PNG 文件损坏（缺少 IHDR 数据块）。")
    length = struct.unpack(">I", data[8:12])[0]
    chunk_type = data[12:16]
    if chunk_type != b"IHDR" or length < 13:
        raise ImageError("PNG 文件损坏（IHDR 数据块无效）。")
    width, height = struct.unpack(">II", data[16:24])
    if width == 0 or height == 0:
        raise ImageError("PNG 图片尺寸无效（宽高必须大于 0）。")
    # 正常 PNG 含 IEND 块（IEND 类型 + 4 字节 CRC）；
    # PNG 规范允许 IEND 之后存在解码器应忽略的尾随数据
    iend_marker = b"IEND"
    iend_at = data.find(iend_marker)
    if iend_at < 0 or len(data) < iend_at + 8:
        raise ImageError("PNG 文件损坏（缺少 IEND 结束标记）。")
    return True


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()
