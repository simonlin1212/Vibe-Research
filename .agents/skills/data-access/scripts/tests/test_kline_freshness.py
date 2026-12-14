"""The real source mapper must emit dated volume, not just a last-bar date."""
import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fetch_kline


@pytest.mark.parametrize("volume", [0, 123.5])
def test_mapper_preserves_dated_volume(monkeypatch, volume):
    monkeypatch.setattr(sys, "argv", ["fetch_kline.py", "--symbol", "300308"])
    row = ["2026-09-04", "10", "10", "10", "10", str(volume)]
    monkeypatch.setattr(fetch_kline, "src_tencent", lambda *a: ([row], {"raw_ref": "raw/kline.json"}, "tencent", "fixture"))
    output = {}
    monkeypatch.setattr(fetch_kline, "finish", lambda res, _: output.update(res))
    fetch_kline.main()
    evidence = next(e for e in output["evidence"] if e["field"] == "volume_latest")
    assert evidence["value"] == volume
    assert evidence["period"] == "2026-09-04"
    assert evidence["raw_ref"] == "raw/kline.json"


def _payload(bars):
    return json.dumps({"code": 0, "data": {"sz300308": bars}}).encode()


def test_tencent_tries_every_host_and_never_the_retired_endpoint(monkeypatch, tmp_path):
    """2026-12-14:web 入口对旧的 fqkline 返回 501,研究用的日 K 全靠东财兜底。"""
    row = ["2026-12-14", "10", "11", "12", "9", "100.00", {}, "0.50", "1.10", ""]
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        if len(seen) == 1:
            raise urllib.error.HTTPError(req.full_url, 501, "Not Implemented", {}, None)
        return io.BytesIO(_payload({}) if len(seen) == 2 else _payload({"qfqday": [row]}))

    monkeypatch.setattr(fetch_kline.urllib.request, "urlopen", urlopen)
    rows, raw, source, endpoint = fetch_kline.src_tencent("300308", "SZ", str(tmp_path), 250, 5, {"extra": {}})
    assert rows == [row[:6]] and source == "tencent" and "newfqkline" in endpoint
    assert len({u.split("/appstock")[0] for u in seen}) == 3 and all("/newfqkline/get?param=sz300308,day,,,250,qfq" in u for u in seen)
    saved = json.loads((tmp_path / raw["raw_ref"]).read_text())     # calc 按 data.<代码>.qfqday 读原始文件
    assert saved["data"]["sz300308"]["qfqday"][0][:6] == row[:6]


BAR = ["2026-12-14", "10", "11", "12", "9", "100.00", {}, "0.50", "1.10", ""]


@pytest.mark.parametrize("pages,key,used", [
    ([{"day": [BAR]}], "day", 1),                                                   # 没除过权:只有 day,和前复权相同
    ([{"qfqday": [], "day": [BAR]}, {"qfqday": [BAR]}], "qfqday", 2),               # 前复权明确为空:不拿原价顶上,换入口
    ([{"qfqday": [BAR[:4]]}, {"qfqday": [BAR]}], "qfqday", 2),                      # 列数不足:换入口
    ([{"day": [BAR[:6] + [{"cqr": "2026-06-25"}]]}, {"qfqday": [BAR]}], "qfqday", 2),   # 有除权记录却没给 qfqday:day 是原价,换入口
])
def test_rows_path_names_the_series_actually_used(monkeypatch, tmp_path, pages, key, used):
    seen = []

    def urlopen(req, timeout):
        seen.append(req.full_url)
        return io.BytesIO(_payload(pages[len(seen) - 1]))

    monkeypatch.setattr(fetch_kline.urllib.request, "urlopen", urlopen)
    res = {"extra": {}}
    rows, raw, *_ = fetch_kline.src_tencent("300308", "SZ", str(tmp_path), 250, 5, res)
    assert rows == [BAR[:6]] and len(seen) == used and res["extra"]["rows_path"] == f"data.sz300308.{key}"
    node = json.loads((tmp_path / raw["raw_ref"]).read_text())
    for part in res["extra"]["rows_path"].split("."):
        node = node[part]
    assert node == [BAR]


def test_tencent_reports_every_host_when_all_fail(monkeypatch, tmp_path):
    monkeypatch.setattr(fetch_kline.urllib.request, "urlopen", lambda req, timeout: io.BytesIO(b'{"code":0,"data":[]}'))
    with pytest.raises(ValueError, match="三个入口都没取到.*web.ifzq.*proxy.finance.*ifzq"):
        fetch_kline.src_tencent("300308", "SZ", str(tmp_path), 250, 5, {"extra": {}})
    assert not list(tmp_path.rglob("*.json"))
