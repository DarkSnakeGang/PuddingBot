"""Cgroup-aware host spec detection and admin-only /llm-status and /llm-bench."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from chat import llm_host
from chat.host_specs import detect_host_specs, format_host_summary, parse_cpuset
from chat.llm_status import format_llm_status
from cogs import admin as admin_mod

GiB = 1024 ** 3
MiB = 1024 ** 2


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _cpuinfo(processors: int = 4, flags: str = "sse4_2 avx avx2 avx512f fma") -> str:
    blocks = []
    for index in range(processors):
        blocks.append(
            "\n".join(
                [
                    f"processor\t: {index}",
                    "model name\t: Intel(R) Test CPU",
                    f"flags\t\t: {flags}",
                ]
            )
        )
    return "\n\n".join(blocks) + "\n"


def _meminfo(total_kib: int, available_kib: int) -> str:
    return f"MemTotal:       {total_kib} kB\nMemAvailable:   {available_kib} kB\n"


def test_parse_cpuset_counts_ranges_and_lists():
    assert parse_cpuset("0-3") == ("0-3", 4)
    assert parse_cpuset("0,2,4-5") == ("0,2,4-5", 4)
    assert parse_cpuset("") == (None, None)


def test_cgroup_v2_quota_and_memory_beat_host_figures(tmp_path):
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    app = tmp_path / "app"
    model = tmp_path / "models"
    app.mkdir()
    model.mkdir()
    _write(proc / "cpuinfo", _cpuinfo(4))
    _write(proc / "meminfo", _meminfo(16 * 1024 * 1024, 12 * 1024 * 1024))
    _write(proc / "self" / "cgroup", "0::/docker/pod\n")
    _write(cgroup / "cgroup.controllers", "cpu memory cpuset\n")
    _write(cgroup / "memory.max", "max\n")
    leaf = cgroup / "docker" / "pod"
    _write(leaf / "memory.max", str(2 * GiB) + "\n")
    _write(leaf / "memory.current", str(512 * MiB) + "\n")
    _write(leaf / "cpu.max", "150000 100000\n")
    _write(leaf / "cpuset.cpus.effective", "0-1\n")
    _write(cgroup / "docker" / "cpu.max", "max 100000\n")

    specs = detect_host_specs(
        proc_root=proc,
        cgroup_root=cgroup,
        app_dir=app,
        model_directory=model,
    )
    assert specs.cpu_model == "Intel(R) Test CPU"
    assert specs.cpu_logical == 4
    assert specs.cpu_quota_cores == 1.5
    assert specs.cpuset_count == 2
    assert specs.cpu_usable == 1.5
    assert "avx2" in specs.simd_flags
    assert "avx512f" in specs.simd_flags
    assert specs.cgroup_version == "v2"
    assert specs.host_mem_total == 16 * GiB
    assert specs.cgroup_mem_limit == 2 * GiB
    assert specs.mem_total == 2 * GiB
    assert specs.mem_available == 2 * GiB - 512 * MiB
    assert specs.app_disk.free > 0
    assert specs.model_disk.total > 0
    summary = format_host_summary(specs)
    assert "1.50/4" in summary
    assert "cgroup v2" in summary


def test_cgroup_v1_reads_memory_cpu_and_cpuset(tmp_path):
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    app = tmp_path / "app"
    model = tmp_path / "models"
    app.mkdir()
    model.mkdir()
    _write(proc / "cpuinfo", _cpuinfo(8, flags="sse4_2 avx"))
    _write(proc / "meminfo", _meminfo(8 * 1024 * 1024, 6 * 1024 * 1024))
    _write(
        proc / "self" / "cgroup",
        "4:memory:/docker/box\n3:cpu,cpuacct:/docker/box\n2:cpuset:/docker/box\n",
    )
    mem = cgroup / "memory" / "docker" / "box"
    cpu = cgroup / "cpu" / "docker" / "box"
    cpuset = cgroup / "cpuset" / "docker" / "box"
    _write(cgroup / "memory" / "memory.limit_in_bytes", "9223372036854771712\n")
    _write(mem / "memory.limit_in_bytes", str(1536 * MiB) + "\n")
    _write(mem / "memory.usage_in_bytes", str(256 * MiB) + "\n")
    _write(cpu / "cpu.cfs_quota_us", "200000\n")
    _write(cpu / "cpu.cfs_period_us", "100000\n")
    _write(cpuset / "cpuset.cpus", "0-2\n")

    specs = detect_host_specs(
        proc_root=proc,
        cgroup_root=cgroup,
        app_dir=app,
        model_directory=model,
    )
    assert specs.cgroup_version == "v1"
    assert specs.cpu_logical == 8
    assert specs.cpu_quota_cores == 2.0
    assert specs.cpuset_count == 3
    assert specs.cpu_usable == 2.0
    assert specs.simd_flags == ("sse4_2", "avx")
    assert specs.mem_total == 1536 * MiB
    assert specs.mem_available == 1280 * MiB
    assert specs.host_mem_total == 8 * GiB


def test_unlimited_cgroup_falls_back_to_host_ram(tmp_path):
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    app = tmp_path / "app"
    model = tmp_path / "models"
    app.mkdir()
    model.mkdir()
    _write(proc / "cpuinfo", _cpuinfo(2, flags="avx2"))
    _write(proc / "meminfo", _meminfo(4 * 1024 * 1024, 3 * 1024 * 1024))
    _write(proc / "self" / "cgroup", "0::/\n")
    _write(cgroup / "cgroup.controllers", "memory cpu\n")
    _write(cgroup / "memory.max", "max\n")
    _write(cgroup / "memory.current", str(100 * MiB) + "\n")
    _write(cgroup / "cpu.max", "max 100000\n")

    specs = detect_host_specs(
        proc_root=proc,
        cgroup_root=cgroup,
        app_dir=app,
        model_directory=model,
    )
    assert specs.cgroup_mem_limit is None
    assert specs.mem_total == 4 * GiB
    assert specs.mem_available == 3 * GiB
    assert specs.cpu_usable == 2.0
    assert specs.cpu_quota_cores is None


def test_live_detect_returns_this_machine():
    specs = detect_host_specs(
        app_dir=Path("/app") if Path("/app").exists() else Path.cwd(),
        model_directory=Path.cwd(),
    )
    assert specs.cpu_logical >= 1
    assert specs.cpu_usable > 0
    assert specs.host_mem_total > 0
    assert specs.mem_total > 0
    assert specs.mem_total <= specs.host_mem_total or specs.host_mem_total == 0
    assert specs.app_disk.total > 0


class _Response:
    def __init__(self):
        self.content = None
        self.kwargs = None
        self.deferred = False

    async def send_message(self, content, **kwargs):
        self.content = content
        self.kwargs = kwargs

    async def defer(self, **kwargs):
        self.deferred = True
        self.kwargs = kwargs


class _Followup:
    def __init__(self):
        self.content = None
        self.kwargs = None

    async def send(self, content, **kwargs):
        self.content = content
        self.kwargs = kwargs


def _member(*, user_id: int, admin: bool):
    return type(
        "Member",
        (),
        {"id": user_id, "guild_permissions": SimpleNamespace(administrator=admin)},
    )()


def _interaction(*, user, guild: bool = True):
    return SimpleNamespace(
        guild=object() if guild else None,
        user=user,
        response=_Response(),
        followup=_Followup(),
    )


def test_llm_status_command_is_admin_only_and_ephemeral(monkeypatch):
    command = admin_mod.Admin.llm_status_command
    assert command.name == "llm-status"
    assert command.default_permissions is not None
    assert command.default_permissions.administrator is True

    cog = admin_mod.Admin(bot=None)
    monkeypatch.setattr(cog, "_is_owner", lambda user_id: False)

    denied_user = _member(user_id=9, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(denied_user))
    denied = _interaction(user=denied_user)
    asyncio.run(command.callback(cog, denied))
    assert denied.response.kwargs == {"ephemeral": True}
    assert "Administrator" in denied.response.content
    assert denied.followup.content is None

    allowed_user = _member(user_id=3, admin=True)
    monkeypatch.setattr(admin_mod.discord, "Member", type(allowed_user))
    allowed = _interaction(user=allowed_user)
    monkeypatch.setattr(
        "chat.llm_status.collect_llm_status",
        lambda: "CPU: Intel\nRAM: 2.00 GiB\nState: unavailable",
    )
    asyncio.run(command.callback(cog, allowed))
    assert allowed.response.deferred is True
    assert allowed.response.kwargs == {"ephemeral": True}
    assert allowed.followup.kwargs == {"ephemeral": True}
    assert "CPU:" in allowed.followup.content
    assert "State: unavailable" in allowed.followup.content


def test_llm_bench_command_is_admin_only_and_ephemeral(monkeypatch):
    command = admin_mod.Admin.llm_bench_command
    assert command.name == "llm-bench"
    assert command.default_permissions is not None
    assert command.default_permissions.administrator is True

    cog = admin_mod.Admin(bot=None)
    monkeypatch.setattr(cog, "_is_owner", lambda user_id: False)

    denied_user = _member(user_id=9, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(denied_user))
    denied = _interaction(user=denied_user)
    asyncio.run(command.callback(cog, denied))
    assert denied.response.kwargs == {"ephemeral": True}
    assert "Administrator" in denied.response.content
    assert denied.followup.content is None
    assert denied.response.deferred is False

    allowed_user = _member(user_id=3, admin=True)
    monkeypatch.setattr(admin_mod.discord, "Member", type(allowed_user))
    allowed = _interaction(user=allowed_user)
    monkeypatch.setattr(
        "chat.llm_bench.run_llm_bench",
        lambda: "**LLM bench**\n- Verdict: PASS (<60s)",
    )
    asyncio.run(command.callback(cog, allowed))
    assert allowed.response.deferred is True
    assert allowed.response.kwargs == {"ephemeral": True}
    assert allowed.followup.kwargs == {"ephemeral": True}
    assert "PASS (<60s)" in allowed.followup.content


def test_llm_bench_owner_is_allowed_without_admin(monkeypatch):
    cog = admin_mod.Admin(bot=None)
    monkeypatch.setenv("BOT_OWNER_ID", "42")
    owner = _member(user_id=42, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(owner))
    interaction = _interaction(user=owner)
    monkeypatch.setattr("chat.llm_bench.run_llm_bench", lambda: "owner-bench-ok")
    asyncio.run(admin_mod.Admin.llm_bench_command.callback(cog, interaction))
    assert interaction.response.deferred is True
    assert interaction.followup.content == "owner-bench-ok"
    assert interaction.followup.kwargs == {"ephemeral": True}


def test_llm_status_owner_is_allowed_without_admin(monkeypatch):
    cog = admin_mod.Admin(bot=None)
    monkeypatch.setenv("BOT_OWNER_ID", "42")
    owner = _member(user_id=42, admin=False)
    monkeypatch.setattr(admin_mod.discord, "Member", type(owner))
    interaction = _interaction(user=owner)
    monkeypatch.setattr("chat.llm_status.collect_llm_status", lambda: "owner-ok")
    asyncio.run(admin_mod.Admin.llm_status_command.callback(cog, interaction))
    assert interaction.followup.content == "owner-ok"
    assert interaction.followup.kwargs == {"ephemeral": True}


def test_llm_status_text_includes_specs_weights_and_startup_error(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    cgroup = tmp_path / "cgroup"
    app = tmp_path / "app"
    model = tmp_path / "gguf"
    app.mkdir()
    model.mkdir()
    (model / "Qwen3-4B-Q4_K_M.gguf").write_bytes(b"x" * 2048)
    _write(proc / "cpuinfo", _cpuinfo(2))
    _write(proc / "meminfo", _meminfo(2 * 1024 * 1024, 1 * 1024 * 1024))
    _write(proc / "self" / "cgroup", "0::/box\n")
    _write(cgroup / "cgroup.controllers", "memory\n")
    _write(cgroup / "box" / "memory.max", str(GiB) + "\n")
    _write(cgroup / "box" / "memory.current", str(128 * MiB) + "\n")

    specs = detect_host_specs(
        proc_root=proc,
        cgroup_root=cgroup,
        app_dir=app,
        model_directory=model,
    )
    llm_host.set_status(
        "unavailable",
        "Q4_K_M needs 7.18 GiB of RAM and this host has 1.00 GiB. Nothing was downloaded.",
    )
    llm_host.clear_last_timing()
    text = format_llm_status(
        specs,
        health=(False, "not running"),
        weights=[("Qwen3-4B-Q4_K_M.gguf", 2048)],
    )
    assert "Intel(R) Test CPU" in text
    assert "SIMD:" in text
    assert "Host RAM:" in text
    assert "Cgroup: v2" in text
    assert "Disk `/app`" in text
    assert "Qwen3-8B" in text
    assert "Q4_K_M" in text
    assert "llama-server: stopped" in text
    assert "Queue:" in text
    llm_host.clear_last_timing()
    assert "Last reply:" not in format_llm_status(
        specs,
        health=(False, "not running"),
        weights=[("Qwen3-4B-Q4_K_M.gguf", 2048)],
    )
    assert "Qwen3-4B-Q4_K_M.gguf" in text
    assert "Startup error:" in text
    assert "Nothing was downloaded" in text
    assert len(text) <= 1900


def test_model_selection_module_is_unchanged_by_status_helpers():
    source = Path(llm_host.__file__).read_text(encoding="utf-8")
    assert 'DEFAULT_QUANT = "Q4_K_M"' in source
    assert "Qwen/Qwen3-4B-GGUF" in source
    assert "def purge_old_llm" in source
    assert "def choose_quant" in source
    assert "def purge_previous_model_files" in source
