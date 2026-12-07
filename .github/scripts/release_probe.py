"""Measure Release runner builds and exercise the existing portable third-party cache."""

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path


def read_counter(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def int_counter(path):
    value = read_counter(path)
    return int(value) if value.isdecimal() else None


def group_stats(node, name):
    if node is None:
        return {}
    return {
        key: int(value)
        for key, value in (
            row.split() for row in read_counter(node / name).splitlines()
        )
        if value.isdecimal()
    }


def visible_cgroups(proc=Path("/proc")):
    """Map only the current container's actual memberships, including remapped mounts."""
    membership, groups = {}, {}
    for line in read_counter(proc / "self/cgroup").splitlines():
        _, controllers, path = line.split(":", 2)
        for key in controllers.split(","):
            membership[key] = Path(path)
    for line in read_counter(proc / "self/mountinfo").splitlines():
        fields, fs = (part.split() for part in line.split(" - ", 1))
        if fs[0] not in ("cgroup", "cgroup2"):
            continue
        root, mount = (
            Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), p))
            for p in fields[3:5]
        )
        for key in [""] if fs[0] == "cgroup2" else fs[2].split(","):
            path = membership.get(key)
            if path is None:
                continue
            # Accept a mapping only when this process belongs to that exact node.
            candidates = [mount]
            if path.is_absolute() and ".." not in path.parts:
                for prefix in (root, Path("/")):
                    if path.is_relative_to(prefix):
                        candidates.append(mount / path.relative_to(prefix))
            for node in dict.fromkeys(candidates):
                if str(os.getpid()) in read_counter(node / "cgroup.procs").splitlines():
                    groups[key] = (node, mount)
                    break
    return groups


class BuildResources:
    def __init__(self):
        groups = visible_cgroups()

        def location(legacy, counter):
            unified = groups.get("")
            if unified and (unified[0] / counter).is_file():
                return unified
            return groups.get(legacy, (None, None))

        self.cpu, _ = location("cpuacct", "cpu.stat")
        self.quota, quota_mount = location("cpu", "cpu.max")
        self.memory, memory_mount = location("memory", "memory.current")
        limits, quotas = [], []
        quota_known = memory_limit_known = False
        for node, mount, kind in (
            (self.quota, quota_mount, "cpu"),
            (self.memory, memory_mount, "memory"),
        ):
            while node is not None:
                if kind == "cpu":
                    parts = read_counter(node / "cpu.max").split()
                    if not parts:
                        parts = [
                            read_counter(node / f"cpu.cfs_{name}_us")
                            for name in ("quota", "period")
                        ]
                    if len(parts) == 2 and parts[0] in ("max", "-1"):
                        quota_known = True
                    if (
                        len(parts) == 2
                        and all(v.isdecimal() for v in parts)
                        and int(parts[1])
                    ):
                        quota_known = True
                        quotas.append(int(parts[0]) / int(parts[1]))
                else:
                    for name in ("memory.max", "memory.limit_in_bytes"):
                        value = read_counter(node / name)
                        if value == "max" or value.isdecimal():
                            memory_limit_known = True
                        if value.isdecimal() and int(value) < 2**60:
                            limits.append(int(value))
                node = None if node == mount else node.parent
        self.data = {
            "resource_scope": "Current cgroup, including concurrent work and charged page cache. A null limit with readable files means no finite visible limit.",
            "cpu_group": str(self.cpu) if self.cpu else None,
            "memory_group": str(self.memory) if self.memory else None,
            "affinity_cpus": (
                len(os.sched_getaffinity(0))
                if hasattr(os, "sched_getaffinity")
                else None
            ),
            "visible_cpu_quota_cores": min(quotas, default=None),
            "cpu_quota_files_readable": quota_known,
            "memory_limit_files_readable": memory_limit_known,
            "visible_memory_limit_bytes": min(limits, default=None),
            "sample_interval_s": 1,
            "cpu_samples": 0,
            "sampled_cpu_peak_cores": None,
            "sampled_memory_peak_bytes": None,
        }
        self.last = None

    def sample(self):
        now = time.monotonic()
        if self.cpu:
            cpu = group_stats(self.cpu, "cpu.stat").get("usage_usec")
            if cpu is None:
                nanos = int_counter(self.cpu / "cpuacct.usage")
                cpu = nanos / 1000 if nanos is not None else None
            if cpu is not None:
                if self.last and now - self.last[0] >= 0.95:
                    cores = (cpu - self.last[1]) / (now - self.last[0]) / 1e6
                    self.data["sampled_cpu_peak_cores"] = max(
                        self.data["sampled_cpu_peak_cores"] or 0, cores
                    )
                    self.data["cpu_samples"] += 1
                self.last = now, cpu
        if self.memory:
            memory = int_counter(self.memory / "memory.current")
            if memory is None:
                memory = int_counter(self.memory / "memory.usage_in_bytes")
            if memory is not None:
                self.data["sampled_memory_peak_bytes"] = max(
                    self.data["sampled_memory_peak_bytes"] or 0, memory
                )

    def events(self):
        events = group_stats(self.memory, "memory.events")
        if self.memory and (self.memory / "memory.failcnt").exists():
            events["memory_failcnt"] = int_counter(self.memory / "memory.failcnt")
        for key, value in group_stats(self.quota, "cpu.stat").items():
            if "throttle" in key:
                events[key] = value
        return {k: v for k, v in events.items() if v is not None}


def open_build_logs(pid, build, proc=Path("/proc")):
    """A setup.py log stays open while it waits for that unit's subprocess."""
    active = set()
    try:
        for entry in (proc / str(pid) / "fd").iterdir():
            try:
                relative = Path(os.readlink(entry)).relative_to(build)
            except (OSError, ValueError):
                continue
            if relative.suffix != ".log":
                continue
            parts = relative.parts
            if len(parts) == 2 and parts[0] == "cann":
                active.add("native/" + parts[-1])
            elif len(parts) == 3 and parts[0] == "third_party":
                active.add(parts[1].rsplit("-", 1)[0] + "/" + parts[-1])
        return ", ".join(sorted(active))
    except OSError:
        return None


def measure_build(command):
    env = os.environ
    path = Path(env["BENCH_REPORT"])
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        key: env["BENCH_" + key.upper()]
        for key in ("case", "arch", "hardware", "jobs", "workers", "image")
    }
    try:
        source = subprocess.check_output(
            ["git", "-c", f"safe.directory={Path.cwd()}", "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        source = None
    report.update(
        status="running", command=command, source_sha=source, cache_events={}, hits=0
    )
    report["sampled_build_log_combinations"] = {}
    restore_start = float(env["BENCH_START"])
    resources = BuildResources()
    finished = threading.Event()
    pid = None
    build = Path.cwd().resolve() / "build"
    provision_start = (
        float(env["BENCH_PROVISION_START"])
        if env.get("BENCH_PROVISION_START")
        else None
    )

    def monitor():
        while not finished.wait(1):
            resources.sample()
            signature = open_build_logs(pid, build) if pid is not None else None
            if signature:
                counts = report["sampled_build_log_combinations"]
                counts[signature] = counts.get(signature, 0) + 1

    try:
        before = resources.events()
        resources.sample()
        sampler = threading.Thread(target=monitor, daemon=True)
        sampler.start()
        start = time.monotonic()
        artifacts = []
        try:
            with subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                bufsize=1,
            ) as child:
                pid = child.pid
                for line in child.stdout:
                    print(line, end="", flush=True)
                    for status, unit in re.findall(
                        r"Third-party cache (hit|miss): ([a-z][a-z0-9_]*)", line
                    ):
                        report["cache_events"].setdefault(unit, []).append(status)
                    if line.startswith("ARTIFACT: "):
                        artifacts.append(
                            Path(line.removeprefix("ARTIFACT: ").strip()).resolve()
                        )
                report["returncode"] = child.wait()
        finally:
            report["build_command_s"] = time.monotonic() - start
            end = time.time()
            report["restore_and_build_s"] = end - restore_start
            report["provision_to_wheel_s"] = (
                end - provision_start if provision_start is not None else None
            )
            finished.set()
            sampler.join()
            resources.sample()
            report.update(resources.data)
            report["cgroup_event_deltas"] = {
                k: v - before[k] for k, v in resources.events().items() if k in before
            }
            report["hits"] = sum(
                events.count("hit") for events in report["cache_events"].values()
            )
        if report["returncode"]:
            raise subprocess.CalledProcessError(report["returncode"], command)

        # Validate outside both timed intervals. The old parent supports the same plan and wheel manifest.
        plan = json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "setup.py",
                    "--plan",
                    "--arch-version",
                    report["arch"],
                    "--cann-version",
                    "9.2.0",
                    "--artifact",
                    "wheel",
                    "--ops",
                    "all",
                    "--jobs",
                    report["jobs"],
                ]
            )
        )
        units = [item["name"] for item in plan]
        expect = "hit" if report["case"].startswith("hot") else "miss"
        report["expected_units"] = units
        if len(units) != {"a3": 3, "950": 4}[report["hardware"]] or report[
            "cache_events"
        ] != {u: [expect] for u in units}:
            raise ValueError(
                f"Expected one {expect} for each of {units}; saw {report['cache_events']}"
            )
        wheels = [p.resolve() for p in Path("output").glob("*.whl")]
        if len(artifacts) != 1 or wheels != artifacts:
            raise ValueError(
                f"Expected one reported wheel, got {artifacts} and {wheels}"
            )
        with zipfile.ZipFile(wheels[0]) as archive:
            manifest = json.loads(archive.read("sgl_kernel_npu/_build_manifest.json"))
        if (
            manifest["arch_version"] != report["arch"]
            or manifest["selection_kind"] != "all"
            or [u["name"] for u in manifest["third_party"]] != units
        ):
            raise ValueError(
                "Wheel target, selection or third-party units differ from the build plan"
            )
        report.update(
            status="success", wheel=wheels[0].name, wheel_bytes=wheels[0].stat().st_size
        )
    except Exception as exc:
        report.update(status="failed", error=str(exc))
        raise
    finally:
        path.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, sort_keys=True), flush=True)
    return 0


def transfer_cache(operation):
    """Use the branch's real lock, export, bundle and restore code in a fresh CI job."""
    from third_party_cache_workflow import (
        bundle,
        installed_environment,
        json_digest,
        slots,
    )

    destination = Path(os.environ["BENCH_STORE"])
    lockfile = destination / "artifacts.json"
    identity = json_digest(
        {"image": os.environ["BENCH_IMAGE"], **installed_environment()}
    )
    arch = os.environ["BENCH_ARCH"]
    expected_count = {"2201": 3, "3510": 4}[arch]
    cli = [
        sys.executable,
        "scripts/third_party_ci_cache.py",
        "--arch-version",
        arch,
        "--cann-version",
        "9.2.0",
        "--jobs",
        os.environ["BENCH_JOBS"],
        "--environment-id",
        identity,
        "--artifact-lock",
        str(lockfile),
    ]

    def run(action, *options):
        return json.loads(subprocess.check_output([*cli, action, *options], text=True))

    if operation == "export":
        destination.mkdir(parents=True, exist_ok=True)
        if any(destination.iterdir()):
            raise ValueError("Export requires an empty experimental cache directory")
        lock = run("lock")["dependency_lock_id"]
    else:
        lock = os.environ["BENCH_LOCK"]

    # The digest is supplied by the producer job. The CLI validates the lock bytes
    # and resolves the units against this checkout's own SDK, ABI and recipes.
    with tempfile.TemporaryDirectory() as temporary:
        objects = Path(temporary).resolve() / "objects"
        options = ("--dependency-lock-id", lock, "--store", str(objects))
        rows = run("keys", *options)["units"]
        keys = {unit["key"] for unit in rows if unit["status"] == "key"}
        if len(keys) != expected_count or len(rows) != expected_count:
            raise RuntimeError(f"Ineligible third-party units for arch {arch}: {rows}")
        if operation == "restore":
            objects.mkdir()
            for key in sorted(keys):
                bundle(
                    "unpack", destination / (key + ".zip"), objects / key
                ).check_returncode()
        result = run(operation, *options)["units"]
        status = "exported" if operation == "export" else "restored"
        print(json.dumps(result), flush=True)
        if (
            len(result) != expected_count
            or {row.get("key") for row in result} != keys
            or any(row["status"] != status for row in result)
        ):
            raise RuntimeError(f"Expected {expected_count} units with status {status}")
        if operation == "export":
            for key in sorted(keys):
                bundle(
                    "pack", objects / key, destination / (key + ".zip")
                ).check_returncode()
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"lock={lock}", file=output)
            slots([row["key"] for row in rows])


if __name__ == "__main__":
    if sys.argv[1:3] == ["build", "--"] and sys.argv[3:]:
        sys.exit(measure_build(sys.argv[3:]))
    if (
        len(sys.argv) == 3
        and sys.argv[1] == "cache"
        and sys.argv[2] in ("export", "restore")
    ):
        transfer_cache(sys.argv[2])
    else:
        sys.exit(
            "Usage: release_probe.py build -- COMMAND ... | cache {export,restore}"
        )
