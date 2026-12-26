

def test_the_watchdog_reads_memory_without_proc(monkeypatch):
    """macOS and Windows have no /proc: the console's RSS watchdog reads psutil
    there instead of 0 (which would never fire)."""
    import builtins
    import os

    from baler.single import script

    real_open = builtins.open

    def no_proc(path, *a, **kw):
        if str(path).startswith("/proc/") and str(path).endswith("/status"):  # what script reads; psutil reads statm
            raise FileNotFoundError(path)
        return real_open(path, *a, **kw)

    monkeypatch.setattr(builtins, "open", no_proc)
    assert script._rss_mb(os.getpid()) > 10
