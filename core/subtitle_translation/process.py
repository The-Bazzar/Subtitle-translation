from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Sequence

from .project_logging import log


_active_processes: set[subprocess.Popen] = set()
_active_processes_lock = threading.RLock()


@dataclass(frozen=True)
class CommandResult:
    args: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _pump_stream(
    pipe,
    sink_file,
    line_callback: Callable[[str], None] | None,
) -> None:
    try:
        for raw_line in iter(pipe.readline, b""):
            if sink_file is not None:
                sink_file.write(raw_line)
                sink_file.flush()
            if line_callback is not None:
                text_line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                try:
                    line_callback(text_line)
                except Exception as error:
                    log("DEBUG", f"Managed process stream callback error: {type(error).__name__}")
    except (OSError, ValueError) as error:
        log("DEBUG", f"Managed process stream pump ended: {type(error).__name__}")
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _feed_stdin(pipe, payload: bytes) -> None:
    try:
        pipe.write(payload)
        pipe.flush()
    except (OSError, ValueError) as error:
        log("DEBUG", f"Managed process stdin feed ended early: {type(error).__name__}")
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def run_command(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    label: str = "",
    timeout: float | None = None,
    stdout_path: str | Path | None = None,
    stderr_path: str | Path | None = None,
    on_stdout_line: Callable[[str], None] | None = None,
    on_stderr_line: Callable[[str], None] | None = None,
    stdin_text: str | None = None,
) -> CommandResult:
    command = tuple(str(arg) for arg in args)
    if label:
        log("INFO", f"{label}: starting {Path(command[0]).name}")
    log("DEBUG", f"Managed process argc={len(command)} timeout={timeout}")
    process: subprocess.Popen | None = None
    stdout_file = None
    stderr_file = None
    pump_threads: list[threading.Thread] = []
    try:
        process_kwargs: dict[str, object] = {}
        if os.name == "nt":
            process_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200
            )
        else:
            process_kwargs["start_new_session"] = True
        if stdin_text is not None:
            process_kwargs["stdin"] = subprocess.PIPE
        if stdout_path is not None:
            out_target = Path(stdout_path)
            out_target.parent.mkdir(parents=True, exist_ok=True)
            stdout_file = out_target.open("wb")
        if stderr_path is not None:
            err_target = Path(stderr_path)
            err_target.parent.mkdir(parents=True, exist_ok=True)
            stderr_file = err_target.open("wb")

        if on_stdout_line is not None:
            process_kwargs["stdout"] = subprocess.PIPE
        elif stdout_file is not None:
            process_kwargs["stdout"] = stdout_file

        if on_stderr_line is not None:
            process_kwargs["stderr"] = subprocess.PIPE
        elif stderr_file is not None:
            process_kwargs["stderr"] = stderr_file

        process = subprocess.Popen(
            list(command),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            **process_kwargs,
        )
        with _active_processes_lock:
            _active_processes.add(process)
        if stdin_text is not None and process.stdin is not None:
            t_in = threading.Thread(
                target=_feed_stdin,
                args=(process.stdin, stdin_text.encode("utf-8")),
                daemon=True,
            )
            t_in.start()
            pump_threads.append(t_in)
        if on_stdout_line is not None and process.stdout is not None:
            t_out = threading.Thread(
                target=_pump_stream,
                args=(process.stdout, stdout_file, on_stdout_line),
                daemon=True,
            )
            t_out.start()
            pump_threads.append(t_out)
        if on_stderr_line is not None and process.stderr is not None:
            t_err = threading.Thread(
                target=_pump_stream,
                args=(process.stderr, stderr_file, on_stderr_line),
                daemon=True,
            )
            t_err.start()
            pump_threads.append(t_err)
        returncode = int(process.wait() if timeout is None else process.wait(timeout=timeout))
    except subprocess.TimeoutExpired as error:
        if process is not None:
            terminate_process_tree(process)
            process.wait()
        for worker in pump_threads:
            worker.join(timeout=2.0)
        return CommandResult(command, 124, "", str(error))
    except KeyboardInterrupt:
        if process is not None:
            terminate_process_tree(process)
            process.wait()
        for worker in pump_threads:
            worker.join(timeout=2.0)
        raise
    except FileNotFoundError as error:
        log("ERROR", "Managed process executable was not found")
        return CommandResult(command, 127, "", type(error).__name__)
    except OSError as error:
        log("ERROR", f"Managed process could not start: {type(error).__name__}")
        return CommandResult(command, 1, "", type(error).__name__)
    finally:
        if process is not None:
            with _active_processes_lock:
                _active_processes.discard(process)
        for worker in pump_threads:
            worker.join(timeout=2.0)
        if stdout_file is not None:
            stdout_file.close()
        if stderr_file is not None:
            stderr_file.close()
    log("ERROR" if returncode else "DEBUG", f"Managed process finished: exit={returncode}")
    return CommandResult(command, returncode)


def terminate_process_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            )
            if result.returncode:
                process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError, OSError):
        try:
            process.kill()
        except OSError:
            # The process can exit between the poll and kill attempts.
            pass


def terminate_active_processes() -> None:
    """Terminate commands started by this process, including their child trees."""
    with _active_processes_lock:
        processes = tuple(_active_processes)
    for process in processes:
        terminate_process_tree(process)


def capture_command(
    args: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> CommandResult:
    command = tuple(str(arg) for arg in args)
    try:
        completed = subprocess.run(
            list(command),
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **({"timeout": timeout} if timeout is not None else {}),
        )
    except subprocess.TimeoutExpired as error:
        return CommandResult(command, 124, "", str(error))
    except FileNotFoundError as error:
        return CommandResult(command, 127, "", str(error))
    except OSError as error:
        return CommandResult(command, 1, "", str(error))
    return CommandResult(
        command,
        int(completed.returncode),
        completed.stdout or "",
        completed.stderr or "",
    )


def child_environment(config_values: Mapping[str, str] | None = None) -> dict[str, str]:
    environment = dict(os.environ)
    if config_values:
        for key, value in config_values.items():
            environment.setdefault(key, value)
    return environment
