"""Streaming libarchive reader for RAR/RAR5 and TAR.

Only reviewed native formats/filters are enabled. No archive extraction API
writes to disk; caller validates every name, size, type and byte count.
"""
import ctypes as C
import ctypes.util
import stat


class ArchiveError(ValueError):
    pass


class Archive:
    def __init__(self, path):
        self.path = path
        self.handle = None
        self.lib = None
        self.entry = C.c_void_p()
        self.format = None

    def _fn(self, name, args, result=C.c_int):
        fn = getattr(self.lib, name)
        fn.argtypes = args
        fn.restype = result
        return fn

    def _ok(self, result):
        # Fail closed on ARCHIVE_WARN as well: a warning can mean bad CRC,
        # truncated archive or unsupported native codec.
        if result != 0:
            raise ArchiveError("archive_read_failed")

    def __enter__(self):
        name = ctypes.util.find_library("archive")
        if not name:
            raise ArchiveError("libarchive_unavailable")
        try:
            self.lib = C.CDLL(name)
            self.handle = self._fn("archive_read_new", [], C.c_void_p)()
            if not self.handle:
                raise ArchiveError("archive_read_failed")
            ptr = C.c_void_p
            self.free = self._fn("archive_read_free", [ptr])
            # No program filters, external helpers or automatic format detection
            # outside this reviewed list. RAR uses the native RAR/RAR5 readers.
            for name in ("archive_read_support_filter_none",
                         "archive_read_support_format_rar",
                         "archive_read_support_format_rar5",
                         "archive_read_support_format_tar"):
                self._ok(self._fn(name, [ptr])(self.handle))
            import os
            self._ok(self._fn("archive_read_open_filename",
                              [ptr, C.c_char_p, C.c_size_t])(
                                  self.handle, os.fsencode(self.path), 10240))
            self.next = self._fn("archive_read_next_header", [ptr, C.POINTER(ptr)])
            self.read_data = self._fn("archive_read_data", [ptr, ptr, C.c_size_t], C.c_ssize_t)
            self.pathname = self._fn("archive_entry_pathname_utf8", [ptr], C.c_char_p)
            self.filetype = self._fn("archive_entry_filetype", [ptr], C.c_uint)
            self.size = self._fn("archive_entry_size", [ptr], C.c_int64)
            self.size_set = self._fn("archive_entry_size_is_set", [ptr])
            self.hardlink = self._fn("archive_entry_hardlink", [ptr], C.c_char_p)
            self.symlink = self._fn("archive_entry_symlink", [ptr], C.c_char_p)
            self.format_name = self._fn("archive_format_name", [ptr], C.c_char_p)
            return self
        except (OSError, AttributeError) as exc:
            self.__exit__(None, None, None)
            raise ArchiveError("libarchive_unavailable") from exc
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.handle and hasattr(self, "free"):
            self.free(self.handle)
            self.handle = None

    def entries(self):
        while True:
            result = self.next(self.handle, C.byref(self.entry))
            if result == 1:  # ARCHIVE_EOF
                return
            self._ok(result)
            self.format = self.format_name(self.handle)
            entry = self.entry
            raw = self.pathname(entry)
            if not raw or self.hardlink(entry) or self.symlink(entry):
                raise ArchiveError("unsafe_archive_entry")
            try:
                name = raw.decode("utf-8", "strict")
            except UnicodeError:
                raise ArchiveError("unsafe_archive_entry") from None
            kind = self.filetype(entry)
            if kind not in (stat.S_IFREG, stat.S_IFDIR):
                raise ArchiveError("unsafe_archive_entry")
            is_dir = kind == stat.S_IFDIR
            size = self.size(entry)
            if not is_dir and (not self.size_set(entry) or size < 0):
                raise ArchiveError("archive_length_required")
            yield name, is_dir, size

    def chunks(self, chunk_size):
        buf = C.create_string_buffer(chunk_size)
        while True:
            count = self.read_data(self.handle, buf, chunk_size)
            if count == 0:
                return
            if count < 0 or count > chunk_size:
                raise ArchiveError("archive_read_failed")
            yield buf.raw[:count]
