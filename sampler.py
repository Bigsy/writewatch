"""Read macOS logical writes through libproc. Paths never leave this module."""
import collections
import ctypes as c
import os

MB = 1_000_000
MINUTES = 30
ACTIVE = 20
MIN_BYTES = 500 * MB
ACTIVE_BYTES = 5 * MB
COOLDOWN = 3600


class Processes:
    def __init__(self):
        self.lib = c.CDLL('/usr/lib/libproc.dylib')
        self.previous = {}

    def sample(self):
        count = self.lib.proc_listallpids(None, 0)
        if count <= 0:
            raise SystemExit("Cannot enumerate processes. Run in a normal macOS Terminal.")
        pids = (c.c_int * (count + 256))()
        n = self.lib.proc_listallpids(pids, c.sizeof(pids))
        current, changes = {}, collections.Counter()
        for pid in pids[:max(n, 0)]:
            # Darwin rusage_info_v2: UUID + 18 uint64 fields. Start time
            # distinguishes a reused PID. Ignore pre-existing lifetime totals.
            stats = (c.c_uint64 * 20)()
            if self.lib.proc_pid_rusage(pid, 2, c.byref(stats)):
                continue
            key = (pid, stats[10])
            previous = self.previous.get(key)
            if previous is None:
                path = c.create_string_buffer(4096)
                if self.lib.proc_pidpath(pid, path, len(path)) <= 0:
                    continue
                binary = path.value.decode('utf-8', errors='replace')
                bundle, sep, _ = binary.partition('.app/')
                app = os.path.basename(bundle if sep else binary)
                label = (app, os.path.basename(binary))
            else:
                old, label = previous
                if stats[19] > old:
                    changes[label] += stats[19] - old
            current[key] = (stats[19], label)
        if not current:
            raise SystemExit('No readable process counters.')
        self.previous = current
        return changes
