"""Durable storage for the Dispatch service (stage 4).

Layout under the data directory:

    CURRENT                 name of the live epoch directory (replaced atomically)
    epoch-<id>/base.json    state at the start of the epoch (a reset or an import):
                            {"seed", "engine" (engine state or null), "idem" (records)}
    epoch-<id>/journal.log  one JSON line per completed mutating request, appended
                            and fdatasync'ed before the response is sent
    epoch-<id>/snap.json    {"seq": N, "engine": state after journal entry N},
                            written in the background, replaced atomically

A reset or an import starts a new epoch; nothing of the old epoch is read again
once CURRENT names the new one. Recovery = base + latest snapshot + replay of the
journal entries after the snapshot (see App._rebuild in server.py).
"""

import json
import os
import shutil
import threading
import uuid

_SYNC = getattr(os, "fdatasync", os.fsync)


def _fsync_dir(path):
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_file(path, data):
    """Write bytes to path atomically and durably (temp file + rename)."""
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(os.path.dirname(path))


class Store:
    def __init__(self, root):
        self.root = root
        os.makedirs(root, exist_ok=True)
        self.epoch_dir = None
        self.journal_fd = None
        self.seq = 0
        self._snap_guard = threading.Lock()
        self._snap_busy = False

    # ------------------------------------------------------------ load ----

    def load(self):
        """Return (base, snapshot, entries) of the live epoch, or None when
        nothing was ever persisted. Truncates a torn journal tail."""
        current = os.path.join(self.root, "CURRENT")
        try:
            with open(current, "r", encoding="ascii") as f:
                name = f.read().strip()
        except FileNotFoundError:
            return None
        epoch_dir = os.path.join(self.root, name)
        with open(os.path.join(epoch_dir, "base.json"), "rb") as f:
            base = json.loads(f.read())
        snap = None
        snap_path = os.path.join(epoch_dir, "snap.json")
        if os.path.exists(snap_path):
            try:
                with open(snap_path, "rb") as f:
                    snap = json.loads(f.read())
            except (OSError, ValueError):
                snap = None
        entries = self._read_journal(os.path.join(epoch_dir, "journal.log"))
        if snap is not None and snap.get("seq", 0) > len(entries):
            snap = None  # never newer than the journal; ignore if it claims so
        self._open_epoch(epoch_dir, len(entries))
        self._remove_other_epochs(name)
        return base, snap, entries

    def _read_journal(self, path):
        entries = []
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return entries
        good = 0
        pos = 0
        while True:
            nl = data.find(b"\n", pos)
            if nl < 0:
                break  # no newline: torn tail (or end)
            try:
                entry = json.loads(data[pos:nl])
            except ValueError:
                break
            if type(entry) is not dict or entry.get("s") != len(entries) + 1:
                break
            entries.append(entry)
            pos = nl + 1
            good = pos
        if good != len(data):
            # The tail was never acknowledged (the process died mid-write).
            with open(path, "r+b") as f:
                f.truncate(good)
                f.flush()
                os.fsync(f.fileno())
        return entries

    def _open_epoch(self, epoch_dir, seq):
        if self.journal_fd is not None:
            os.close(self.journal_fd)
        self.epoch_dir = epoch_dir
        self.journal_fd = os.open(os.path.join(epoch_dir, "journal.log"),
                                  os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        self.seq = seq

    def _remove_other_epochs(self, keep):
        try:
            names = sorted(os.listdir(self.root))
        except OSError:
            return
        for name in names:
            if name.startswith("epoch-") and name != keep:
                shutil.rmtree(os.path.join(self.root, name), ignore_errors=True)

    # ---------------------------------------------------------- epochs ----

    def begin_epoch(self, base_bytes):
        """Durably start a new epoch from base_bytes (a reset or an import).
        Until CURRENT is replaced the previous epoch stays the live one."""
        name = "epoch-" + uuid.uuid4().hex
        epoch_dir = os.path.join(self.root, name)
        os.makedirs(epoch_dir)
        _write_file(os.path.join(epoch_dir, "base.json"), base_bytes)
        fd = os.open(os.path.join(epoch_dir, "journal.log"),
                     os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        os.fsync(fd)
        os.close(fd)
        _fsync_dir(epoch_dir)
        _write_file(os.path.join(self.root, "CURRENT"), name.encode("ascii"))
        self._open_epoch(epoch_dir, 0)
        self._remove_other_epochs(name)

    # --------------------------------------------------------- journal ----

    def append(self, line_bytes):
        """Append one journal line (already carrying seq = self.seq + 1) and
        make it durable before returning."""
        view = memoryview(line_bytes)
        while view:
            n = os.write(self.journal_fd, view)
            view = view[n:]
        _SYNC(self.journal_fd)
        self.seq += 1

    # -------------------------------------------------------- snapshot ----

    def snapshot_async(self, seq, state_text):
        """Write a snapshot of the engine after journal entry seq in a
        background thread. Skipped when one is already being written."""
        with self._snap_guard:
            if self._snap_busy:
                return False
            self._snap_busy = True
        epoch_dir = self.epoch_dir
        data = ('{"seq":%d,"engine":' % seq).encode("ascii") + state_text + b"}"
        t = threading.Thread(target=self._write_snapshot, args=(epoch_dir, data),
                             name="snapshot", daemon=True)
        t.start()
        return True

    def snapshot_sync(self, seq, state_text):
        data = ('{"seq":%d,"engine":' % seq).encode("ascii") + state_text + b"}"
        _write_file(os.path.join(self.epoch_dir, "snap.json"), data)

    def _write_snapshot(self, epoch_dir, data):
        try:
            _write_file(os.path.join(epoch_dir, "snap.json"), data)
        except OSError:
            pass  # the epoch was replaced meanwhile; the journal still holds everything
        finally:
            with self._snap_guard:
                self._snap_busy = False

    def wait_snapshot(self, timeout=10.0):
        """Test helper: wait until no snapshot is being written."""
        import time
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._snap_guard:
                if not self._snap_busy:
                    return True
            time.sleep(0.01)
        return False
