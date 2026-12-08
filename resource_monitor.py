"""Read-only Windows resource telemetry. Never terminates browser processes."""
import json
import subprocess
import threading
from dataclasses import dataclass

POWERSHELL_SAMPLE = r"""
$ErrorActionPreference = 'Stop'
$os = Get-CimInstance -ClassName Win32_OperatingSystem
$chrome = @(Get-Process -Name chrome -ErrorAction SilentlyContinue)
$ws = 0L
$windows = 0
foreach ($p in $chrome) {
    $p.Refresh()
    if ($p.HasExited) { continue }
    $ws += [long]$p.WorkingSet64
    if ($p.MainWindowHandle -ne [IntPtr]::Zero) { $windows++ }
}
[pscustomobject]@{
    chrome_processes = [int]$chrome.Count
    chrome_window_processes = [int]$windows
    chrome_working_set_bytes = [long]$ws
    free_ram_kib = [long]$os.FreePhysicalMemory
    total_ram_kib = [long]$os.TotalVisibleMemorySize
} | ConvertTo-Json -Compress
"""

@dataclass(frozen=True)
class ResourceSample:
    chrome_processes: int
    chrome_window_processes: int
    chrome_working_set_bytes: int
    free_ram_kib: int
    total_ram_kib: int

    @property
    def free_mib(self):
        return self.free_ram_kib // 1024

    @property
    def chrome_mib(self):
        return self.chrome_working_set_bytes // (1024 * 1024)


def parse_sample(raw):
    data = json.loads(raw)
    fields = ResourceSample.__dataclass_fields__
    if not isinstance(data, dict) or set(data) != set(fields):
        raise ValueError("Malformed resource sample")
    if any(type(data[k]) is not int or data[k] < 0 for k in fields):
        raise ValueError("Invalid resource counter")
    sample = ResourceSample(**data)
    if (not sample.total_ram_kib or sample.free_ram_kib > sample.total_ram_kib
            or sample.chrome_window_processes > sample.chrome_processes
            or (not sample.chrome_processes and sample.chrome_working_set_bytes)):
        raise ValueError("Inconsistent resource sample")
    return sample


def sample_windows():
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", POWERSHELL_SAMPLE],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    return parse_sample(result.stdout.lstrip("\ufeff"))


class ResourceTrend:
    """Two consecutive low-memory readings trigger a warning, never a kill."""
    def __init__(self, minimum_free_mib=1200):
        self.minimum = minimum_free_mib
        self.low_streak = 0
        self.baseline = None

    def update(self, sample):
        if sample is None:
            self.low_streak = 0
            return "Chrome/RAM: sample unavailable (not zero)", False
        if self.baseline is None:
            self.baseline = sample.chrome_processes
        self.low_streak = self.low_streak + 1 if sample.free_mib < self.minimum else 0
        delta = sample.chrome_processes - self.baseline
        low = self.low_streak >= 2
        text = (f"Chrome: {sample.chrome_processes} processes ({delta:+d} since start), "
                f"{sample.chrome_window_processes} with main windows; "
                f"working set sum {sample.chrome_mib} MiB; "
                f"free RAM {sample.free_mib} MiB")
        if low:
            text += " | sustained low RAM: inspect owned browsers"
        return text, low


class ResourceMonitor(threading.Thread):
    """Separate sampler: UIA hangs do not stop telemetry; no mouse or keyboard input."""
    def __init__(self, emit, interval=30, minimum_free_mib=1200, sampler=sample_windows):
        super().__init__(daemon=True)
        self.emit = emit
        self.interval = max(10, interval)
        self.trend = ResourceTrend(minimum_free_mib)
        self.sampler = sampler
        self.stop_event = threading.Event()
        self.last_warning = False

    def shutdown(self):
        self.stop_event.set()

    def poll_once(self):
        try:
            sample = self.sampler()
        except (OSError, ValueError, subprocess.SubprocessError):
            sample = None
        text, low = self.trend.update(sample)
        if self.stop_event.is_set():
            return
        self.emit("resources", (text, low))
        if low and not self.last_warning:
            self.emit("resource_warning", "Sustained low RAM. Inspect JobScraper-owned browser trees; never kill all Chrome.")
        self.last_warning = low

    def run(self):
        while not self.stop_event.is_set():
            self.poll_once()
            if self.stop_event.wait(self.interval):
                break


if __name__ == "__main__":
    print(ResourceTrend().update(sample_windows())[0])
