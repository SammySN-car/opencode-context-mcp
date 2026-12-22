"""Unit tests for the terminal noise-gate and sanitization pipeline."""

from occe.parsers.noise_gate import (
    strip_ansi,
    collapse_carriage_returns,
    filter_package_noise,
    truncate_head_tail,
    sanitize_terminal_output,
    execute_shell_command,
)


def test_strip_ansi_colors_and_controls():
    raw_with_ansi = (
        "\x1b[1m\x1b[32mPASS\x1b[39m\x1b[22m src/auth.test.ts\n"
        "\x1b[36m[\x1b[39m\x1b[36mINFO\x1b[39m\x1b[36m]\x1b[39m Connecting to database...\n"
        "\x1b[2K\r\x1b[1A\x1b[31mFAIL\x1b[39m test failed"
    )
    cleaned = strip_ansi(raw_with_ansi)
    assert "\x1b" not in cleaned
    assert "PASS src/auth.test.ts" in cleaned
    assert "Connecting to database..." in cleaned
    assert "FAIL test failed" in cleaned


def test_collapse_carriage_returns():
    overwrites = "Downloading 10%\rDownloading 50%\rDownloading 100%\nDone!"
    collapsed = collapse_carriage_returns(overwrites)
    assert "Downloading 10%" not in collapsed
    assert "Downloading 50%" not in collapsed
    assert "Downloading 100%" in collapsed
    assert "Done!" in collapsed


def test_filter_package_manager_noise():
    noisy_output = (
        "Running build...\n"
        "Downloading package-a-1.0.0.tar.gz (45.2 MB) |████████████████| 100%\n"
        "⠋ Resolving dependencies...\n"
        "⸨░░░░░░░░░░░░░░░░░░⸩ reify:timing\n"
        "Compiling serde v1.0.197\n"
        "Compiling tokio v1.37.0\n"
        "Successfully installed package-a\n"
        "Build completed successfully in 3.42s"
    )
    filtered = filter_package_noise(noisy_output)
    # Intermediate noise removed
    assert "|████████████████|" not in filtered
    assert "⠋" not in filtered
    assert "⸨░░░░░░░░░░░░░░░░░░⸩" not in filtered
    assert "Compiling serde" not in filtered
    assert "Compiling tokio" not in filtered
    # Final important lines preserved
    assert "Running build..." in filtered
    assert "Successfully installed package-a" in filtered
    assert "Build completed successfully in 3.42s" in filtered


def test_strip_osc_hyperlinks_and_titles():
    osc_stream = "\x1b]0;Running Build Tasks\x07Starting compilation...\x1b]8;;http://example.com\x1b\\Docs\x1b]8;;\x1b\\"
    cleaned = strip_ansi(osc_stream)
    assert "\x1b" not in cleaned
    assert "Running Build Tasks" not in cleaned
    assert "Starting compilation..." in cleaned
    assert "Docs" in cleaned


def test_collapse_carriage_returns_with_windows_crlf():
    windows_crlf = "Step 1: Downloading 25%\rStep 1: Downloading 100%\r\nStep 2: Complete\r\n"
    collapsed = collapse_carriage_returns(windows_crlf)
    assert "Step 1: Downloading 25%" not in collapsed
    assert "Step 1: Downloading 100%" in collapsed
    assert "Step 2: Complete" in collapsed


def test_truncate_head_tail():
    long_log = "\n".join(f"Log line {i}: processing item {i*7}" for i in range(120))
    truncated = truncate_head_tail(long_log, max_lines=40)
    lines = truncated.splitlines()

    # Total lines should be close to 40 + banner lines
    assert len(lines) < 50
    assert "Log line 0: processing item 0" in truncated  # Head preserved
    assert "Log line 119: processing item 833" in truncated  # Tail preserved
    assert "OCCE Noise-Gate:" in truncated
    assert "lines of verbose log omitted" in truncated


def test_full_sanitization_pipeline():
    complex_stream = (
        "\x1b[33mSetting up environment...\x1b[0m\n"
        "Progress: 10%\rProgress: 80%\rProgress: 100%\n"
        "⠙ Downloading wheels...\n"
        "|████████| 45/45 packages\n"
        "All packages installed!\n"
    )
    result = sanitize_terminal_output(complex_stream)
    assert "\x1b" not in result
    assert "Progress: 10%" not in result
    assert "⠙" not in result
    assert "|████████|" not in result
    assert "Setting up environment..." in result
    assert "All packages installed!" in result


def test_execute_shell_command_success():
    output, is_error = execute_shell_command("python -c \"print('Hello OCCE Noise Gate')\"")
    assert not is_error
    assert "Hello OCCE Noise Gate" in output


def test_execute_shell_command_error():
    output, is_error = execute_shell_command("python -c \"import sys; sys.exit(42)\"")
    assert is_error


def test_execute_shell_command_powershell_syntax():
    import os
    if os.name == "nt":
        output, is_error = execute_shell_command("Write-Output 'PowerShell Native In OCCE'")
        assert not is_error
        assert "PowerShell Native In OCCE" in output
    else:
        output, is_error = execute_shell_command("echo 'Unix Native In OCCE'")
        assert not is_error
        assert "Unix Native In OCCE" in output


def _sleeping_grandchild(seconds: int) -> str:
    """A command whose sleeping process is a grandchild of the shell, not the shell itself."""
    import os
    if os.name == "nt":
        return f'cmd /c "ping -n {seconds + 1} 127.0.0.1 > nul"'
    return f"(sleep {seconds}; echo late)"


def test_execute_shell_command_timeout_kills_grandchildren():
    import time
    from occe.parsers.test_reducers import run_test_suite

    for run in (
        lambda: execute_shell_command(_sleeping_grandchild(15), timeout=1),
        lambda: run_test_suite(_sleeping_grandchild(15), timeout=1),
    ):
        started = time.monotonic()
        output, is_error = run()
        assert is_error
        assert "timed out" in output
        assert time.monotonic() - started < 10, "timeout waited for the grandchild to exit"


def test_execute_shell_command_does_not_read_server_stdin():
    """A command that reads stdin must not consume the JSON-RPC stream the server lives on."""
    import os
    import subprocess
    import sys

    py = f'& "{sys.executable}"' if os.name == "nt" else f'"{sys.executable}"'
    inner = f'{py} -c "import sys; print(len(sys.stdin.read()))"'
    script = (
        "from occe.parsers.noise_gate import execute_shell_command\n"
        f"print(execute_shell_command({inner!r}, timeout=20)[0])\n"
        "import sys\n"
        "print('server-still-has:' + sys.stdin.read().strip())\n"
    )
    frame = '{"jsonrpc": "2.0", "id": 7, "method": "ping"}\n'
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    )
    try:
        out, _ = proc.communicate(input=frame, timeout=30)
    finally:
        proc.kill()
    lines = out.strip().splitlines()
    assert lines[-2] == "0"
    assert lines[-1] == "server-still-has:" + frame.strip()


def test_noise_filter_keeps_error_lines_that_mention_downloading():
    text = (
        "ERROR: HTTP error 404 while Downloading https://example.invalid/pkg.whl\n"
        "OSError: failed Extracting data.zip: corrupt\n"
        "  Downloading requests-2.32.0-py3-none-any.whl (64 kB)\n"
        "[2/4] Fetching packages...\n"
        "done"
    )
    out = filter_package_noise(text)
    assert "HTTP error 404 while Downloading" in out
    assert "failed Extracting data.zip" in out
    assert "requests-2.32.0" not in out
    assert "Fetching packages" not in out
