"""Legacy JSON 输出编码回归；子进程只调用公共输出函数，不联网。"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("title", ["襄阳轴承：2026年三季度报告", "襄阳轴承：2026年\xa0三季度报告"])
def test_legacy_finish_emits_utf8_when_parent_stdio_is_gbk(tmp_path, title):
    script = f"""
import sys
sys.path.insert(0, sys.argv[1])
from common import finish, quiet_stdout

with quiet_stdout():
    print("SDK diagnostic")
finish({{"status": "ok", "title": {ascii(title)}}})
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(Path(__file__).resolve().parents[1])],
        cwd=tmp_path, capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "gbk"}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    output = result.stdout.decode("utf-8", errors="strict")
    assert title in output
    assert json.loads(output) == {"status": "ok", "title": title}
    assert result.stderr.strip() == b"SDK diagnostic"


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="write permission fixture requires non-root POSIX")
@pytest.mark.parametrize("status", ["ok", "partial"])
def test_finish_emits_failed_json_if_only_envelope_write_fails(tmp_path, status):
    script = """\
import sys
sys.path.insert(0, sys.argv[1])
from common import finish, result_skeleton

result = result_skeleton("fixture", "688041", "SH")
result["status"] = sys.argv[3]
result["evidence"] = [{"field": "change_shares", "value": 4200}]
finish(result, sys.argv[2])
"""
    fetch_dir = tmp_path / "fetch"
    fetch_dir.mkdir()
    try:
        fetch_dir.chmod(0o500)
        assert not os.access(fetch_dir, os.W_OK)
        result = subprocess.run(
            [sys.executable, "-c", script, str(Path(__file__).resolve().parents[1]), str(tmp_path), status],
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=10,
        )
    finally:
        fetch_dir.chmod(0o700)

    assert result.returncode == 3, {
        "exit_code": result.returncode,
        "empty_stdout": not result.stdout.strip(),
        "fixture_path_in_stderr": str(tmp_path) in result.stderr,
    }
    envelope = json.loads(result.stdout)
    assert envelope["status"] == "failed"
    assert envelope["evidence"] == []
    assert [row["error"] for row in envelope["errors"]] == ["ValueError: ENVELOPE_WRITE_FAILED"]
    assert "traceback_tail" not in envelope["extra"]
    assert str(tmp_path) not in result.stdout + result.stderr
    assert not list(fetch_dir.iterdir())
