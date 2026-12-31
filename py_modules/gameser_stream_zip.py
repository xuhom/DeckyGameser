"""Forward-only extraction of *byte-split* ZIPs with known local sizes.

Only members whose data, size and CRC have been verified can advance the
retirement watermark. The caller must not publish files until the central
directory and end records are verified, and must be able to refetch retired
volumes when restarting or falling back to the seekable reader.
"""

import contextlib
import os
import stat
import struct
import zlib


class Unsupported(ValueError):
    """This archive needs the seekable ZIP reader instead."""


_LIMIT = 16 * 1024 * 1024
_LOCAL = b'PK\x03\x04'
_CENTRAL = b'PK\x01\x02'
_END64 = b'PK\x06\x06'
_END = b'PK\x05\x06'
_BAD = 'Invalid or incomplete split ZIP archive'


class _Stream:
    def __init__(self, provider, count, check):
        self.provider = provider
        self.count = count
        self.check = check
        self.index = -1
        self.committed = -1
        self.position = 0
        self.file = None
        self.peeked = b''

    def read(self, length):
        data = bytearray()
        while len(data) < length:
            self.check()
            if self.file is None:
                self.index += 1
                if self.index >= self.count:
                    raise ValueError(_BAD)
                self.file = self.provider(self.index)
                self.peeked = self.file.read(1)
                if not self.peeked:
                    raise ValueError(_BAD)
            if self.peeked:
                data += self.peeked
                self.peeked = b''
            if len(data) == length:
                break
            piece = self.file.read(length - len(data))
            if not piece:
                self.file = None
            data += piece
        self.position += length
        return bytes(data)

    def unpack(self, fmt):
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))

    def commit(self, *, final=False):
        # Look ahead on the *current* file, never demand the next volume just
        # to detect EOF. This also works for non-seekable volume streams.
        self.check()
        if self.file is not None and not self.peeked:
            self.peeked = self.file.read(1)
            if not self.peeked:
                self.file = None
        last = self.index - int(self.file is not None)
        if final and last != self.count - 1:
            raise ValueError(_BAD)
        if last > self.committed:
            self.provider.commit(last)
            self.committed = last


class _Member:
    def __init__(self, stream, method, packed, size, crc):
        self.stream = stream
        self.packed = packed
        self.remaining = size
        self.expected = crc
        self.crc = 0
        self.decoder = zlib.decompressobj(-15) if method == 8 else None

    def read(self, size):
        while True:
            self.stream.check()
            if self.decoder is None:
                data = self.stream.read(min(size, self.packed))
                self.packed -= len(data)
            elif self.decoder.eof:
                if self.decoder.unused_data or self.packed:
                    raise ValueError(_BAD)
                data = b''
            else:
                piece = self.decoder.unconsumed_tail
                if not piece and self.packed:
                    piece = self.stream.read(min(65536, self.packed))
                    self.packed -= len(piece)
                try:
                    data = self.decoder.decompress(piece, size)
                except zlib.error:
                    raise ValueError(_BAD) from None
                if not data and not self.decoder.eof:
                    if not piece:
                        raise ValueError(_BAD)
                    continue
                if self.decoder.unused_data or (self.decoder.eof and self.packed):
                    raise ValueError(_BAD)
            self.remaining -= len(data)
            self.crc = zlib.crc32(data, self.crc)
            if self.remaining < 0 or (not data and (self.remaining or self.expected != self.crc)):
                raise ValueError(_BAD)
            return data


def _sizes(extra, *fields):
    """Resolve ZIP64 sentinel values in the ZIP-specified order."""
    zip64 = None
    at = 0
    while at < len(extra):
        if len(extra) - at < 4:
            raise ValueError(_BAD)
        tag, length = struct.unpack_from('<HH', extra, at)
        at += 4
        if at + length > len(extra):
            raise ValueError(_BAD)
        if tag == 1:
            if zip64 is not None:
                raise ValueError(_BAD)
            zip64 = extra[at:at + length]
        at += length
    result = []
    for field in fields:
        if field == 0xffffffff:
            if not zip64 or len(zip64) < 8:
                raise ValueError(_BAD)
            field, = struct.unpack_from('<Q', zip64)
            zip64 = zip64[8:]
        result.append(field)
    return result


def _restore_exec(root, name):
    # The writer already validated these names, but never follow a replaced
    # directory or file when applying a late executable bit from the index.
    parts = name.removeprefix('./').split('/')
    if not parts or any(part in ('', '.', '..') for part in parts):
        raise ValueError(_BAD)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    with contextlib.ExitStack() as stack:
        fd = os.open(root, flags)
        stack.callback(os.close, fd)
        for part in parts[:-1]:
            fd = os.open(part, flags, dir_fd=fd)
            stack.callback(os.close, fd)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(_BAD)
        os.fchmod(fd, 0o755)


def _index(stream, signature, records, writer):
    start = stream.position - 4
    expected = len(records)
    executable = []
    while signature == _CENTRAL:
        fields = stream.unpack('<6H3I5H2I')
        _, _, flags, method, _, _, crc, packed, size, n, e, c, disk, _, attrs, offset = fields
        if disk or stream.position - start + n + e + c > _LIMIT:
            raise ValueError(_BAD)
        raw = stream.read(n)
        size, packed, offset = _sizes(stream.read(e), size, packed, offset)
        stream.read(c)
        record = records.pop(offset, None)
        if record is None or record[:-1] != (raw, flags, method, crc, packed, size):
            raise ValueError(_BAD)
        directory = raw.endswith(b'/')
        mode = attrs >> 16
        if stat.S_IFMT(mode) not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
            raise ValueError('Archive may contain only regular files and directories')
        if not directory and mode & 0o111:
            executable.append(record[-1])
        signature = stream.read(4)
    length = stream.position - 4 - start
    if records or not writer.files:
        raise ValueError(_BAD)
    extended = signature == _END64
    if extended:
        location = stream.position - 4
        record_size, _, _, disk, base, local, count, size, offset = stream.unpack('<QHHIIQQQQ')
        if (record_size, disk, base, local, count, size, offset) != (44, 0, 0, expected, expected, length, start):
            raise ValueError(_BAD)
        if stream.unpack('<4sIQI') != (b'PK\x06\x07', 0, location, 1):
            raise ValueError(_BAD)
        signature = stream.read(4)
    if signature != _END:
        raise ValueError(_BAD)
    disk, base, local, count, size, offset, comment = stream.unpack('<4H2IH')
    if disk or base:
        raise ValueError(_BAD)
    for value, wanted, sentinel in ((local, expected, 65535), (count, expected, 65535),
                                    (size, length, 0xffffffff), (offset, start, 0xffffffff)):
        if value != wanted and not (extended and value == sentinel):
            raise ValueError(_BAD)
    stream.read(comment)
    for name in executable:
        writer.check()
        _restore_exec(writer.root, name)
    stream.commit(final=True)


def extract_zip(open_volume, count, writer):
    """Read each zero-based volume once. open_volume owns/retains its handles."""
    stream = _Stream(open_volume, count, writer.check)
    records = {}
    metadata = 0
    signature = stream.read(4)
    while signature == _LOCAL:
        offset = stream.position - 4
        _, flags, method, _, _, crc, packed, size, n, e = stream.unpack('<5H3I2H')
        if flags & ~0x806 or method not in (0, 8):
            raise Unsupported('ZIP encryption, data descriptor or unsupported method requires seekable extraction')
        metadata += 30 + n + e
        if metadata > _LIMIT or len(records) >= writer.max_members:
            raise ValueError(_BAD)
        raw = stream.read(n)
        name = raw.decode('utf-8' if flags & 0x800 else 'cp437')
        size, packed = _sizes(stream.read(e), size, packed)
        if not raw or (not method and size != packed):
            raise ValueError(_BAD)
        records[offset] = raw, flags, method, crc, packed, size, name
        member = _Member(stream, method, packed, size, crc)
        directory = name.endswith('/')
        writer.member(name, directory, size, 0, lambda: contextlib.nullcontext(member))
        if directory and member.read(1):
            raise ValueError(_BAD)
        stream.commit()
        signature = stream.read(4)
    _index(stream, signature, records, writer)
