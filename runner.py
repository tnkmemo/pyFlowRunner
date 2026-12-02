#!/usr/bin/env python
import argparse
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path
from string import Template


def run_with_progress(command, show_progress, **options):
    start = time.perf_counter()
    show_progress()

    with subprocess.Popen(command, **options) as process:
        while True:
            try:
                stdout, _ = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                show_progress()

    return process.returncode, stdout, time.perf_counter() - start


def run_script(command, logfile, show_progress, *, cwd):
    with open(logfile, "w") as f:
        rc, _, elapsed = run_with_progress(
            command, show_progress, cwd=cwd, stdout=f, stderr=subprocess.STDOUT
        )
    return rc, elapsed


def run_checker(command, show_progress, *, cwd):
    rc, stdout, elapsed = run_with_progress(
        command,
        show_progress,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    data = json.loads(stdout)

    return (
        rc,
        data["errors"],
        data["warnings"],
        elapsed,
    )


def main():

    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path, help="Path to the steps YAML file")
    parser.add_argument(
        "--step",
        help="Comma-separated step names (default: YAML file order)",
    )

    args = parser.parse_args()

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

    summary = []

    total_err = 0
    total_warn = 0

    total_start = time.perf_counter()
    interactive = sys.stdout.isatty()

    for idx, step in enumerate(steps, start=1):
        step_start = time.perf_counter()
        prefix = f"[{idx}/{len(steps)}] {step}"

        def show_progress():
            if interactive:
                elapsed_seconds = int(time.perf_counter() - step_start)
                print(
                    f"\r{prefix} running ({elapsed_seconds}s)",
                    end="",
                    flush=True,
                )

        scripts = commands[step]
        workdir = logdir / step
        try:
            workdir.mkdir(exist_ok=True)
        except OSError as exc:
            parser.error(f"cannot create working directory {workdir}: {exc}")
        run_log = workdir / f"runner.{step}.log"

        try:
            run_rc, run_time = run_script(
                scripts["run"], run_log, show_progress, cwd=workdir
            )
            if run_rc == 0:
                rc, err, warn, chk_time = run_checker(
                    scripts["checker"], show_progress, cwd=workdir
                )
        finally:
            if interactive:
                print("\r\x1b[K", end="", flush=True)

        if run_rc != 0:
            print(
                f"[{idx}/{len(steps)}] "
                f"{step:<10} FAIL-RUN ({int(run_time)}s)"
            )
            print(f"log: {run_log}")
            sys.exit(1)

        elapsed = run_time + chk_time

        total_err += err
        total_warn += warn

        status = "PASS" if rc == 0 else "FAIL"

        summary.append(
            (
                step,
                status,
                err,
                warn,
                elapsed,
            )
        )

        print(
            f"[{idx}/{len(steps)}] "
            f"{step:<10} "
            f"{status:<4} "
            f"E={err:<3} "
            f"W={warn:<3} "
            f"({int(elapsed)}s)"
        )

        if rc != 0:
            break

    total_time = time.perf_counter() - total_start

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

    for step, status, err, warn, elapsed in summary:
        print(
            f"{step:10} "
            f"{status:6} "
            f"{err:5} "
            f"{warn:5} "
            f"{int(elapsed)}s"
        )

    print("-" * 60)

    print(
        f"TOTAL      "
        f"{'':6} "
        f"{total_err:5} "
        f"{total_warn:5} "
        f"{int(total_time)}s"
    )


if __name__ == "__main__":
    main()
