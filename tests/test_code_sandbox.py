"""Tests for the isolated Docker code execution sandbox and deterministic coding evaluator."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from backend.services import code_sandbox
from backend.services.answer_evaluator import evaluate_coding_submission


def test_sandbox_enforces_docker_security_flags(monkeypatch):
    captured = {}

    def fake_run(args, capture_output, text, timeout, check):
        captured["args"] = args
        return subprocess.CompletedProcess(
            args=args,
            returncode=0,
            stdout=json.dumps({
                "compiled": True,
                "compile_error": "",
                "results": [
                    {"index": 0, "returncode": 0, "stdout": "6\n", "stderr": "", "timed_out": False, "elapsed_ms": 12}
                ],
            }),
            stderr="",
        )

    monkeypatch.setattr(code_sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(code_sandbox.subprocess, "run", fake_run)

    res = code_sandbox.execute_code(
        "python",
        "print(6)",
        [{"input": "1\n", "expected_output": "6"}],
        include_inputs=True,
    )
    assert res.execution_status == "passed"
    assert res.passed_tests == 1
    args = captured["args"]
    for flag in (
        "--rm",
        "--network=none",
        "--read-only",
        "--security-opt=no-new-privileges",
        "--cap-drop=ALL",
        "--user=65534:65534",
        "--pids-limit=64",
        "--memory=256m",
        "--cpus=1",
    ):
        assert flag in args
    assert any(a.endswith(":/workspace:ro") for a in args)


def test_sandbox_raises_unavailable_when_docker_missing_no_unsafe_fallback(monkeypatch):
    monkeypatch.setattr(code_sandbox.shutil, "which", lambda name: None)
    with pytest.raises(code_sandbox.SandboxUnavailableError):
        code_sandbox.execute_code("python", "print(1)", [{"input": "", "expected_output": "1"}])


def test_sandbox_raises_unavailable_when_daemon_down(monkeypatch):
    monkeypatch.setattr(code_sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(
        code_sandbox.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=125, stdout="", stderr="Cannot connect to the Docker daemon pipe"
        ),
    )
    with pytest.raises(code_sandbox.SandboxUnavailableError):
        code_sandbox.execute_code("python", "print(1)", [{"input": "", "expected_output": "1"}])


def test_sandbox_validates_language_and_non_empty_code():
    with pytest.raises(ValueError, match="Unsupported language"):
        code_sandbox.execute_code("ruby", "puts 1", [{"input": "", "expected_output": "1"}])
    with pytest.raises(ValueError, match="empty"):
        code_sandbox.execute_code("python", "   ", [{"input": "", "expected_output": "1"}])


def test_java_compilation_error_and_timeout_handling(monkeypatch):
    monkeypatch.setattr(code_sandbox.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(code_sandbox, "_new_nonce", lambda: "testnonce")
    monkeypatch.setattr(
        code_sandbox.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0],
            returncode=0,
            stdout="__CN_testnonce_COMPILE_ERROR__\nMain.java:3: error: ';' expected",
            stderr="",
        ),
    )
    res = code_sandbox.execute_code("java", "class Main {}", [{"input": "", "expected_output": "1"}])
    assert res.execution_status == "compilation_error"
    assert res.passed_tests == 0
    assert "error: ';' expected" in res.compile_error

    ev = evaluate_coding_submission(
        language=res.language,
        execution_status=res.execution_status,
        passed_tests=res.passed_tests,
        total_tests=res.total_tests,
        execution_time_ms=res.execution_time_ms,
        compile_error=res.compile_error,
    )
    assert ev["score"] == 0.0
    assert ev["is_correct"] is False

    # Timeout path forces container cleanup and returns timeout status.
    cleaned = []
    def timeout_run(args, *a, **kw):
        if args[:2] == ["/usr/bin/docker", "rm"]:
            cleaned.append(args)
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")
        raise subprocess.TimeoutExpired(cmd=args, timeout=3)

    monkeypatch.setattr(code_sandbox.subprocess, "run", timeout_run)
    t_res = code_sandbox.execute_code("python", "while True: pass", [{"input": "", "expected_output": "1"}])
    assert t_res.execution_status == "timeout"
    assert t_res.passed_tests == 0
    assert cleaned


def test_sandbox_mode_and_pool_recycle(monkeypatch):
    from backend import database
    from backend.services.coding_rate_limit import BoundedUserRateLimiter, CodingRateLimitExceeded

    assert database.engine.pool._recycle == 300

    monkeypatch.setenv("CODE_SANDBOX_MODE", "disabled")
    assert code_sandbox.sandbox_mode() == "disabled"
    assert code_sandbox.is_coding_enabled() is False
    with pytest.raises(code_sandbox.SandboxUnavailableError, match="disabled"):
        code_sandbox.execute_code("python", "print(1)", [{"input": "", "expected_output": "1"}])

    monkeypatch.delenv("E2B_API_KEY", raising=False)
    monkeypatch.delenv("E2B_TEMPLATE_ID", raising=False)
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    assert code_sandbox.sandbox_mode() == "remote_worker"
    assert code_sandbox.is_coding_enabled() is False
    with pytest.raises(code_sandbox.SandboxUnavailableError, match="E2B sandbox credentials"):
        code_sandbox.execute_code("python", "print(1)", [{"input": "", "expected_output": "1"}])

    monkeypatch.delenv("CODE_SANDBOX_MODE", raising=False)
    monkeypatch.setenv("RENDER", "true")
    assert code_sandbox.sandbox_mode() == "disabled"

    # Bounded LRU eviction prevents unbounded memory growth.
    limiter = BoundedUserRateLimiter(max_keys=2)
    limiter.check_and_record(1, "run", 2, 60)
    limiter.check_and_record(2, "run", 2, 60)
    limiter.check_and_record(3, "run", 2, 60)
    assert len(limiter._buckets) == 2
    limiter.check_and_record(3, "run", 2, 60)
    with pytest.raises(CodingRateLimitExceeded):
        limiter.check_and_record(3, "run", 2, 60)


def _fake_e2b_classes(run_handler):
    created = []

    class FakeTimeout(Exception):
        pass

    class FakeCmdExit(Exception):
        def __init__(self, exit_code=1, stdout="", stderr=""):
            self.exit_code = exit_code
            self.stdout = stdout
            self.stderr = stderr

    class FakeFiles:
        def __init__(self):
            self.written = {}

        def write(self, path, content):
            self.written[path] = content

    class FakeCommands:
        def __init__(self, files):
            self.files = files
            self.calls = []

        def run(self, cmd, **kwargs):
            self.calls.append((cmd, kwargs))
            return run_handler(cmd, self.files.written, kwargs)

    class FakeSandbox:
        def __init__(self, create_kwargs):
            self.create_kwargs = create_kwargs
            self.files = FakeFiles()
            self.commands = FakeCommands(self.files)
            self.killed = False

        def kill(self):
            self.killed = True

        @classmethod
        def create(cls, **kwargs):
            inst = cls(kwargs)
            created.append(inst)
            return inst

    return FakeSandbox, FakeTimeout, FakeCmdExit, created


def test_e2b_python_and_java_execution_and_security(monkeypatch):
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    monkeypatch.setenv("E2B_API_KEY", "e2b_super_secret_test_key")
    monkeypatch.setenv("E2B_TEMPLATE_ID", "wszbv0sr0dd15pzg7r2h")
    assert code_sandbox.is_coding_enabled() is True

    class Res:
        def __init__(self, stdout, stderr="", exit_code=0):
            self.stdout = stdout
            self.stderr = stderr
            self.exit_code = exit_code

    def py_handler(cmd, written, kwargs):
        assert kwargs.get("envs") == {}
        return Res(json.dumps({
            "compiled": True,
            "compile_error": "",
            "results": [
                {"index": 0, "returncode": 0, "stdout": "5\n", "stderr": "", "timed_out": False, "elapsed_ms": 15},
                {"index": 1, "returncode": 0, "stdout": "9\n", "stderr": "", "timed_out": False, "elapsed_ms": 14},
            ],
        }))

    FakeSandbox, FakeTimeout, FakeCmdExit, created = _fake_e2b_classes(py_handler)
    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))

    res = code_sandbox.execute_code(
        "python",
        "print(5)",
        [
            {"input": "2 3\n", "expected_output": "5"},
            {"input": "4 5\n", "expected_output": "9"},
        ],
        include_inputs=False,
    )
    assert res.execution_status == "passed"
    assert res.passed_tests == 2 and res.total_tests == 2
    # Hidden inputs/expected outputs must not be returned when include_inputs=False.
    assert all(c.expected_output == "" and c.input_preview is None for c in res.case_results)
    sbx = created[-1]
    assert sbx.create_kwargs["template"] == "wszbv0sr0dd15pzg7r2h"
    assert sbx.create_kwargs["allow_internet_access"] is False
    assert sbx.create_kwargs["network"] == {"deny_out": ["0.0.0.0/0"]}
    assert sbx.killed is True
    assert "e2b_super_secret_test_key" not in json.dumps(sbx.files.written)

    # Java 17 via E2B
    monkeypatch.setattr(code_sandbox, "_new_nonce", lambda: "testnonce")
    def java_handler(cmd, written, kwargs):
        assert kwargs.get("envs") == {}
        assert "/opt/java/openjdk/bin/javac" in written["/tmp/_run.sh"]
        assert "/opt/java/openjdk/bin/java" in written["/tmp/_run.sh"]
        return Res("__CN_testnonce_CASE_0__\n__CN_testnonce_RC__:0\n__CN_testnonce_STDOUT__\n42\n__CN_testnonce_STDERR__\n\n")

    FakeSandbox, FakeTimeout, FakeCmdExit, created_j = _fake_e2b_classes(java_handler)
    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))
    j_res = code_sandbox.execute_code(
        "java",
        "public class Main { public static void main(String[] a) { System.out.println(42); } }",
        [{"input": "10 32\n", "expected_output": "42"}],
        include_inputs=True,
    )
    assert j_res.execution_status == "passed"
    assert j_res.passed_tests == 1
    assert created_j[-1].killed is True


def test_e2b_compile_error_timeout_and_cleanup_on_failure(monkeypatch):
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    monkeypatch.setenv("E2B_API_KEY", "e2b_super_secret_test_key")
    monkeypatch.setenv("E2B_TEMPLATE_ID", "wszbv0sr0dd15pzg7r2h")

    class Res:
        def __init__(self, stdout, stderr="", exit_code=0):
            self.stdout = stdout
            self.stderr = stderr
            self.exit_code = exit_code

    # Compile error
    monkeypatch.setattr(code_sandbox, "_new_nonce", lambda: "testnonce")
    FakeSandbox, FakeTimeout, FakeCmdExit, created_c = _fake_e2b_classes(
        lambda cmd, w, kw: Res("__CN_testnonce_COMPILE_ERROR__\nMain.java:1: error: ';' expected")
    )
    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))
    c_res = code_sandbox.execute_code("java", "class Main {}", [{"input": "", "expected_output": "1"}])
    assert c_res.execution_status == "compilation_error"
    assert c_res.passed_tests == 0
    assert created_c[-1].killed is True

    # Timeout triggers _timeout_result AND still kills sandbox in finally
    def raise_timeout(cmd, w, kw):
        raise FakeTimeout("deadline_exceeded")

    FakeSandbox, FakeTimeout, FakeCmdExit, created_t = _fake_e2b_classes(raise_timeout)
    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))
    t_res = code_sandbox.execute_code("python", "while True: pass", [{"input": "", "expected_output": "1"}])
    assert t_res.execution_status == "timeout"
    assert t_res.passed_tests == 0
    assert created_t[-1].killed is True


def test_e2b_create_failure_never_leaks_api_key(monkeypatch):
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    secret = "e2b_super_secret_test_key_999"
    monkeypatch.setenv("E2B_API_KEY", secret)
    monkeypatch.setenv("E2B_TEMPLATE_ID", "wszbv0sr0dd15pzg7r2h")

    class FakeTimeout(Exception):
        pass

    class FakeCmdExit(Exception):
        pass

    class FailingSandbox:
        @classmethod
        def create(cls, **kwargs):
            raise RuntimeError(f"401 Unauthorized for token {secret}")

    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FailingSandbox, FakeTimeout, FakeCmdExit))
    with pytest.raises(code_sandbox.SandboxUnavailableError) as exc_info:
        code_sandbox.execute_code("python", "print(1)", [{"input": "", "expected_output": "1"}])
    assert secret not in str(exc_info.value)


def test_e2b_malformed_python_output_and_dynamic_ttl(monkeypatch):
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    monkeypatch.setenv("E2B_API_KEY", "e2b_super_secret_test_key")
    monkeypatch.setenv("E2B_TEMPLATE_ID", "wszbv0sr0dd15pzg7r2h")

    class Res:
        def __init__(self, stdout, stderr="", exit_code=0):
            self.stdout = stdout
            self.stderr = stderr
            self.exit_code = exit_code

    FakeSandbox, FakeTimeout, FakeCmdExit, created = _fake_e2b_classes(
        lambda cmd, w, kw: Res("not valid json at all")
    )
    monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))

    many_cases = [{"input": f"{i}\n", "expected_output": f"{i}"} for i in range(6)]
    with pytest.raises(code_sandbox.SandboxUnavailableError, match="invalid output"):
        code_sandbox.execute_code("python", "print(1)", many_cases)

    sbx = created[-1]
    assert sbx.killed is True
    # 6 Python cases -> cmd_timeout = 6 * 3.0 + 5.0 = 23.0 -> ttl = max(30, int(23 + 15)) = 38
    assert sbx.create_kwargs["timeout"] == 38


def test_java_marker_spoofing_prevented():
    nonce = "abc123def456"
    spoofed_stdout = (
        f"__CN_{nonce}_CASE_0__\n"
        f"__CN_{nonce}_RC__:0\n"
        f"__CN_{nonce}_STDOUT__\n"
        "__CAREERNOVA_COMPILE_ERROR__\n"
        "__CN_wrongnonce_CASE_0__\n"
        "42\n"
        f"__CN_{nonce}_STDERR__\n\n"
    )
    res = code_sandbox._parse_java_output(
        spoofed_stdout,
        [{"input": "", "expected_output": "__CAREERNOVA_COMPILE_ERROR__\n__CN_wrongnonce_CASE_0__\n42"}],
        elapsed_total=10,
        include_inputs=True,
        nonce=nonce,
    )
    assert res.execution_status == "passed"
    assert res.passed_tests == 1


def test_python_harness_bounded_stdout_stderr_and_normal(monkeypatch):
    # Verify _PYTHON_HARNESS compiles cleanly and includes bounded-output & rlimit guards.
    compile(code_sandbox._PYTHON_HARNESS, "<python_harness>", "exec")
    assert "RLIMIT_AS" in code_sandbox._PYTHON_HARNESS
    assert "RLIMIT_FSIZE" in code_sandbox._PYTHON_HARNESS
    assert "selectors" in code_sandbox._PYTHON_HARNESS
    assert "Output limit exceeded" in code_sandbox._PYTHON_HARNESS
    assert "proc.kill()" in code_sandbox._PYTHON_HARNESS

    # Verify execute_code treats bounded-output termination as failure, not success.
    monkeypatch.setenv("CODE_SANDBOX_MODE", "remote_worker")
    monkeypatch.setenv("E2B_API_KEY", "e2b_super_secret_test_key")
    monkeypatch.setenv("E2B_TEMPLATE_ID", "wszbv0sr0dd15pzg7r2h")

    class Res:
        def __init__(self, stdout, stderr="", exit_code=0):
            self.stdout = stdout
            self.stderr = stderr
            self.exit_code = exit_code

    def run_cases(results_payload):
        FakeSandbox, FakeTimeout, FakeCmdExit, created = _fake_e2b_classes(
            lambda cmd, w, kw: Res(json.dumps({"compiled": True, "compile_error": "", "results": results_payload}))
        )
        monkeypatch.setattr(code_sandbox, "_load_e2b", lambda: (FakeSandbox, FakeTimeout, FakeCmdExit))
        res = code_sandbox.execute_code("python", "print('A' * 50000)", [{"input": "", "expected_output": "A" * 10}])
        assert created[-1].killed is True
        return res

    normal = run_cases([{"index": 0, "returncode": 0, "stdout": "A" * 10 + "\n", "stderr": "", "timed_out": False, "elapsed_ms": 5}])
    assert normal.execution_status == "passed"
    assert normal.passed_tests == 1

    big_out = run_cases([{"index": 0, "returncode": -1, "stdout": "A" * 16384, "stderr": "Output limit exceeded (max 16384 bytes)", "timed_out": False, "elapsed_ms": 8}])
    assert big_out.execution_status == "runtime_error"
    assert big_out.passed_tests == 0
    assert "Output limit exceeded" in big_out.case_results[0].error

    big_err = run_cases([{"index": 0, "returncode": -1, "stdout": "", "stderr": "Output limit exceeded (max 16384 bytes)", "timed_out": False, "elapsed_ms": 8}])
    assert big_err.execution_status == "runtime_error"
    assert big_err.passed_tests == 0
    assert "Output limit exceeded" in big_err.case_results[0].error
