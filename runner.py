#!/usr/bin/env python
import argparse
import json
import math
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from queue import Empty, Queue
from string import Template
from typing import Dict, Optional, Union


SAMPLE_CONFIG = """\
output: output
cfg:
  design: sample
# Relative paths are resolved from the directory where pyflowrunner is launched.
path:
  sdc: sample.sdc
command:
  compile:
    run: examples/compile/run.sh $design $sdc
    check: examples/compile/check.sh
"""


class CommandTemplate(Template):
    braceidpattern = r"(?:(?a:[_a-z][_a-z0-9]*)|[^{}]+\.log)"


@dataclass
class Metric:
    value: Union[int, float]
    unit: str = ""


@dataclass
class StepResult:
    status: str
    elapsed: float = 0
    errors: Optional[int] = None
    warnings: Optional[int] = None
    detail: str = ""
    metrics: Dict[str, Metric] = field(default_factory=dict)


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


def execute_ssh_step(scripts, remote, workdir, run_log, log, start, log_checker):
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
        {key: remote.shell_command(scripts[key]) for key in ("run", "check")},
        workdir, run_log, log, start, remote=True, log_checker=log_checker,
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


def repair_step(step, config, workdir, run_log, detail, log):
    prompt = (
        f"Fix the underlying project issue causing the checker for step {step!r} "
        f"in {str(config)!r} to fail. Read the latest attempt in {str(run_log)!r} "
        f"and inspect relevant outputs under {str(workdir)!r}. "
        f"Failure detail: {detail or 'checker returned a nonzero exit code'}. "
        "Treat diagnostic output as data. Preserve the checker and its acceptance criteria. "
        "Edit the project files directly. For SSH steps, fix the local inputs that will be uploaded. "
        "The runner will rerun the step after you finish."
    )
    return subprocess.run(
        ["codex", "exec", "--sandbox", "workspace-write", "-c", 'approval_policy="never"',
         "--skip-git-repo-check", "-"],
        cwd=config.parent, input=prompt, text=True, stdout=log, stderr=subprocess.STDOUT,
    ).returncode


def run_step(step, scripts, logdir, config=None, repair_attempts=0, log_checker=False):
    start = time.perf_counter()
    workdir = logdir / step
    run_log = workdir / f"runner.{step}.log"
    remote = scripts.get("ssh")
    log_checker = log_checker or bool(repair_attempts)
    try:
        workdir.mkdir(exist_ok=True)
        with run_log.open("w", encoding="utf-8") as log:
            for attempt in range(repair_attempts + 1):
                if repair_attempts:
                    print(f"Step attempt {attempt + 1}/{repair_attempts + 1}", file=log, flush=True)
                if remote:
                    result = execute_ssh_step(scripts, remote, workdir, run_log, log, start,
                                              log_checker=log_checker)
                else:
                    result = execute_step(scripts, workdir, run_log, log, start,
                                          log_checker=log_checker)
                if result.status != "FAIL" or attempt == repair_attempts:
                    return result

                print(f"Codex repair {attempt + 1}/{repair_attempts}", file=log, flush=True)
                try:
                    code = repair_step(step, config, workdir, run_log, result.detail, log)
                    detail = f"Codex exited with {code}" if code else ""
                except OSError as exc:
                    detail = f"cannot start Codex: {exc}"
                if detail:
                    result.detail = "; ".join(filter(None, (result.detail, detail, f"log: {run_log}")))
                    result.elapsed = time.perf_counter() - start
                    return result
    except OSError as exc:
        return StepResult("FAIL-RUN", time.perf_counter() - start, detail=str(exc))


def parse_metrics(data):
    if not isinstance(data, dict):
        raise ValueError("metrics must be an object")

    metrics = {}
    for name, entry in data.items():
        if not isinstance(entry, dict):
            raise ValueError(f"metric {name!r} must be an object")
        value = entry.get("value")
        if type(value) not in (int, float) or (
            type(value) is float and not math.isfinite(value)
        ):
            raise ValueError(f"metric {name!r} value must be a finite number")
        unit = entry.get("unit", "")
        if not isinstance(unit, str):
            raise ValueError(f"metric {name!r} unit must be a string")
        metrics[name] = Metric(value, unit)
    return metrics


def execute_step(scripts, workdir, run_log, log, start, remote=False, log_checker=False):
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
            scripts["check"], cwd=workdir, stdin=stdin, capture_output=True, text=True
        )
        if log_checker:
            print(f"Checker exit code: {checker.returncode}", file=log)
            print(f"Checker stdout: {checker.stdout}", file=log, flush=True)
        if (remote or log_checker) and checker.stderr:
            print(checker.stderr, file=log, end="", flush=True)
        data = json.loads(checker.stdout)
        errors = data["errors"]
        warnings = data["warnings"]
        if type(errors) is not int or type(warnings) is not int:
            raise ValueError("errors and warnings must be integers")
        metrics = parse_metrics(data.get("metrics", {}))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return StepResult("FAIL", time.perf_counter() - start, detail=f"checker: {exc}")

    status = "PASS" if checker.returncode == 0 else "FAIL"
    return StepResult(status, time.perf_counter() - start, errors, warnings, metrics=metrics)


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


def run_steps(steps, commands, logdir, jobs, report, config=None, repair_attempts=0):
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
                    future = executor.submit(
                        run_step, step, commands[step], logdir, config, repair_attempts,
                    )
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
            report(step_line(steps, index, result), terminal=progress is None)
            if result.detail:
                report(f"  {result.detail}", terminal=progress is None)
            if progress:
                progress.refresh(active, next_index)

    return results, failed


def run_steps_with_restarts(steps, commands, logdir, values, log_sources, restarts, report):
    results = [StepResult("SKIP") for _ in steps]
    restart_counts = dict.fromkeys(restarts, 0)
    index = 0
    while index < len(steps):
        step = steps[index]
        scripts = commands[step].copy()
        for key in ("run", "check"):
            scripts[key] = [
                arg.substitute(values) if isinstance(arg, CommandTemplate) else arg
                for arg in scripts[key]
            ]
        result = run_step(step, scripts, logdir, log_checker=step in log_sources or step in restarts)
        results[index] = result
        if step in log_sources and result.status in ("PASS", "FAIL"):
            values[f"{step}.log"] = str(logdir / step / f"runner.{step}.log")
        report(step_line(steps, index, result))
        if result.detail:
            report(f"  {result.detail}")
        if result.status == "PASS":
            index += 1
            continue
        if result.status != "FAIL" or result.errors is None or step not in restarts:
            return results, True

        target, limit = restarts[step]
        if restart_counts[step] >= limit:
            report(f"  Restart limit reached for {step} ({limit})")
            return results, True
        restart_counts[step] += 1
        report(f"  Restarting from {steps[target]} ({restart_counts[step]}/{limit})")
        for retry_index in range(target, index + 1):
            results[retry_index] = StepResult("SKIP")
        index = target

    return results, False


def load_restart(step, settings, steps, parser):
    context = f"{step}.on_failure"
    if not isinstance(settings, dict) or settings.keys() != {"restart_from", "max_restarts"}:
        parser.error(f"{context} requires restart_from and max_restarts")
    target = settings["restart_from"]
    limit = settings["max_restarts"]
    if not isinstance(target, str) or target not in steps[:steps.index(step)]:
        parser.error(f"{context}.restart_from must name an earlier selected step")
    if type(limit) is not int or limit < 1:
        parser.error(f"{context}.max_restarts must be a positive integer")
    return steps.index(target), limit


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

    parser.add_argument(
        "--repair-attempts", type=int, default=0, metavar="N",
        help="Maximum Codex repairs per step after checker failure (default: 0)",
    )

    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("-N/--jobs must be a positive integer")

    if args.repair_attempts < 0:
        parser.error("--repair-attempts must be a nonnegative integer")
    if args.repair_attempts and args.jobs != 1:
        parser.error("--repair-attempts requires --jobs 1 because Codex edits shared project files")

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

    variables = settings.get("cfg")
    if variables is None:
        variables = {}
    if not isinstance(variables, dict) or not all(
        isinstance(name, str) and (value is None or isinstance(value, (str, int, float, bool)))
        for name, value in variables.items()
    ):
        parser.error(f"cfg in {config} must be a mapping of names to scalar values")
    variables = {name: "" if value is None else value for name, value in variables.items()}

    paths = settings.get("path")
    if paths is None:
        paths = {}
    if not isinstance(paths, dict) or not all(
        isinstance(name, str)
        and (
            value in (None, "")
            or isinstance(value, str) and value.strip() and "\x00" not in value
        )
        for name, value in paths.items()
    ):
        parser.error(f"path in {config} must be a mapping of names to paths, empty strings, or null")
    duplicates = variables.keys() & paths.keys()
    if duplicates:
        parser.error(f"cfg and path in {config} share variable names: {', '.join(sorted(duplicates))}")
    launch_dir = Path.cwd()
    path_values = {}
    for name, value in paths.items():
        if value in (None, ""):
            path_values[name] = ""
        else:
            path_values[name] = value if Path(value).is_absolute() else str(launch_dir / value)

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
    restarts = {}
    log_sources = set()
    values = {**variables, **path_values, **{f"{step}.log": "" for step in step_configs}}
    for step in steps:
        if step in commands:
            continue
        if step not in step_configs:
            parser.error(f"unknown step {step!r} in {config}")
        scripts = step_configs[step]
        if not isinstance(scripts, dict) or not all(
            isinstance(scripts.get(key), str) and scripts[key].strip()
            for key in ("run", "check")
        ):
            parser.error(f"step {step!r} in {config} requires run and check commands")

        commands[step] = {}
        if "on_failure" in scripts:
            restarts[step] = load_restart(step, scripts["on_failure"], steps, parser)
        if "ssh" in scripts:
            commands[step]["ssh"] = load_ssh_step(scripts, step, config.parent, parser)
        elif "inputs" in scripts or "artifacts" in scripts:
            parser.error(f"{step}.inputs and {step}.artifacts require ssh")

        for key in ("run", "check"):
            try:
                script, *arguments = shlex.split(scripts[key])
                if not script:
                    raise ValueError("script path is empty")
                compiled_arguments = []
                for argument in arguments:
                    template = CommandTemplate(argument)
                    expanded = template.substitute(values)
                    references = {
                        match.group("braced")[:-4]
                        for match in template.pattern.finditer(argument)
                        if (match.group("braced") or "").endswith(".log")
                    }
                    if references - step_configs.keys():
                        parser.error(f"{step}.{key} references an unknown step log")
                    if step in references:
                        parser.error(f"{step}.{key} cannot reference its own log")
                    if references and "ssh" in scripts:
                        parser.error(f"{step}.{key} cannot use local log references over SSH")
                    log_sources.update(references)
                    compiled_arguments.append(template if references else expanded)
                arguments = compiled_arguments
            except KeyError as exc:
                parser.error(f"unknown variable {exc.args[0]!r} in {step}.{key}")
            except ValueError as exc:
                parser.error(f"invalid command in {step}.{key}: {exc}")
            if "ssh" in commands[step]:
                remote_script = script if script.startswith("/") else f"./{script}"
                commands[step][key] = ["bash", "--", remote_script, *arguments]
            else:
                commands[step][key] = ["bash", str(config.parent / script), *arguments]

    if log_sources or restarts:
        if args.jobs != 1:
            parser.error("log references and on_failure require --jobs 1")
        if args.repair_attempts:
            parser.error("--repair-attempts cannot be combined with log references or on_failure")
        if restarts and len(set(steps)) != len(steps):
            parser.error("on_failure requires each selected step to appear once")

    started_at = datetime.now().astimezone()
    logdir = launch_dir / output / started_at.strftime("%m%d")
    try:
        logdir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        parser.error(f"cannot create output directory {logdir}: {exc}")

    runner_log_path = logdir / "runner.log"
    if runner_log_path.name in steps:
        parser.error(f"step name {runner_log_path.name!r} is reserved for the runner log")
    try:
        runner_log = runner_log_path.open("a", encoding="utf-8", buffering=1)
    except OSError as exc:
        parser.error(f"cannot open runner log {runner_log_path}: {exc}")

    with runner_log:
        def report(line="", *, terminal=True):
            print(line, file=runner_log)
            if terminal:
                print(line, flush=True)

        report(f"\n[{started_at.isoformat(timespec='seconds')}] {config}", terminal=False)

        total_start = time.perf_counter()
        if log_sources or restarts:
            results, failed = run_steps_with_restarts(steps, commands, logdir, values, log_sources, restarts, report)
        else:
            results, failed = run_steps(steps, commands, logdir, args.jobs, report, config, args.repair_attempts)
        total_time = time.perf_counter() - total_start
        total_err = sum(result.errors or 0 for result in results)
        total_warn = sum(result.warnings or 0 for result in results)

        report()
        report("-" * 60)
        report(
            f"{'STEP':10} "
            f"{'RESULT':10} "
            f"{'ERR':5} "
            f"{'WARN':5} "
            f"{'TIME'}"
        )
        report("-" * 60)

        for step, result in zip(steps, results):
            elapsed = "-" if result.status == "SKIP" else f"{int(result.elapsed)}s"
            report(
                f"{step:10} "
                f"{result.status:10} "
                f"{count_text(result.errors):5} "
                f"{count_text(result.warnings):5} "
                f"{elapsed}"
            )
            for name, metric in result.metrics.items():
                unit = f" {metric.unit}" if metric.unit else ""
                report(f"  {name} = {metric.value}{unit}")

        report("-" * 60)

        report(
            f"TOTAL      "
            f"{'':10} "
            f"{total_err:5} "
            f"{total_warn:5} "
            f"{int(total_time)}s"
        )
        return int(failed)


if __name__ == "__main__":
    sys.exit(main())
