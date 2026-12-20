"""Cgroup-aware host and container spec detection.

Reads CPU, RAM, and disk from procfs, sysfs, and the model volume. Docker
cgroup v1 and v2 limits are applied when they are tighter than the host
figures in /proc/meminfo or os.cpu_count(). Nothing here downloads a model
or changes llama-server.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

GiB = 1024 ** 3
MiB = 1024 ** 2

# cgroup v1 reports "unlimited" as a huge page-aligned integer near 2^63.
_CGROUP_V1_UNLIMITED = 1 << 62

SIMD_FLAGS = (
    "sse4_2",
    "avx",
    "avx2",
    "avx512f",
    "fma",
    "f16c",
)


@dataclass(frozen=True)
class DiskVolume:
    path: str
    total: int
    free: int
    present: bool


@dataclass(frozen=True)
class HostSpecs:
    cpu_model: str
    cpu_logical: int
    cpu_usable: float
    cpu_quota_cores: Optional[float]
    cpu_quota_us: Optional[int]
    cpu_period_us: Optional[int]
    cpuset_cpus: Optional[str]
    cpuset_count: Optional[int]
    simd_flags: Tuple[str, ...]
    host_mem_total: int
    host_mem_available: int
    cgroup_version: Optional[str]
    cgroup_mem_limit: Optional[int]
    cgroup_mem_current: Optional[int]
    mem_total: int
    mem_available: int
    app_disk: DiskVolume
    model_disk: DiskVolume
    model_dir: str


def fmt_bytes(n: int) -> str:
    n = max(0, int(n))
    gib = n / GiB
    if gib >= 10:
        return f"{gib:.1f} GiB"
    if gib >= 0.1:
        return f"{gib:.2f} GiB"
    return f"{n / MiB:.0f} MiB"


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None


def _read_int(path: Path) -> Optional[int]:
    text = _read_text(path)
    if text is None:
        return None
    raw = text.strip()
    if not raw or raw == "max":
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def read_cpu_model(proc_root: Path) -> str:
    text = _read_text(proc_root / "cpuinfo")
    if not text:
        return "unknown"
    for line in text.splitlines():
        lowered = line.lower()
        if lowered.startswith("model name") or lowered.startswith("cpu model"):
            value = line.split(":", 1)[1].strip()
            if value:
                return value
        if lowered.startswith("hardware") or lowered.startswith("cpu architecture"):
            value = line.split(":", 1)[1].strip()
            if value:
                return value
    return "unknown"


def read_cpu_logical(proc_root: Path) -> int:
    text = _read_text(proc_root / "cpuinfo") or ""
    count = sum(1 for line in text.splitlines() if line.lower().startswith("processor"))
    if count:
        return count
    return os.cpu_count() or 1


def read_simd_flags(proc_root: Path) -> Tuple[str, ...]:
    text = _read_text(proc_root / "cpuinfo") or ""
    flags: set[str] = set()
    for line in text.splitlines():
        lowered = line.lower()
        if lowered.startswith("flags") or lowered.startswith("features"):
            parts = line.split(":", 1)
            if len(parts) == 2:
                flags.update(parts[1].split())
    found = [name for name in SIMD_FLAGS if name in flags]
    return tuple(found)


def read_meminfo(proc_root: Path) -> Tuple[int, int]:
    total = available = 0
    text = _read_text(proc_root / "meminfo") or ""
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0] == "MemTotal:":
            total = int(parts[1]) * 1024
        elif parts[0] == "MemAvailable:":
            available = int(parts[1]) * 1024
    if available <= 0:
        available = total
    return total, available


def parse_cpuset(raw: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    if raw is None:
        return None, None
    text = raw.strip()
    if not text:
        return None, None
    count = 0
    for chunk in text.split(","):
        piece = chunk.strip()
        if not piece:
            continue
        if "-" in piece:
            start_s, end_s = piece.split("-", 1)
            try:
                start = int(start_s)
                end = int(end_s)
            except ValueError:
                continue
            if end >= start:
                count += end - start + 1
        else:
            try:
                int(piece)
            except ValueError:
                continue
            count += 1
    if count <= 0:
        return text, None
    return text, count


def _cgroup_relpaths(proc_root: Path) -> Tuple[Optional[str], dict]:
    """Return (v2 relative path or None, v1 controller -> relative path)."""
    text = _read_text(proc_root / "self" / "cgroup") or ""
    v2 = None
    v1: dict = {}
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        _hid, controllers, rel = parts
        if controllers == "":
            v2 = rel or "/"
            continue
        for name in controllers.split(","):
            if name:
                v1[name] = rel or "/"
    return v2, v1


def _walk_cgroup_dirs(root: Path, rel: str) -> List[Path]:
    rel_path = (rel or "/").lstrip("/")
    current = (root / rel_path) if rel_path else root
    dirs: List[Path] = []
    seen = set()
    root_resolved = root
    try:
        root_resolved = root.resolve()
    except OSError:
        pass
    while True:
        key = str(current)
        if key in seen:
            break
        seen.add(key)
        dirs.append(current)
        try:
            resolved = current.resolve()
        except OSError:
            resolved = current
        if resolved == root_resolved or current == root:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return dirs


def _v1_limit(value: Optional[int], host_total: int) -> Optional[int]:
    if value is None or value <= 0:
        return None
    if value >= _CGROUP_V1_UNLIMITED:
        return None
    if host_total > 0 and value >= host_total * 2:
        return None
    return value


def _tightest(values: Iterable[Optional[int]]) -> Optional[int]:
    found = [value for value in values if value is not None and value > 0]
    if not found:
        return None
    return min(found)


def _cpu_quota_from_v2(raw: Optional[str]) -> Tuple[Optional[int], Optional[int], Optional[float]]:
    if not raw:
        return None, None, None
    parts = raw.split()
    if len(parts) != 2:
        return None, None, None
    quota_s, period_s = parts
    try:
        period = int(period_s)
    except ValueError:
        return None, None, None
    if period <= 0:
        return None, None, None
    if quota_s == "max":
        return None, period, None
    try:
        quota = int(quota_s)
    except ValueError:
        return None, period, None
    if quota <= 0:
        return quota, period, None
    return quota, period, quota / period


def detect_cgroup_memory(
    proc_root: Path,
    cgroup_root: Path,
    host_total: int,
) -> Tuple[Optional[str], Optional[int], Optional[int]]:
    v2, v1 = _cgroup_relpaths(proc_root)
    if v2 is not None and (cgroup_root / "cgroup.controllers").exists():
        limits = []
        currents = []
        for directory in _walk_cgroup_dirs(cgroup_root, v2):
            limits.append(_read_int(directory / "memory.max"))
            current = _read_int(directory / "memory.current")
            if current is not None:
                currents.append(current)
        limit = _tightest(limits)
        current = currents[0] if currents else None
        return "v2", limit, current

    memory_rel = v1.get("memory")
    if memory_rel is None:
        # Some hosts mount the memory controller at cgroup/memory even if
        # /proc/self/cgroup is missing in a test fixture.
        if (cgroup_root / "memory" / "memory.limit_in_bytes").exists():
            memory_rel = "/"
        else:
            return None, None, None
    limits = []
    currents = []
    memory_root = cgroup_root / "memory"
    search_root = memory_root if memory_root.is_dir() else cgroup_root
    for directory in _walk_cgroup_dirs(search_root, memory_rel):
        limits.append(_v1_limit(_read_int(directory / "memory.limit_in_bytes"), host_total))
        current = _read_int(directory / "memory.usage_in_bytes")
        if current is not None:
            currents.append(current)
    return "v1", _tightest(limits), (currents[0] if currents else None)


def detect_cgroup_cpu(
    proc_root: Path,
    cgroup_root: Path,
) -> Tuple[Optional[float], Optional[int], Optional[int], Optional[str], Optional[int]]:
    v2, v1 = _cgroup_relpaths(proc_root)
    quota_cores: List[float] = []
    quota_us = period_us = None
    cpuset_raw = None
    cpuset_count = None

    if v2 is not None and (cgroup_root / "cgroup.controllers").exists():
        for directory in _walk_cgroup_dirs(cgroup_root, v2):
            quota, period, cores = _cpu_quota_from_v2(_read_text(directory / "cpu.max"))
            if cores is not None:
                quota_cores.append(cores)
                if quota_us is None:
                    quota_us, period_us = quota, period
            if cpuset_raw is None:
                raw = _read_text(directory / "cpuset.cpus.effective") or _read_text(
                    directory / "cpuset.cpus"
                )
                parsed, count = parse_cpuset(raw)
                if parsed:
                    cpuset_raw, cpuset_count = parsed, count
        usable_quota = min(quota_cores) if quota_cores else None
        return usable_quota, quota_us, period_us, cpuset_raw, cpuset_count

    cpu_rel = v1.get("cpu") or v1.get("cpuacct")
    cpu_root = cgroup_root / "cpu"
    if not cpu_root.is_dir():
        cpu_root = cgroup_root / "cpu,cpuacct"
    if cpu_rel is None and (cpu_root / "cpu.cfs_quota_us").exists():
        cpu_rel = "/"
    if cpu_rel is not None:
        search_root = cpu_root if cpu_root.is_dir() else cgroup_root
        for directory in _walk_cgroup_dirs(search_root, cpu_rel):
            quota = _read_int(directory / "cpu.cfs_quota_us")
            period = _read_int(directory / "cpu.cfs_period_us")
            if quota is not None and period and quota > 0 and period > 0:
                quota_cores.append(quota / period)
                if quota_us is None:
                    quota_us, period_us = quota, period

    cpuset_rel = v1.get("cpuset")
    cpuset_root = cgroup_root / "cpuset"
    if cpuset_rel is None and (cpuset_root / "cpuset.cpus").exists():
        cpuset_rel = "/"
    if cpuset_rel is not None:
        search_root = cpuset_root if cpuset_root.is_dir() else cgroup_root
        for directory in _walk_cgroup_dirs(search_root, cpuset_rel):
            raw = _read_text(directory / "cpuset.cpus")
            parsed, count = parse_cpuset(raw)
            if parsed:
                cpuset_raw, cpuset_count = parsed, count
                break

    usable_quota = min(quota_cores) if quota_cores else None
    version_seen = bool(v1) or usable_quota is not None or cpuset_raw is not None
    if not version_seen:
        return None, None, None, None, None
    return usable_quota, quota_us, period_us, cpuset_raw, cpuset_count


def disk_volume(path: Path) -> DiskVolume:
    probe = path
    present = path.exists()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return DiskVolume(path=str(path), total=usage.total, free=usage.free, present=present)
    except OSError:
        return DiskVolume(path=str(path), total=0, free=0, present=present)


def resolve_model_storage() -> Path:
    raw = os.getenv("LLM_MODEL_DIR", "").strip()
    if raw:
        return Path(raw)
    gguf = Path("/root/.ollama/gguf")
    ollama = Path("/root/.ollama")
    if gguf.exists():
        return gguf
    if ollama.exists():
        return ollama
    app = Path(os.getenv("APP_DIR", "/app"))
    fallback = app / "llm_models"
    if fallback.exists():
        return fallback
    return ollama


def detect_host_specs(
    *,
    proc_root: Optional[Path] = None,
    cgroup_root: Optional[Path] = None,
    app_dir: Optional[Path] = None,
    model_directory: Optional[Path] = None,
) -> HostSpecs:
    proc_root = proc_root or Path("/proc")
    cgroup_root = cgroup_root or Path("/sys/fs/cgroup")
    app_path = app_dir or Path(os.getenv("APP_DIR", "/app"))
    model_path = model_directory or resolve_model_storage()

    host_total, host_available = read_meminfo(proc_root)
    logical = read_cpu_logical(proc_root)
    cgroup_version, cgroup_limit, cgroup_current = detect_cgroup_memory(
        proc_root, cgroup_root, host_total
    )
    quota_cores, quota_us, period_us, cpuset_cpus, cpuset_count = detect_cgroup_cpu(
        proc_root, cgroup_root
    )
    if cgroup_version is None and (quota_cores is not None or cpuset_cpus):
        v2, v1 = _cgroup_relpaths(proc_root)
        cgroup_version = "v2" if v2 is not None else ("v1" if v1 else None)

    usable = float(logical)
    if cpuset_count:
        usable = min(usable, float(cpuset_count))
    if quota_cores is not None:
        usable = min(usable, float(quota_cores))
    usable = max(usable, 0.01)

    mem_total = host_total
    mem_available = host_available
    if cgroup_limit is not None:
        mem_total = min(host_total, cgroup_limit) if host_total else cgroup_limit
        if cgroup_current is not None:
            cgroup_available = max(0, cgroup_limit - cgroup_current)
            mem_available = min(host_available, cgroup_available) if host_available else cgroup_available
        else:
            mem_available = min(host_available, mem_total) if host_available else mem_total

    return HostSpecs(
        cpu_model=read_cpu_model(proc_root),
        cpu_logical=logical,
        cpu_usable=usable,
        cpu_quota_cores=quota_cores,
        cpu_quota_us=quota_us,
        cpu_period_us=period_us,
        cpuset_cpus=cpuset_cpus,
        cpuset_count=cpuset_count,
        simd_flags=read_simd_flags(proc_root),
        host_mem_total=host_total,
        host_mem_available=host_available,
        cgroup_version=cgroup_version,
        cgroup_mem_limit=cgroup_limit,
        cgroup_mem_current=cgroup_current,
        mem_total=mem_total,
        mem_available=mem_available,
        app_disk=disk_volume(app_path),
        model_disk=disk_volume(model_path),
        model_dir=str(model_path),
    )


def format_cpu_quota(specs: HostSpecs) -> Tuple[str, str]:
    if specs.cpu_quota_cores is None:
        quota = "unlimited"
    else:
        quota = f"{specs.cpu_quota_cores:.2f} cores"
        if specs.cpu_quota_us is not None and specs.cpu_period_us is not None:
            quota += f" ({specs.cpu_quota_us}/{specs.cpu_period_us})"
    cpuset = specs.cpuset_cpus or "unset"
    return quota, cpuset


def format_host_summary(specs: HostSpecs) -> str:
    simd = ",".join(specs.simd_flags) if specs.simd_flags else "none"
    quota, _cpuset = format_cpu_quota(specs)
    cgroup = specs.cgroup_version or "none"
    ram = (
        f"RAM {fmt_bytes(specs.mem_total)} usable / {fmt_bytes(specs.host_mem_total)} host"
        f", {fmt_bytes(specs.mem_available)} avail"
    )
    disk = (
        f"disk model {fmt_bytes(specs.model_disk.free)} free, "
        f"/app {fmt_bytes(specs.app_disk.free)} free"
    )
    return (
        f"CPU {specs.cpu_usable:.2f}/{specs.cpu_logical} {specs.cpu_model} "
        f"[{simd}] quota {quota}; cgroup {cgroup}; {ram}; {disk}"
    )


def list_weight_files(directory: Path) -> List[Tuple[str, int]]:
    found: List[Tuple[str, int]] = []
    if not directory.is_dir():
        return found
    try:
        entries = list(directory.iterdir())
    except OSError:
        return found
    for path in sorted(entries, key=lambda item: item.name.lower()):
        if not path.is_file() or path.is_symlink():
            continue
        name = path.name
        if not (
            name.endswith(".gguf")
            or name.endswith(".gguf.partial")
            or name.endswith(".gguf.part")
            or name.endswith(".part")
        ):
            continue
        try:
            found.append((name, path.stat().st_size))
        except OSError:
            continue
    return found
