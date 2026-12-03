#!/usr/bin/env python
import argparse
import json
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from string import Template
from typing import Optional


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


def run_step(step, scripts, logdir):
    start = time.perf_counter()
    workdir = logdir / step
    run_log = workdir / f"runner.{step}.log"

    try:
        workdir.mkdir(exist_ok=True)
        with run_log.open("w") as log:
            run = subprocess.run(
                scripts["run"], cwd=workdir, stdout=log, stderr=subprocess.STDOUT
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
            scripts["checker"], cwd=workdir, capture_output=True, text=True
        )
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


def main():

    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path, help="Path to the steps YAML file")
    parser.add_argument(
        "--step",
        help="Comma-separated step names (default: YAML file order)",
    )

    parser.add_argument(
        "-N", "--jobs", type=int, default=1, metavar="N",
        help="Maximum number of concurrent steps (default: 1)",
    )

    args = parser.parse_args()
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
        if step not in step_configs:
            parser.error(f"unknown step {step!r} in {config}")
        scripts = step_configs[step]
        if not isinstance(scripts, dict) or not all(
            isinstance(scripts.get(key), str) and scripts[key].strip()
            for key in ("run", "checker")
        ):
            parser.error(f"step {step!r} in {config} requires run and checker commands")

        commands[step] = {}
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
        f"{'RESULT':6} "
        f"{'ERR':5} "
        f"{'WARN':5} "
        f"{'TIME'}"
    )
    print("-" * 60)

    for step, result in zip(steps, results):
        elapsed = "-" if result.status == "SKIP" else f"{int(result.elapsed)}s"
        print(
            f"{step:10} "
            f"{result.status:6} "
            f"{count_text(result.errors):5} "
            f"{count_text(result.warnings):5} "
            f"{elapsed}"
        )

    print("-" * 60)

    print(
        f"TOTAL      "
        f"{'':6} "
        f"{total_err:5} "
        f"{total_warn:5} "
        f"{int(total_time)}s"
    )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
