"""Capability rejection is portable and must not open local sample files."""
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import fetch_endpoint
from common import LocalInputError
from sources import _local_sample, cninfo_ownership, gve_form4a, hkex_form3a


@pytest.mark.parametrize("reader,code", [
    (gve_form4a.read_sample, "NVDA"),
    (cninfo_ownership.read_sample, "688041"),
    (hkex_form3a.read_sample, "01691"),
])
@pytest.mark.parametrize("missing", ["dir_fd", "O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"])
def test_unsupported_platform_is_rejected_before_opening_inputs(monkeypatch, reader, code, missing):
    def unexpected_open(*args, **kwargs):
        pytest.fail("unsupported platform must not open a sample or manifest")

    with monkeypatch.context() as patch:
        patch.setattr(_local_sample.os, "open", unexpected_open)
        patch.setattr(_local_sample.os, "supports_dir_fd", {unexpected_open})
        if missing == "dir_fd":
            patch.setattr(_local_sample.os, "supports_dir_fd", set())
        else:
            patch.delattr(_local_sample.os, missing, raising=False)
        patch.setenv("VRA_DATA_ROOT", "/unavailable-private-inputs")
        with pytest.raises(LocalInputError, match="^UNSUPPORTED_LOCAL_PLATFORM$"):
            reader(code)


@pytest.mark.parametrize("endpoint,symbol", [
    ("gve_us_form4a_offline", "NVDA"),
    ("cninfo_cn_ownership_offline", "688041"),
    ("hkex_hk_form3a_offline", "01691.HK"),
])
def test_platform_rejection_keeps_a_fixed_public_cli_diagnostic(tmp_path, monkeypatch, endpoint, symbol):
    output = tmp_path / "run"
    monkeypatch.setattr(_local_sample.os, "supports_dir_fd", set())
    monkeypatch.setenv("VRA_DATA_ROOT", str(tmp_path / "private-inputs"))
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPTS / "fetch_endpoint.py"), "--endpoint", endpoint,
        "--symbol", symbol, "--out-dir", str(output),
    ])
    with pytest.raises(SystemExit) as exit_info:
        fetch_endpoint.main()
    envelope = json.loads((output / "fetch" / f"{endpoint}.json").read_text(encoding="utf-8"))
    assert exit_info.value.code == 3 and envelope["status"] == "failed"
    assert envelope["evidence"] == [] and envelope["extra"]["raw_files"] == []
    assert [item["error"] for item in envelope["errors"]] == ["ValueError: UNSUPPORTED_LOCAL_PLATFORM"]
    assert "traceback_tail" not in envelope["extra"]
    assert str(tmp_path) not in json.dumps(envelope)
