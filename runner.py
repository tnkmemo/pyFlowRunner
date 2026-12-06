#!/usr/bin/env python
import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
from string import Template
from typing import Optional


SAMPLE_CONFIG = """\
output: output
cfg:
  design: sample
  sdc: sample.sdc
command:
  compile:
    run: examples/compile/run.sh $design $sdc
    checker: examples/compile/checker.sh
"""


@dataclass
class StepResult:
    status: str
    elapsed: float = 0
    errors: Optional[int] = None
    warnings: Optional[int] = None
    detail: str = ""


@dataclass
class ActiveStep:
    index: int
    started_at: float


SSH_OPTIONS = (
    "-o", "BatchMode=yes",
    "-o", "StrictHostKeyChecking=yes",
    "-o", "ConnectTimeout=10",
)


@dataclass
class SSHStep:
    host: str
    workdir: str
    source_dir: Path
    inputs: list
    artifacts: list
    remote_dir: Optional[PurePosixPath] = None

    def ssh(self, command):
        return ["ssh", "-T", *SSH_OPTIONS, "--", self.host, command]

    def scp(self, source, destination):
        return ["scp", "-s", "-r", *SSH_OPTIONS, "--", source, destination]

    def remote_path(self, path):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{path}"

    def prepare(self, log):
        command = (
            f"cd {shlex.quote(self.workdir)} && mktemp -d ./pyflowrunner.XXXXXXXXXX"
        )
        result = subprocess.run(
            self.ssh(command), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=log, text=True, check=True,
        )
        name = result.stdout.strip()
        if not re.fullmatch(r"\./pyflowrunner\.[A-Za-z0-9]{10}", name):
            raise ValueError("unexpected output from remote mktemp")
        self.remote_dir = PurePosixPath(self.workdir) / name
        print(f"SSH {self.host}: {self.remote_dir}", file=log, flush=True)

    def upload(self, log):
        for path in self.inputs:
            source = self.source_dir / path
            if not (source.is_file() or source.is_dir()):
                raise ValueError(f"input {source} does not exist or is not a regular file or directory")

        for path in self.inputs:
            parent = self.remote_dir / path.parent
            subprocess.run(
                self.ssh(f"mkdir -p {shlex.quote(str(parent))}"),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                check=True,
            )
            subprocess.run(
                self.scp(str(self.source_dir / path), self.remote_path(parent)),
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                check=True,
            )

    def shell_command(self, argv):
        return self.ssh(
            f"cd {shlex.quote(str(self.remote_dir))} && exec {shlex.join(argv)}"
        )

    def fetch(self, workdir, log):
        if not self.artifacts:
            return []

        failures = []
        destination = workdir / "artifacts"
        with tempfile.TemporaryDirectory(prefix=".artifacts-", dir=workdir) as temp:
            staging = Path(temp) / "new"
            staging.mkdir()
            for index, path in enumerate(sorted(self.artifacts, key=lambda path: len(path.parts))):
                target = staging / path
                if target.exists():
                    continue
                # scp interprets remote source paths as globs in SFTP mode.
                source = re.sub(r"([\\*?\[\]])", r"\\\1", str(self.remote_dir / path))
                item_dir = Path(temp) / str(index)
                item_dir.mkdir()
                try:
                    subprocess.run(
                        self.scp(self.remote_path(source), str(item_dir)),
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        check=True,
                    )
                except (OSError, subprocess.CalledProcessError):
                    failures.append(str(path))
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(item_dir / path.name), target)

            backup = Path(temp) / "previous"
            if destination.exists() or destination.is_symlink():
                destination.rename(backup)
            try:
                staging.rename(destination)
            except OSError:
                if backup.exists() or backup.is_symlink():
                    backup.rename(destination)
                raise
        return failures


def run_step(step, scripts, logdir):
    start = time.perf_counter()
    workdir = logdir / step
    run_log = workdir / f"runner.{step}.log"
    remote = scripts.get("ssh")
    if remote:
        try:
            workdir.mkdir(exist_ok=True)
            with run_log.open("w") as log:
                try:
                    remote.prepare(log)
                except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                    print(f"SSH setup: {exc}", file=log)
                    return StepResult("FAIL-RUN", time.perf_counter() - start,
                                      detail=f"SSH setup failed, log: {run_log}")
                try:
                    remote.upload(log)
                except (OSError, subprocess.CalledProcessError, ValueError) as exc:
                    print(f"Input transfer: {exc}", file=log)
                    return StepResult("FAIL-STAGE", time.perf_counter() - start,
                                      detail=f"input transfer failed, log: {run_log}")
                result = execute_step(
                    {key: remote.shell_command(scripts[key]) for key in ("run", "checker")},
                    workdir, run_log, log, start, remote=True,
                )
                try:
                    failures = remote.fetch(workdir, log)
                    detail = f"artifact transfer failed: {', '.join(failures)}" if failures else ""
                except OSError as exc:
                    detail = f"artifact collection failed: {exc}"
                if detail:
                    if result.status == "PASS":
                        result.status = "FAIL-FETCH"
                    result.detail = f"{result.detail}; {detail}" if result.detail else detail
                result.elapsed = time.perf_counter() - start
                return result
        except OSError as exc:
            return StepResult("FAIL-RUN", time.perf_counter() - start, detail=str(exc))

    try:
        workdir.mkdir(exist_ok=True)
        with run_log.open("w") as log:
            return execute_step(scripts, workdir, run_log, log, start)
    except OSError as exc:
        return StepResult("FAIL-RUN", time.perf_counter() - start, detail=str(exc))


def execute_step(scripts, workdir, run_log, log, start, remote=False):
    stdin = subprocess.DEVNULL if remote else None
    try:
        run = subprocess.run(
            scripts["run"], cwd=workdir, stdin=stdin, stdout=log, stderr=subprocess.STDOUT
        )
    except OSError as exc:
        return StepResult("FAIL-RUN", time.perf_counter() - start, detail=str(exc))

    if run.returncode != 0:
        return StepResult(
            "FAIL-RUN",
            time.perf_counter() - start,
            detail=f"run exited with {run.returncode}, log: {run_log}",
        )

    try:
        checker = subprocess.run(
            scripts["checker"], cwd=workdir, stdin=stdin, capture_output=True, text=True
        )
        if remote and checker.stderr:
            print(checker.stderr, file=log, end="", flush=True)
        data = json.loads(checker.stdout)
        errors = data["errors"]
        warnings = data["warnings"]
        if type(errors) is not int or type(warnings) is not int:
            raise ValueError("errors and warnings must be integers")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return StepResult("FAIL", time.perf_counter() - start, detail=f"checker: {exc}")

    status = "PASS" if checker.returncode == 0 else "FAIL"
    return StepResult(status, time.perf_counter() - start, errors, warnings)


def count_text(count):
    return "-" if count is None else str(count)


def step_line(steps, index, result):
    return (
        f"[{index + 1}/{len(steps)}] {steps[index]:<10} "
        f"{result.status:<4} "
        f"E={count_text(result.errors):<3} W={count_text(result.warnings):<3} "
        f"({int(result.elapsed)}s)"
    )


class StepProgress:
    def __init__(self, steps, results):
        self.steps = steps
        self.results = results
        self.first = 0
        self.live_lines = []

    def refresh(self, active, started_count):
        running = {item.index: item.started_at for item in active.values()}
        finished = []
        # Keep rows in selection order even when later steps finish first.
        while self.first < started_count and self.first not in running:
            result = self.results[self.first]
            finished.append(step_line(self.steps, self.first, result))
            if result.detail:
                finished.append(f"  {result.detail}")
            self.first += 1

        now = time.perf_counter()
        columns, rows = shutil.get_terminal_size()
        live_lines = []
        # Leave room for the cursor below the redrawable rows.
        for index in range(self.first, min(started_count, self.first + rows - 1)):
            result = self.results[index]
            if index in running:
                result = StepResult("RUN", now - running[index])
            live_lines.append(step_line(self.steps, index, result)[: columns - 1])

        if not finished and live_lines == self.live_lines:
            return

        if self.live_lines:
            sys.stdout.write(f"\r\x1b[{len(self.live_lines)}A\x1b[J")
        for line in finished + live_lines:
            sys.stdout.write(f"{line}\n")
        sys.stdout.flush()
        self.live_lines = live_lines


def run_steps(steps, commands, logdir, jobs):
    results = [StepResult("SKIP") for _ in steps]
    active = {}
    completed = Queue()
    next_index = 0
    failed = False
    progress = StepProgress(steps, results) if sys.stdout.isatty() else None

    with ThreadPoolExecutor(max_workers=jobs) as executor:
        while active or (next_index < len(steps) and not failed):
            # Consume completions before using any newly available slots.
            try:
                future = completed.get_nowait()
            except Empty:
                future = None

            if future is None and not failed and next_index < len(steps):
                step = steps[next_index]
                # Repeated --step entries share a working directory and log.
                if len(active) < jobs and all(
                    steps[item.index] != step for item in active.values()
                ):
                    started_at = time.perf_counter()
                    future = executor.submit(run_step, step, commands[step], logdir)
                    active[future] = ActiveStep(next_index, started_at)
                    future.add_done_callback(completed.put)
                    next_index += 1
                    continue
            if progress:
                progress.refresh(active, next_index)

            if future is None:
                try:
                    future = completed.get(timeout=0.1 if progress else None)
                except Empty:
                    continue

            index = active.pop(future).index
            result = future.result()
            results[index] = result
            failed = failed or result.status != "PASS"
            if progress:
                progress.refresh(active, next_index)
            else:
                print(step_line(steps, index, result), flush=True)
                if result.detail:
                    print(f"  {result.detail}", flush=True)

    return results, failed


def transfer_paths(scripts, key, step, parser):
    paths = scripts.get(key, [])
    if not isinstance(paths, list):
        parser.error(f"{step}.{key} must be a list of relative paths")
    result = []
    for value in paths:
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            parser.error(f"{step}.{key} contains an invalid path: {value!r}")
        path = PurePosixPath(value)
        if path.is_absolute() or not path.parts or ".." in path.parts:
            parser.error(f"{step}.{key} contains an invalid relative path: {value!r}")
        if path not in result:
            result.append(path)
    return result


def load_ssh_step(scripts, step, source_dir, parser):
    settings = scripts["ssh"]
    context = f"{step}.ssh"
    if not isinstance(settings, dict):
        parser.error(f"{context} must be a mapping with host and workdir")
    if settings.keys() - {"host", "workdir"}:
        parser.error(f"{context} accepts only host and workdir")

    host = settings.get("host")
    workdir = settings.get("workdir")
    if not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9_:][A-Za-z0-9_.:%-]*", host):
        parser.error(f"{context}.host must be a hostname or OpenSSH host alias")
    if not isinstance(workdir, str) or not workdir.startswith("/") or "\x00" in workdir:
        parser.error(f"{context}.workdir must be an absolute remote directory")

    return SSHStep(
        host, workdir, source_dir,
        transfer_paths(scripts, "inputs", step, parser),
        transfer_paths(scripts, "artifacts", step, parser),
    )


def init_config(argv):
    parser = argparse.ArgumentParser(
        prog=f"{Path(sys.argv[0]).name} init",
        description="Create a sample steps.yaml in the current directory.",
    )
    parser.parse_args(argv)

    config = Path("steps.yaml")
    try:
        with config.open("x", encoding="utf-8") as stream:
            stream.write(SAMPLE_CONFIG)
    except FileExistsError:
        parser.error(f"{config} already exists")
    except OSError as exc:
        parser.error(f"cannot create {config}: {exc}")

    print(f"Created {config}")
    return 0


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["init"]:
        return init_config(argv[1:])

    parser = argparse.ArgumentParser(epilog="Use 'pyflowrunner init' to create a sample steps.yaml.")
    parser.add_argument("config", type=Path, help="Path to the steps YAML file")
    parser.add_argument(
        "--step",
        help="Comma-separated step names (default: YAML file order)",
    )

    parser.add_argument(
        "-N", "--jobs", type=int, default=1, metavar="N",
        help="Maximum number of concurrent steps (default: 1)",
    )

    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("-N/--jobs must be a positive integer")

    try:
        import yaml
    except ImportError:
        parser.error(
            "PyYAML is required to read the steps YAML file. "
            "Run: python -m pip install -r requirements.txt"
        )

    config = args.config.absolute()
    try:
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        parser.error(f"cannot load {config}: {exc}")
    if not isinstance(settings, dict):
        parser.error(f"{config} must contain a mapping with output and command")

    output = settings.get("output")
    if not isinstance(output, str) or not output.strip():
        parser.error(f"output in {config} must be a directory path")

    variables = settings.get("cfg", {})
    if not isinstance(variables, dict) or not all(
        isinstance(name, str) and isinstance(value, (str, int, float, bool))
        for name, value in variables.items()
    ):
        parser.error(f"cfg in {config} must be a mapping of names to scalar values")

    step_configs = settings.get("command")
    if not isinstance(step_configs, dict) or not all(
        isinstance(name, str) and name.strip() and Path(name).name == name
        for name in step_configs
    ):
        parser.error(f"command in {config} must be a mapping keyed by step name")

    steps = (
        [step.strip() for step in args.step.split(",")]
        if args.step
        else list(step_configs)
    )
    commands = {}
    for step in steps:
        if step in commands:
            continue
        if step not in step_configs:
            parser.error(f"unknown step {step!r} in {config}")
        scripts = step_configs[step]
        if not isinstance(scripts, dict) or not all(
            isinstance(scripts.get(key), str) and scripts[key].strip()
            for key in ("run", "checker")
        ):
            parser.error(f"step {step!r} in {config} requires run and checker commands")

        commands[step] = {}
        if "ssh" in scripts:
            commands[step]["ssh"] = load_ssh_step(scripts, step, config.parent, parser)
        elif "inputs" in scripts or "artifacts" in scripts:
            parser.error(f"{step}.inputs and {step}.artifacts require ssh")

        for key in ("run", "checker"):
            try:
                script, *arguments = shlex.split(scripts[key])
                if not script:
                    raise ValueError("script path is empty")
                arguments = [Template(arg).substitute(variables) for arg in arguments]
            except KeyError as exc:
                parser.error(f"unknown cfg variable {exc.args[0]!r} in {step}.{key}")
            except ValueError as exc:
                parser.error(f"invalid command in {step}.{key}: {exc}")
            if "ssh" in commands[step]:
                remote_script = script if script.startswith("/") else f"./{script}"
                commands[step][key] = ["bash", "--", remote_script, *arguments]
            else:
                commands[step][key] = ["bash", str(config.parent / script), *arguments]

    logdir = config.parent / output
    try:
        logdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        parser.error(f"cannot create output directory {logdir}: {exc}")

    total_start = time.perf_counter()
    results, failed = run_steps(steps, commands, logdir, args.jobs)
    total_time = time.perf_counter() - total_start
    total_err = sum(result.errors or 0 for result in results)
    total_warn = sum(result.warnings or 0 for result in results)

    print()
    print("-" * 60)
    print(
        f"{'STEP':10} "
        f"{'RESULT':10} "
        f"{'ERR':5} "
        f"{'WARN':5} "
        f"{'TIME'}"
    )
    print("-" * 60)

    for step, result in zip(steps, results):
        elapsed = "-" if result.status == "SKIP" else f"{int(result.elapsed)}s"
        print(
            f"{step:10} "
            f"{result.status:10} "
            f"{count_text(result.errors):5} "
            f"{count_text(result.warnings):5} "
            f"{elapsed}"
        )

    print("-" * 60)

    print(
        f"TOTAL      "
        f"{'':10} "
        f"{total_err:5} "
        f"{total_warn:5} "
        f"{int(total_time)}s"
    )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
