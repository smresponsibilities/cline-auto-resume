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
    try {
        $p.Refresh()
        if ($p.HasExited) { continue }
        $ws += [long]$p.WorkingSet64
        if ($p.MainWindowHandle -ne [IntPtr]::Zero) { $windows++ }
    } catch { continue }
}
$groups = @{}
foreach ($p in @(Get-Process -ErrorAction SilentlyContinue)) {
    try {
        $name = [string]$p.ProcessName
        $private = [long]$p.PrivateMemorySize64
        if (-not $groups.ContainsKey($name)) { $groups[$name] = 0L }
        $groups[$name] += $private
    } catch { continue }
}
$top = @($groups.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First 5 | ForEach-Object {
    [pscustomobject]@{ name = [string]$_.Key; private_bytes = [long]$_.Value }
})
[pscustomobject]@{
    top_private = $top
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
    top_private: tuple = ()

    @property
    def free_mib(self):
        return self.free_ram_kib // 1024

    @property
    def chrome_mib(self):
        return self.chrome_working_set_bytes // (1024 * 1024)


def parse_sample(raw):
    data = json.loads(raw)
    fields = set(ResourceSample.__dataclass_fields__) - {"top_private"}
    if not isinstance(data, dict) or not fields.issubset(data) or set(data) - fields - {"top_private"}:
        raise ValueError("Malformed resource sample")
    if any(type(data[k]) is not int or data[k] < 0 for k in fields):
        raise ValueError("Invalid resource counter")
    top = data.get("top_private", [])
    if not isinstance(top, list) or len(top) > 5:
        raise ValueError("Invalid process groups")
    for group in top:
        if (not isinstance(group, dict) or set(group) != {"name", "private_bytes"} or
                not isinstance(group["name"], str) or not group["name"].strip() or
                type(group["private_bytes"]) is not int or group["private_bytes"] < 0):
            raise ValueError("Invalid process group")
    sample = ResourceSample(**{k: data[k] for k in fields}, top_private=tuple((g["name"], g["private_bytes"]) for g in top))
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
            text += (" | sustained low RAM: inspect owned browsers"
                     if sample.chrome_processes > 0 else " | sustained low RAM: check heavy desktop apps")
        return text, low


class ResourceMonitor(threading.Thread):
    """Separate sampler: UIA hangs do not stop telemetry; no mouse or keyboard input."""
    def __init__(self, emit, interval=30, minimum_free_mib=1200, sampler=sample_windows, warning_text=None):
        super().__init__(daemon=True)
        self.emit = emit
        self.interval = max(10, interval)
        self.trend = ResourceTrend(minimum_free_mib)
        self.sampler = sampler
        self.warning_text = warning_text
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
        self.emit("ram_sample", (sample.free_mib if sample is not None else None, low))
        if sample is None:
            details = "Memory breakdown unavailable"
        else:
            percent = 100 * (sample.total_ram_kib - sample.free_ram_kib) / sample.total_ram_kib
            groups = " · ".join(f"{name[:24]} {size // (1024*1024)} MiB" for name, size in sample.top_private)
            details = f"RAM used estimate: {percent:.0f}% | Total: {sample.total_ram_kib//1024} MiB"
            if groups:
                details += "\nTop private committed memory (not physical RAM): " + groups
            runaways = [
                f"{name} {size // (1024*1024)} MiB"
                for name, size in sample.top_private
                if size >= 1536 * 1024 * 1024 and name.lower() in ("windowsterminal", "node", "python", "chrome")
            ]
            if runaways:
                details += "\nHigh private commit (>=1536 MiB): " + ", ".join(runaways)
        self.emit("resource_details", details)
        if low and not self.last_warning:
            warn_msg = self.warning_text
            if not warn_msg:
                if sample is not None and sample.chrome_processes == 0:
                    warn_msg = "Sustained low RAM (0 Chrome processes). Close unused desktop apps if sluggish; watcher continues."
                else:
                    warn_msg = "Sustained low RAM. Inspect JobScraper-owned browser trees; never kill all Chrome."
            self.emit("resource_warning", warn_msg)
        self.last_warning = low

    def run(self):
        while not self.stop_event.is_set():
            self.poll_once()
            if self.stop_event.wait(self.interval):
                break


if __name__ == "__main__":
    print(ResourceTrend().update(sample_windows())[0])
