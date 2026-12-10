"""Isolated Docker-based code execution sandbox for Interview Coding questions.

Security guarantees:
- Never executes user code directly inside FastAPI or via host exec()/subprocess.
- Runs ephemeral containers with ``--network=none``, CPU/memory/PID limits,
  ``--read-only`` root filesystem, ``--cap-drop=ALL``, ``--security-opt=no-new-privileges``,
  and non-root user (``65534:65534``).
- Mounts ONLY a temporary directory containing the user's source and test inputs
  read-only (``:ro``); no host Docker socket, ``.env``, secrets, or project files.
- Raises ``SandboxUnavailableError`` if Docker is unavailable — never falls back
  to unsafe host execution.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SUPPORTED_LANGUAGES = ("python", "java")
SANDBOX_MODES = ("disabled", "docker", "remote_worker")
DEFAULT_PYTHON_IMAGE = "python:3.13.13-slim"
DEFAULT_JAVA_IMAGE = "eclipse-temurin:17-jdk-alpine"

MAX_SOURCE_BYTES = 50_000
MAX_OUTPUT_BYTES = 16_384
DEFAULT_TIMEOUT_SECONDS = 3.0
COMPILE_TIMEOUT_SECONDS = 12.0
CONTAINER_GRACE_SECONDS = 10.0

CONTAINER_MEMORY = "256m"
CONTAINER_CPUS = "1"
CONTAINER_PIDS_LIMIT = "64"
CONTAINER_USER = "65534:65534"

_PYTHON_HARNESS = r"""
import json, os, selectors, subprocess, sys, time

try:
    import resource
except ImportError:
    resource = None

def _limit_child():
    if resource is None:
        return
    for rlimit, val in (
        (getattr(resource, "RLIMIT_AS", None), 256 * 1024 * 1024),
        (getattr(resource, "RLIMIT_FSIZE", None), 1024 * 1024),
    ):
        if rlimit is None:
            continue
        try:
            soft, hard = resource.getrlimit(rlimit)
            cap = val if hard < 0 else min(val, hard)
            resource.setrlimit(rlimit, (cap, cap))
        except Exception:
            pass

with open("/workspace/tests.json", "r", encoding="utf-8") as f:
    tests = json.load(f)

timeout_s = float(tests["timeout_s"])
max_out = int(tests["max_out"])
results = []

for idx, tc in enumerate(tests["cases"]):
    t0 = time.monotonic()
    kwargs = {"preexec_fn": _limit_child} if os.name != "nt" else {}
    proc = subprocess.Popen(
        [sys.executable, "-I", "/workspace/Main.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd="/tmp",
        **kwargs,
    )
    try:
        if proc.stdin is not None:
            try:
                proc.stdin.write((tc["input"] or "").encode("utf-8"))
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except Exception:
                    pass

        sel = selectors.DefaultSelector()
        out_chunks, err_chunks = [], []
        out_len = err_len = 0
        for stream, buf_id in ((proc.stdout, "out"), (proc.stderr, "err")):
            if stream is not None:
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, selectors.EVENT_READ, buf_id)

        deadline = t0 + timeout_s
        timed_out = False
        output_exceeded = False

        while sel.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = sel.select(timeout=remaining)
            if not events:
                timed_out = True
                break
            for key, _ in events:
                chunk = key.fileobj.read(4096)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    out_len += len(chunk)
                    if out_len > max_out:
                        output_exceeded = True
                        break
                    out_chunks.append(chunk)
                else:
                    err_len += len(chunk)
                    if err_len > max_out:
                        output_exceeded = True
                        break
                    err_chunks.append(chunk)
            if output_exceeded:
                break

        sel.close()
        if timed_out or output_exceeded:
            proc.kill()
            proc.wait()
        else:
            try:
                proc.wait(timeout=max(0.05, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                timed_out = True
                proc.kill()
                proc.wait()

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        stdout_text = b"".join(out_chunks).decode("utf-8", errors="replace")
        stderr_text = b"".join(err_chunks).decode("utf-8", errors="replace")
        if timed_out:
            results.append({
                "index": idx,
                "returncode": -1,
                "stdout": stdout_text[:max_out],
                "stderr": "Time limit exceeded",
                "timed_out": True,
                "elapsed_ms": elapsed_ms,
            })
        elif output_exceeded:
            results.append({
                "index": idx,
                "returncode": -1,
                "stdout": stdout_text[:max_out],
                "stderr": "Output limit exceeded (max 16384 bytes)",
                "timed_out": False,
                "elapsed_ms": elapsed_ms,
            })
        else:
            results.append({
                "index": idx,
                "returncode": int(proc.returncode or 0),
                "stdout": stdout_text[:max_out],
                "stderr": stderr_text[:max_out],
                "timed_out": False,
                "elapsed_ms": elapsed_ms,
            })
    except Exception as exc:
        try:
            proc.kill()
            proc.wait()
        except Exception:
            pass
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        results.append({
            "index": idx,
            "returncode": -1,
            "stdout": "",
            "stderr": f"Runner error: {type(exc).__name__}",
            "timed_out": False,
            "elapsed_ms": elapsed_ms,
        })

print(json.dumps({"compiled": True, "compile_error": "", "results": results}))
"""


class SandboxError(RuntimeError):
    """Base error for code sandbox failures."""


class SandboxUnavailableError(SandboxError):
    """Raised when the Docker sandbox daemon or image is unavailable."""


def sandbox_mode() -> str:
    """Return configured coding sandbox mode: disabled | docker | remote_worker."""
    raw = os.getenv("CODE_SANDBOX_MODE", "").strip().lower()
    if raw:
        if raw not in SANDBOX_MODES:
            raise SandboxUnavailableError(f"Invalid CODE_SANDBOX_MODE: {raw}")
        return raw
    # Safe default: disabled on Render unless a remote worker or explicit mode is configured.
    if os.getenv("RENDER", "").strip().lower() in ("1", "true", "yes"):
        return "disabled"
    return "docker"


def is_coding_enabled() -> bool:
    mode = sandbox_mode()
    if mode == "docker":
        return True
    if mode == "remote_worker":
        return bool(os.getenv("E2B_API_KEY", "").strip() and os.getenv("E2B_TEMPLATE_ID", "").strip())
    return False


@dataclass(frozen=True)
class TestCaseResult:
    index: int
    passed: bool
    actual_output: str
    expected_output: str
    error: str
    timed_out: bool
    elapsed_ms: int
    input_preview: str | None = None


@dataclass(frozen=True)
class ExecutionResult:
    language: str
    execution_status: str  # passed | failed | compilation_error | runtime_error | timeout
    passed_tests: int
    total_tests: int
    execution_time_ms: int
    compile_error: str
    runtime_error: str
    case_results: list[TestCaseResult]


def normalize_output(text: str | None) -> str:
    if not text:
        return ""
    lines = [line.rstrip() for line in text.replace("\r\n", "\n").split("\n")]
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def _docker_bin() -> str:
    docker_exe = shutil.which("docker")
    if not docker_exe:
        raise SandboxUnavailableError(
            "Docker CLI is not installed; secure code execution sandbox is unavailable."
        )
    return docker_exe


def _base_docker_args(container_name: str, workspace_dir: Path) -> list[str]:
    return [
        _docker_bin(),
        "run",
        "--rm",
        "--name",
        container_name,
        "--network=none",
        f"--cpus={CONTAINER_CPUS}",
        f"--memory={CONTAINER_MEMORY}",
        f"--memory-swap={CONTAINER_MEMORY}",
        f"--pids-limit={CONTAINER_PIDS_LIMIT}",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=64m",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        f"--user={CONTAINER_USER}",
        "-e",
        "HOME=/tmp",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-v",
        f"{workspace_dir}:/workspace:ro",
    ]


def _force_remove_container(container_name: str) -> None:
    try:
        subprocess.run(
            [_docker_bin(), "rm", "-f", container_name],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def _run_docker_command(args: list[str], container_name: str, total_timeout_s: float) -> subprocess.CompletedProcess:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=total_timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired:
        _force_remove_container(container_name)
        raise
    except OSError as exc:
        raise SandboxUnavailableError(f"Failed to invoke Docker sandbox: {exc}") from exc

    stderr_lower = (proc.stderr or "").lower()
    if proc.returncode in (125, 126, 127) and (
        "daemon" in stderr_lower
        or "pipe" in stderr_lower
        or "connect" in stderr_lower
        or "cannot find the file" in stderr_lower
        or "unable to find image" in stderr_lower
        or "pull access denied" in stderr_lower
    ):
        raise SandboxUnavailableError(
            "Docker execution sandbox is not running or required language image is unavailable."
        )
    return proc


def _build_result_from_cases(
    language: str,
    test_cases: list[dict[str, Any]],
    raw_cases: list[dict[str, Any]],
    include_inputs: bool,
) -> ExecutionResult:
    case_results: list[TestCaseResult] = []
    passed = 0
    total_ms = 0
    saw_timeout = False
    saw_runtime_error = False
    first_runtime_error = ""

    for idx, tc in enumerate(test_cases):
        raw = raw_cases[idx] if idx < len(raw_cases) else {}
        timed_out = bool(raw.get("timed_out"))
        rc = int(raw.get("returncode", -1))
        stdout = (raw.get("stdout") or "")[:MAX_OUTPUT_BYTES]
        stderr = (raw.get("stderr") or "")[:MAX_OUTPUT_BYTES]
        elapsed_ms = int(raw.get("elapsed_ms", 0))
        total_ms += elapsed_ms

        actual_norm = normalize_output(stdout)
        expected_norm = normalize_output(tc["expected_output"])
        ok = (not timed_out) and rc == 0 and actual_norm == expected_norm
        if ok:
            passed += 1
        if timed_out:
            saw_timeout = True
        elif rc != 0:
            saw_runtime_error = True
            if not first_runtime_error:
                first_runtime_error = stderr.strip() or f"Exited with status {rc}"

        case_results.append(
            TestCaseResult(
                index=idx,
                passed=ok,
                actual_output=actual_norm,
                expected_output=expected_norm if include_inputs else "",
                error=(
                    "Time limit exceeded"
                    if timed_out
                    else (stderr.strip() if rc != 0 else "")
                ),
                timed_out=timed_out,
                elapsed_ms=elapsed_ms,
                input_preview=tc["input"] if include_inputs else None,
            )
        )

    total = len(test_cases)
    if saw_timeout and passed < total:
        status = "timeout"
    elif saw_runtime_error and passed < total:
        status = "runtime_error"
    elif passed == total:
        status = "passed"
    else:
        status = "failed"

    return ExecutionResult(
        language=language,
        execution_status=status,
        passed_tests=passed,
        total_tests=total,
        execution_time_ms=total_ms,
        compile_error="",
        runtime_error=first_runtime_error,
        case_results=case_results,
    )


def _execute_python_docker(
    source_code: str,
    test_cases: list[dict[str, Any]],
    timeout_seconds: float,
    include_inputs: bool,
) -> ExecutionResult:
    image = os.getenv("CODE_SANDBOX_PYTHON_IMAGE", DEFAULT_PYTHON_IMAGE)
    container_name = f"careernova-py-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="careernova_py_") as tmp:
        ws = Path(tmp)
        (ws / "Main.py").write_text(source_code, encoding="utf-8", newline="\n")
        (ws / "_runner.py").write_text(_PYTHON_HARNESS, encoding="utf-8", newline="\n")
        (ws / "tests.json").write_text(
            json.dumps({
                "timeout_s": timeout_seconds,
                "max_out": MAX_OUTPUT_BYTES,
                "cases": [{"input": tc["input"]} for tc in test_cases],
            }),
            encoding="utf-8",
            newline="\n",
        )
        args = _base_docker_args(container_name, ws) + [image, "python3", "-I", "/workspace/_runner.py"]
        total_timeout = max(CONTAINER_GRACE_SECONDS, timeout_seconds * max(len(test_cases), 1) + CONTAINER_GRACE_SECONDS)
        try:
            proc = _run_docker_command(args, container_name, total_timeout)
        except subprocess.TimeoutExpired:
            return ExecutionResult(
                language="python",
                execution_status="timeout",
                passed_tests=0,
                total_tests=len(test_cases),
                execution_time_ms=int(timeout_seconds * 1000),
                compile_error="",
                runtime_error="Execution timed out.",
                case_results=[
                    TestCaseResult(
                        index=i,
                        passed=False,
                        actual_output="",
                        expected_output=normalize_output(tc["expected_output"]) if include_inputs else "",
                        error="Time limit exceeded",
                        timed_out=True,
                        elapsed_ms=int(timeout_seconds * 1000),
                        input_preview=tc["input"] if include_inputs else None,
                    )
                    for i, tc in enumerate(test_cases)
                ],
            )

        if proc.returncode != 0 or not (proc.stdout or "").strip():
            err = (proc.stderr or "Sandbox execution failed").strip()[:MAX_OUTPUT_BYTES]
            raise SandboxUnavailableError(f"Python sandbox failed: {err}")

        payload = json.loads(proc.stdout)
        return _build_result_from_cases("python", test_cases, payload.get("results", []), include_inputs)


def _execute_java_docker(
    source_code: str,
    test_cases: list[dict[str, Any]],
    timeout_seconds: float,
    include_inputs: bool,
) -> ExecutionResult:
    image = os.getenv("CODE_SANDBOX_JAVA_IMAGE", DEFAULT_JAVA_IMAGE)
    nonce = _new_nonce()
    container_name = f"careernova-java-{nonce}"
    with tempfile.TemporaryDirectory(prefix="careernova_java_") as tmp:
        ws = Path(tmp)
        (ws / "Main.java").write_text(source_code, encoding="utf-8", newline="\n")
        for i, tc in enumerate(test_cases):
            (ws / f"in_{i}.txt").write_text(tc["input"], encoding="utf-8", newline="\n")

        (ws / "_run.sh").write_text(
            _java_script(len(test_cases), timeout_seconds, work_dir="/workspace", nonce=nonce),
            encoding="utf-8",
            newline="\n",
        )

        args = _base_docker_args(container_name, ws) + [image, "sh", "/workspace/_run.sh"]
        total_timeout = max(
            CONTAINER_GRACE_SECONDS + COMPILE_TIMEOUT_SECONDS,
            COMPILE_TIMEOUT_SECONDS + timeout_seconds * max(len(test_cases), 1) + CONTAINER_GRACE_SECONDS,
        )
        t0 = time.monotonic()
        try:
            proc = _run_docker_command(args, container_name, total_timeout)
        except subprocess.TimeoutExpired:
            return _timeout_result("java", test_cases, timeout_seconds, include_inputs)
        elapsed_total = int((time.monotonic() - t0) * 1000)

        out = proc.stdout or ""
        comp_marker = f"__CN_{nonce}_COMPILE_ERROR__"
        case0_marker = f"__CN_{nonce}_CASE_0__"
        if proc.returncode != 0 and comp_marker not in out and case0_marker not in out:
            err = (proc.stderr or "Java sandbox failed").strip()[:MAX_OUTPUT_BYTES]
            raise SandboxUnavailableError(f"Java sandbox failed: {err}")

        return _parse_java_output(out, test_cases, elapsed_total, include_inputs, nonce=nonce)


E2B_SANDBOX_TIMEOUT_SECONDS = 30
E2B_JAVA_BIN = "/opt/java/openjdk/bin"


def _new_nonce() -> str:
    return uuid.uuid4().hex[:12]


def _load_e2b():
    """Lazy-import E2B SDK so Windows local Docker mode never loads _pyqwest.pyd."""
    try:
        from e2b import Sandbox
        from e2b.exceptions import TimeoutException
        from e2b.sandbox.commands.command_handle import CommandExitException
        return Sandbox, TimeoutException, CommandExitException
    except Exception as exc:
        raise SandboxUnavailableError(
            "E2B SDK is not available in this environment."
        ) from exc


def _java_script(
    test_count: int,
    timeout_seconds: float,
    *,
    work_dir: str,
    java_bin: str = "",
    nonce: str,
) -> str:
    prefix = f"{java_bin}/" if java_bin else ""
    timeout_int = max(1, int(round(timeout_seconds)))
    lines = [
        f"{prefix}javac -encoding UTF-8 -d /tmp {work_dir}/Main.java 2>/tmp/compile.err",
        "if [ $? -ne 0 ]; then",
        f"  echo '__CN_{nonce}_COMPILE_ERROR__'",
        "  head -c 16384 /tmp/compile.err",
        "  exit 0",
        "fi",
    ]
    for i in range(test_count):
        lines.extend([
            f"echo '__CN_{nonce}_CASE_{i}__'",
            f"timeout {timeout_int} {prefix}java -Xmx128m -cp /tmp Main < {work_dir}/in_{i}.txt > /tmp/out_{i}.txt 2> /tmp/err_{i}.txt",
            "rc=$?",
            f"echo \"__CN_{nonce}_RC__:$rc\"",
            f"echo '__CN_{nonce}_STDOUT__'",
            f"head -c {MAX_OUTPUT_BYTES} /tmp/out_{i}.txt",
            "echo ''",
            f"echo '__CN_{nonce}_STDERR__'",
            f"head -c {MAX_OUTPUT_BYTES} /tmp/err_{i}.txt",
            "echo ''",
        ])
    return "\n".join(lines) + "\n"


def _parse_java_output(
    out: str,
    test_cases: list[dict[str, Any]],
    elapsed_total: int,
    include_inputs: bool,
    *,
    nonce: str,
) -> ExecutionResult:
    comp_marker = f"__CN_{nonce}_COMPILE_ERROR__"
    if comp_marker in out:
        comp_err = out.split(comp_marker, 1)[1].strip()[:MAX_OUTPUT_BYTES]
        return ExecutionResult(
            language="java",
            execution_status="compilation_error",
            passed_tests=0,
            total_tests=len(test_cases),
            execution_time_ms=elapsed_total,
            compile_error=comp_err or "Compilation failed.",
            runtime_error="",
            case_results=[
                TestCaseResult(
                    index=i,
                    passed=False,
                    actual_output="",
                    expected_output=normalize_output(tc["expected_output"]) if include_inputs else "",
                    error="Compilation error",
                    timed_out=False,
                    elapsed_ms=0,
                    input_preview=tc["input"] if include_inputs else None,
                )
                for i, tc in enumerate(test_cases)
            ],
        )

    raw_cases: list[dict[str, Any]] = []
    per_case_ms = max(1, elapsed_total // max(len(test_cases), 1))
    rc_marker = f"__CN_{nonce}_RC__:"
    stdout_marker = f"__CN_{nonce}_STDOUT__"
    stderr_marker = f"__CN_{nonce}_STDERR__"
    for i in range(len(test_cases)):
        marker = f"__CN_{nonce}_CASE_{i}__"
        next_marker = f"__CN_{nonce}_CASE_{i + 1}__"
        section = out.split(marker, 1)[1] if marker in out else ""
        if next_marker in section:
            section = section.split(next_marker, 1)[0]
        rc = 1
        if rc_marker in section:
            try:
                rc_line = section.split(rc_marker, 1)[1].splitlines()[0].strip()
                rc = int(rc_line)
            except ValueError:
                rc = 1
        stdout_part = ""
        stderr_part = ""
        if stdout_marker in section and stderr_marker in section:
            after_out = section.split(stdout_marker, 1)[1]
            stdout_part, stderr_part = after_out.split(stderr_marker, 1)
        timed_out = rc in (124, 143)
        raw_cases.append({
            "index": i,
            "returncode": rc,
            "stdout": stdout_part.strip("\r\n"),
            "stderr": "Time limit exceeded" if timed_out else stderr_part.strip("\r\n"),
            "timed_out": timed_out,
            "elapsed_ms": per_case_ms,
        })
    return _build_result_from_cases("java", test_cases, raw_cases, include_inputs)


def _timeout_result(
    language: str,
    test_cases: list[dict[str, Any]],
    timeout_seconds: float,
    include_inputs: bool,
) -> ExecutionResult:
    return ExecutionResult(
        language=language,
        execution_status="timeout",
        passed_tests=0,
        total_tests=len(test_cases),
        execution_time_ms=int(timeout_seconds * 1000),
        compile_error="",
        runtime_error="Execution timed out.",
        case_results=[
            TestCaseResult(
                index=i,
                passed=False,
                actual_output="",
                expected_output=normalize_output(tc["expected_output"]) if include_inputs else "",
                error="Time limit exceeded",
                timed_out=True,
                elapsed_ms=int(timeout_seconds * 1000),
                input_preview=tc["input"] if include_inputs else None,
            )
            for i, tc in enumerate(test_cases)
        ],
    )


def _execute_e2b(
    language: str,
    source_code: str,
    test_cases: list[dict[str, Any]],
    timeout_seconds: float,
    include_inputs: bool,
) -> ExecutionResult:
    api_key = os.getenv("E2B_API_KEY", "").strip()
    template_id = os.getenv("E2B_TEMPLATE_ID", "").strip()
    if not api_key or not template_id:
        raise SandboxUnavailableError(
            "E2B sandbox credentials or template ID are not configured."
        )

    if language == "python":
        cmd_timeout = max(10.0, timeout_seconds * max(len(test_cases), 1) + 5.0)
    else:
        cmd_timeout = max(
            COMPILE_TIMEOUT_SECONDS + 5.0,
            COMPILE_TIMEOUT_SECONDS + timeout_seconds * max(len(test_cases), 1) + 5.0,
        )
    sandbox_ttl = max(E2B_SANDBOX_TIMEOUT_SECONDS, int(cmd_timeout + 15))

    Sandbox, TimeoutException, CommandExitException = _load_e2b()
    try:
        sbx = Sandbox.create(
            template=template_id,
            timeout=sandbox_ttl,
            allow_internet_access=False,
            network={"deny_out": ["0.0.0.0/0"]},
        )
    except SandboxUnavailableError:
        raise
    except Exception as exc:
        raise SandboxUnavailableError(
            f"Failed to start E2B execution sandbox: {type(exc).__name__}"
        ) from exc

    try:
        if language == "python":
            runner_code = _PYTHON_HARNESS.replace("/workspace/", "/tmp/")
            sbx.files.write("/tmp/Main.py", source_code)
            sbx.files.write("/tmp/_runner.py", runner_code)
            sbx.files.write(
                "/tmp/tests.json",
                json.dumps({
                    "timeout_s": timeout_seconds,
                    "max_out": MAX_OUTPUT_BYTES,
                    "cases": [{"input": tc["input"]} for tc in test_cases],
                }),
            )
            try:
                res = sbx.commands.run(
                    "python3 -I /tmp/_runner.py",
                    timeout=cmd_timeout,
                    request_timeout=cmd_timeout + 10.0,
                    envs={},
                )
            except TimeoutException:
                return _timeout_result("python", test_cases, timeout_seconds, include_inputs)
            except CommandExitException as exc:
                raise SandboxUnavailableError(
                    f"E2B Python execution failed (exit {exc.exit_code})."
                ) from exc
            except Exception as exc:
                raise SandboxUnavailableError(
                    f"E2B Python execution failed: {type(exc).__name__}"
                ) from exc

            try:
                payload = json.loads(res.stdout or "")
            except json.JSONDecodeError as exc:
                raise SandboxUnavailableError("E2B Python sandbox returned invalid output.") from exc
            return _build_result_from_cases("python", test_cases, payload.get("results", []), include_inputs)

        # Java 17 inside E2B template (/opt/java/openjdk/bin) with per-run UUID nonce markers.
        nonce = _new_nonce()
        sbx.files.write("/tmp/Main.java", source_code)
        for i, tc in enumerate(test_cases):
            sbx.files.write(f"/tmp/in_{i}.txt", tc["input"])
        sbx.files.write(
            "/tmp/_run.sh",
            _java_script(
                len(test_cases),
                timeout_seconds,
                work_dir="/tmp",
                java_bin=E2B_JAVA_BIN,
                nonce=nonce,
            ),
        )
        t0 = time.monotonic()
        try:
            res = sbx.commands.run(
                "sh /tmp/_run.sh",
                timeout=cmd_timeout,
                request_timeout=cmd_timeout + 10.0,
                envs={},
            )
        except TimeoutException:
            return _timeout_result("java", test_cases, timeout_seconds, include_inputs)
        except CommandExitException as exc:
            raise SandboxUnavailableError(
                f"E2B Java execution failed (exit {exc.exit_code})."
            ) from exc
        except Exception as exc:
            raise SandboxUnavailableError(
                f"E2B Java execution failed: {type(exc).__name__}"
            ) from exc

        elapsed_total = int((time.monotonic() - t0) * 1000)
        out = res.stdout or ""
        comp_marker = f"__CN_{nonce}_COMPILE_ERROR__"
        case0_marker = f"__CN_{nonce}_CASE_0__"
        if comp_marker not in out and case0_marker not in out:
            raise SandboxUnavailableError("E2B Java sandbox returned unexpected output.")
        return _parse_java_output(out, test_cases, elapsed_total, include_inputs, nonce=nonce)
    finally:
        try:
            sbx.kill()
        except Exception:
            pass


def execute_code(
    language: str,
    source_code: str,
    test_cases: list[dict[str, Any]],
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    include_inputs: bool = False,
) -> ExecutionResult:
    """Execute user-submitted Python or Java code inside an isolated sandbox."""
    mode = sandbox_mode()
    if mode == "disabled":
        raise SandboxUnavailableError("Coding execution is disabled in this environment.")

    lang = (language or "").strip().lower()
    if lang not in SUPPORTED_LANGUAGES:
        raise ValueError(f"Unsupported language: {language}")
    if not isinstance(source_code, str) or not source_code.strip():
        raise ValueError("Source code must not be empty")
    if len(source_code.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise ValueError(f"Source code exceeds {MAX_SOURCE_BYTES} bytes")
    if not test_cases:
        raise ValueError("At least one test case is required")

    if mode == "remote_worker":
        return _execute_e2b(lang, source_code, test_cases, timeout_seconds, include_inputs)

    if lang == "python":
        return _execute_python_docker(source_code, test_cases, timeout_seconds, include_inputs)
    return _execute_java_docker(source_code, test_cases, timeout_seconds, include_inputs)
