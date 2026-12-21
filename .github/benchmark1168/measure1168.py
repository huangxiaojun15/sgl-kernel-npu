"""Time one kernel build and reject mislabeled cold/warm measurements."""

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def groups():
    """Find the current process's cgroup v1/v2 paths, including container mounts."""
    paths, result = {}, {}
    for line in read(Path("/proc/self/cgroup")).splitlines():
        _, controllers, path = line.split(":", 2)
        for key in controllers.split(","):
            paths[key] = Path(path)
    for line in read(Path("/proc/self/mountinfo")).splitlines():
        fields, fs = (s.split() for s in line.split(" - ", 1))
        if fs[0] not in {"cgroup", "cgroup2"}:
            continue
        root, mount = map(Path, fields[3:5])
        for key in [""] if fs[0] == "cgroup2" else fs[2].split(","):
            if key not in paths:
                continue
            path = paths[key]
            candidates = [mount]
            for prefix in (root, Path("/")):
                if path.is_relative_to(prefix) and ".." not in path.parts:
                    candidates.append(mount / path.relative_to(prefix))
            for node in dict.fromkeys(candidates):
                if str(os.getpid()) in read(node / "cgroup.procs").splitlines():
                    result[key] = (node, mount)
                    break
    return result


def quota(group, cpu):
    """Use the tightest visible ancestor constraint, in cores or GiB."""
    if not group:
        return None
    node, mount = group
    values = []
    while True:
        if cpu:
            pair = read(node / "cpu.max").split() or [
                read(node / f"cpu.cfs_{part}_us") for part in ("quota", "period")
            ]
            if pair[0] in ("-1", "max"):
                values.append(float("inf"))
            elif len(pair) == 2 and all(s.isdecimal() for s in pair) and int(pair[1]):
                values.append(int(pair[0]) / int(pair[1]))
        else:
            limit = read(node / "memory.max") or read(node / "memory.limit_in_bytes")
            if limit == "max" or (limit.isdecimal() and int(limit) >= 2**60):
                values.append(float("inf"))
            elif limit.isdecimal():
                values.append(int(limit) / 2**30)
        if node == mount:
            break
        node = node.parent
    value = min(values, default=None)
    return "max" if value == float("inf") else value


def sampler(report):
    cg = groups()
    cpu = cg.get("cpuacct", cg.get(""))
    mem = cg.get("memory", cg.get(""))
    report.update(
        resource_scope="Current cgroup including page cache and concurrent work. "
        "Visible limits only. max means no finite limit seen, null means unavailable.",
        affinity_cpus=(
            len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
        ),
        cpu_quota_cores=quota(cg.get("cpu", cg.get("")), True),
        memory_limit_gib=quota(mem, False),
        sampled_cpu_peak_cores=None,
        sampled_memory_peak_gib=None,
        cpu_samples=0,
        sample_interval_s=1,
    )
    previous = None

    def sample():
        nonlocal previous
        if cpu:
            match = re.search(r"(?m)^usage_usec (\d+)$", read(cpu[0] / "cpu.stat"))
            raw = match[1] if match else read(cpu[0] / "cpuacct.usage")
            now = time.monotonic_ns()
            if raw.isdecimal():
                ns = int(raw) * (1000 if match else 1)
                if previous and now - previous[0] >= 950_000_000:
                    cores = (ns - previous[1]) / (now - previous[0])
                    report["sampled_cpu_peak_cores"] = max(
                        report["sampled_cpu_peak_cores"] or 0, cores
                    )
                    report["cpu_samples"] += 1
                previous = now, ns
        if mem:
            n = read(mem[0] / "memory.current") or read(
                mem[0] / "memory.usage_in_bytes"
            )
            if n.isdecimal():
                report["sampled_memory_peak_gib"] = max(
                    report["sampled_memory_peak_gib"] or 0, int(n) / 2**30
                )

    return sample


def measure(command, report):
    sample = sampler(report)
    finished = threading.Event()
    artifacts = []

    def monitor():
        while not finished.wait(1):
            sample()

    sample()
    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    report["start_utc"] = datetime.now(timezone.utc).isoformat()
    start = time.monotonic()
    try:
        with subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        ) as child:
            for line in child.stdout:
                print(line, end="", flush=True)
                event = re.fullmatch(
                    r"Third-party cache (hit|miss): ([a-z][a-z0-9_]*)", line.strip()
                )
                if event:
                    report["cache_events"].setdefault(event[2], []).append(event[1])
                if line.startswith("ARTIFACT: "):
                    artifacts.append(
                        Path(line.removeprefix("ARTIFACT: ").strip()).resolve()
                    )
            report["returncode"] = child.wait()
    finally:
        report["build_command_s"] = round(time.monotonic() - start, 3)
        report["end_utc"] = datetime.now(timezone.utc).isoformat()
        finished.set()
        watcher.join()
        sample()
    if report["returncode"]:
        raise RuntimeError(f"Build exited with {report['returncode']}")
    return artifacts


def run(command, report):
    env = os.environ
    arch, jobs = env["ARCH_VERSION"], env["BUILD_JOBS"]
    report.update(
        arch=arch,
        jobs=int(jobs),
        cann=env["CANN_VERSION"],
        hardware=env["NPU_HARDWARE"],
        host=platform.machine(),
        runner=env.get("RUNNER_NAME"),
    )
    if (
        report["host"] != env["EXPECTED_HOST"]
        or {"950": "3510", "a3": "2201"}[report["hardware"]] != arch
    ):
        raise ValueError("Unexpected runner CPU or target architecture")
    index = next(i for i, arg in enumerate(command) if Path(arg).name == "setup.py")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("-j", "--jobs", required=True)
    parser.add_argument("--arch-version", required=True)
    parser.add_argument("--third-party-workers", type=int, default=1)
    parser.add_argument("--overlap-native", action="store_true")
    args, _ = parser.parse_known_args(command[index + 1 :])
    if (args.jobs, args.arch_version) != (jobs, arch):
        raise ValueError("Build command differs from experiment settings")
    report.update(workers=args.third_party_workers, overlap_native=args.overlap_native)
    plan = json.loads(
        subprocess.check_output(
            [
                sys.executable,
                "-B",
                "setup.py",
                "--plan",
                "--cann-version",
                report["cann"],
                "--arch-version",
                arch,
                "--jobs",
                jobs,
                "--ops",
                "all",
                "--artifact",
                "wheel",
            ]
        )
    )
    names = report["expected_units"] = [u["name"] for u in plan]
    if not names or len(set(names)) != len(names):
        raise ValueError("Expected a nonempty plan with unique units")

    artifacts = measure(command, report)
    wheels = [p.resolve() for p in Path("output").glob("sgl_kernel_npu-*.whl")]
    if len(artifacts) != 1 or artifacts != wheels:
        raise ValueError("Expected exactly one reported kernel wheel in output/")
    with zipfile.ZipFile(wheels[0]) as archive:
        manifest = json.loads(archive.read("sgl_kernel_npu/_build_manifest.json"))

    def units(items):
        return [
            (u["name"], u["cann_version"], u["arch_version"], u["commit"])
            for u in items
        ]

    if (
        manifest["arch_version"] != arch
        or manifest["selection_kind"] != "all"
        or units(manifest["third_party"]) != units(plan)
    ):
        raise ValueError(
            "Wheel target, selection or third-party units differ from plan"
        )
    report["wheel"] = wheels[0].name
    expected = "hit" if report["case"] == "warm" else "miss"
    if report["cache_events"] != {name: [expected] for name in names}:
        raise ValueError(f"Expected exactly one cache {expected} per planned unit")
    report["status"] = "success"


if __name__ == "__main__":
    if len(sys.argv) < 4 or sys.argv[1] not in ("cold", "warm") or sys.argv[2] != "--":
        sys.exit("Usage: measure1168.py cold|warm -- COMMAND ...")
    report = dict(case=sys.argv[1], status="failed", cache_events={})
    try:
        run(sys.argv[3:], report)
    except Exception as exc:
        report["error"] = (
            str(exc)
            if isinstance(exc, (RuntimeError, ValueError))
            else type(exc).__name__
        )
        sys.exit(1)
    finally:
        report["hits"] = sum(
            events.count("hit") for events in report["cache_events"].values()
        )
        report["misses"] = sum(
            events.count("miss") for events in report["cache_events"].values()
        )
        print(json.dumps(report, sort_keys=True), flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
                print(
                    "### Kernel build\n\n```json",
                    json.dumps(report, indent=2),
                    "```",
                    sep="\n",
                    file=stream,
                )
