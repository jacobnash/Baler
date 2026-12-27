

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


def test_a_worker_that_ends_after_its_pipe_closes_is_still_said_to_have_hit_its_cpu_limit(monkeypatch):
    """The kernel closes a dying worker's pipe before the process can be reaped, so the console read the end of
    the pipe, found no exit status yet and said "exit None" (#601). Here the gap is half a second."""
    import subprocess
    from types import SimpleNamespace

    from baler.single import script

    monkeypatch.setattr(script, "WARM_WORKERS", 0)
    console = script.Console(SimpleNamespace(data=None))
    monkeypatch.setattr(console, "functions", dict)
    w = script.Worker.__new__(script.Worker)
    w.sandboxed, w.sandbox, w.home = False, None, None
    w.proc = subprocess.Popen(["sh", "-c", "exec >&-; sleep 0.5; kill -XCPU $$"], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, start_new_session=True)
    monkeypatch.setattr(console, "_worker", lambda sandboxed=True: w)
    res = console.run("1", None, sandboxed=False)
    assert res["error"] == "the script's process ended (CPU time limit); memory or CPU limit?"
