"""global-stock-data v2.1–v2.4 移植端点:联网入口全部落盘 / 联系方式不外泄 / 默认值 / 单位与币种 / 停更与缺口 / 不给派生量。全部离线。"""
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
import requests

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parents[3]
sys.path.insert(0, str(SCRIPTS))
from common import today_str  # noqa: E402
from sources import _http, gstock_defaults as D, gstock_ported as P, mappers_gstock as M  # noqa: E402

PORTED = SCRIPTS / "sources" / "gstock_ported.py"
EPS = [e for e in json.loads((REPO / "datasources" / "registry.json").read_text(encoding="utf-8"))["endpoints"] if e.get("mapper_module") == "mappers_gstock"]


def _ago(days: int) -> str:
    return (date.fromisoformat(today_str()) - timedelta(days=days)).isoformat()


def _run(tmp_path, mapper, result, *, symbol="MARKET", market="US", args=None):
    ctx = {"script": "t_ep", "symbol": symbol, "market": market, "source": "fixture", "endpoint": "ep", "as_of": None, "args": args or {}, "ep": {"id": "t_ep"}}
    with _http.capture(str(tmp_path), "fixture", "ep") as cap:
        cap.record(b"transport", "json", "https://example.invalid/t")
        ctx["raw_ref"], ctx["raws"] = cap.last_raw_ref, cap.raws
        res = mapper(result, ctx)
    for e in res["evidence"]:
        assert (tmp_path / e["raw_ref"]).exists() and e["raw_ref"].split("/")[-1].startswith("extracted_"), e
    assert len({e["id"] for e in res["evidence"]}) == len(res["evidence"])
    return res


def _by(res) -> dict:
    return {e["field"]: e for e in res["evidence"]}


# ---------- 生成文件 ----------
def test_every_network_call_goes_through_the_recording_wrapper():
    """上游新增一个没走包装的请求入口会在这里变红(否则证据指不到原文)。"""
    tree = ast.parse(PORTED.read_text(encoding="utf-8"))
    direct = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and n.func.attr in ("get", "post", "request", "urlopen") and re.search(r"requests|[sS]ession|urllib", ast.unparse(n.func.value))]
    assert direct == []
    assert P.UPSTREAM_VERSION == "2.4.0" and "勿手改" in PORTED.read_text(encoding="utf-8")


def test_wrapper_records_raw_and_zip_extension(tmp_path, monkeypatch):
    r = requests.Response()
    r.status_code, r.url, r._content = 200, "https://example.invalid/cnsfails202611a.zip", b"PK\x03\x04x"
    monkeypatch.setattr(requests, "get", lambda *a, **kw: r)
    with _http.capture(str(tmp_path), "fixture", "probe") as cap:
        P._vra_requests("get", r.url)
    assert cap.last_raw_ref.endswith(".zip") and (tmp_path / cap.last_raw_ref).read_bytes() == b"PK\x03\x04x"


def _probe(contact):
    env = {k: v for k, v in os.environ.items() if k != "VRA_SEC_CONTACT"}
    if contact:
        env["VRA_SEC_CONTACT"] = contact
    code = ("import sys,requests;sys.path.insert(0,sys.argv[1])\n"
            "from sources import gstock_ported as P\n"
            "def boom(*a,**k):\n"
            "    r=requests.Response();r.status_code=403;r.url='https://www.sec.gov/x';r._content=b'blocked';return r\n"
            "requests.get=requests.post=boom\n"
            "try: P.official_get('https://www.sec.gov/x')\n"
            "except Exception as e: print(type(e).__name__, e)\n")
    return subprocess.run([sys.executable, "-c", code, str(SCRIPTS)], env=env, capture_output=True, text=True, timeout=60).stdout


def test_sec_contact_never_appears_in_errors_and_missing_contact_is_explained():
    out = _probe("unit-test probe@example.org")
    assert out.strip() and "probe@example.org" not in out and "unit-test" not in out
    assert "VRA_SEC_CONTACT" in _probe(None)


def test_sec_contact_goes_to_sec_only(monkeypatch):
    """页面写着「只发给 SEC」:别的官方站(包括上游会带的劳工统计局)一律不带用户填的姓名邮箱。"""
    sent = {}

    def fake(url, **kw):
        sent[url] = kw["headers"]["User-Agent"]
        r = requests.Response()
        r.status_code, r.url, r._content = 200, url, b"{}"
        return r
    monkeypatch.setattr(P, "SEC_CONTACT", "Unit Test probe@example.org")
    monkeypatch.setattr(P, "_limiter_for", lambda url: P._RateLimiter(1000))
    monkeypatch.setattr(requests, "get", fake)
    monkeypatch.setattr(requests, "post", fake)
    P.official_get("https://data.sec.gov/a")
    for url in ("https://api.bls.gov/publicAPI/v1/timeseries/data/", "https://www.bls.gov/x", "https://cdn.finra.org/x", "https://stats.bis.org/x"):
        P.official_get(url, json_body={} if "api." in url else None)
    assert [u for u, ua in sent.items() if "probe@example.org" in ua] == ["https://data.sec.gov/a"] and len(sent) == 5
    assert {e["id"] for e in EPS if e.get("auth_env")} == {"sec_fails_to_deliver", "sec_insider_trades", "sec_13f_holdings"}


@pytest.mark.parametrize("target,ok", [("https://www.sec.gov/b", True), ("/b", True), ("https://example.com/b", False),
                                       ("http://www.sec.gov/b", False), ("https://www.sec.gov.example.com/b", False)])
@pytest.mark.parametrize("legacy", [False, True])
def test_sec_contact_is_not_carried_to_other_sites_by_a_redirect(monkeypatch, target, ok, legacy):
    """requests 跳转时会带着 User-Agent 走;新旧两条 SEC 取数路都要停在站内。"""
    from sources import _http
    sent = []

    def fake(url, **kw):
        assert kw["allow_redirects"] is False and "probe@example.org" in kw["headers"]["User-Agent"]
        sent.append(url)
        r = requests.Response()
        r.status_code, r.url, r._content = 200, url, b"{}"
        if len(sent) == 1:
            r.status_code, r.headers["Location"] = 302, target
        return r
    monkeypatch.setenv("VRA_SEC_CONTACT", "Unit Test probe@example.org")
    monkeypatch.setattr(P, "SEC_CONTACT", "Unit Test probe@example.org")
    monkeypatch.setattr(P, "_limiter_for", lambda url: P._RateLimiter(1000))
    monkeypatch.setattr(requests, "get", fake)
    monkeypatch.setattr(_http, "_session", lambda *_: type("S", (), {"get": staticmethod(fake)}))
    get = _http.official_get if legacy else P.official_get
    if ok:
        get("https://data.sec.gov/a")
        assert sent == ["https://data.sec.gov/a", "https://www.sec.gov/b" if target[0] != "/" else "https://data.sec.gov/b"]
    else:
        with pytest.raises(RuntimeError, match="只发给 SEC") as err:
            get("https://data.sec.gov/a")
        assert sent == ["https://data.sec.gov/a"] and "probe@" not in str(err.value)


# ---------- 注册表 ----------
def test_endpoints_are_registered_outside_stage_plans():
    assert len(EPS) == 29
    assert all(e["stages"] == {} and e["module"] in ("gstock_ported", "gstock_defaults") for e in EPS)
    module = {"gstock_ported": P, "gstock_defaults": D}
    assert all(callable(getattr(module[e["module"]], e["function"])) and callable(getattr(M, e["mapper"])) for e in EPS)
    assert {m for e in EPS for m in e["market"]} <= {"US", "HK", "TW"}   # 证据契约只认这些市场码,写别的会被报告校验整条拒掉


EMPTY = {"fed_release_map": {"rows": [], "series": {}}, "us_macro_map": {"indicators": {}}, "vix_term_map": {"points": []}, "insider_trades_map": {"trades": []},
         "holdings_13f_map": {"holdings": []}, "openfigi_map": {"AAPL": []}, "tw_stock_map": {}}


@pytest.mark.parametrize("name", sorted({e["mapper"] for e in EPS}))
def test_every_mapper_handles_empty_result(tmp_path, name):
    res = _run(tmp_path, getattr(M, name), EMPTY.get(name, []), symbol="AAPL")
    if res.get("status") == "failed":
        assert res["reason"] and not res["evidence"]
    else:
        assert res["evidence"][0]["value"] == 0   # 没有内部人交易 / 没查到代码:一条计数 0


# ---------- 默认值 ----------
def test_lists_default_only_when_not_given(monkeypatch):
    asked = []
    monkeypatch.setattr(P, "policy_rates", lambda areas, last, start, end: asked.append(areas))
    D.bis_policy_rates(), D.bis_policy_rates("US, JP"), D.bis_policy_rates("all")
    assert asked == [D.POLICY_AREAS, ["US", "JP"], None]
    with pytest.raises(ValueError, match="为空"):
        D.bis_policy_rates("")
    with pytest.raises(ValueError, match="为空"):
        D.ecb_fx(currencies=[])


def test_symbols_are_rewritten_and_unsupported_ones_rejected(monkeypatch):
    asked = []
    monkeypatch.setattr(P, "stock_kline_tencent", lambda s, *a: asked.append(s))
    D.tx_global_kline("00700", "HK"), D.tx_global_kline("BRK.B", "US"), D.tx_global_index("^hsi")
    assert asked == ["0700.HK", "BRK-B", "^HSI"]
    for bad in ("AAPL", "^N225"):
        with pytest.raises(ValueError, match="只支持"):
            D.tx_global_index(bad)
    with pytest.raises(ValueError, match="只支持"):
        D.us_fiscal_data("fx")


def test_derived_numbers_from_upstream_are_dropped(monkeypatch):
    """合计 / 权重 / 期限价差是派生量,取数层不给,留给 calc 读原始行去算。"""
    monkeypatch.setattr(P, "insider_trades", lambda t, **kw: {"trades": [], "summary": {"net": 1}})
    monkeypatch.setattr(P, "holdings_13f", lambda cik, period: {"holdings": [{"name": "A", "value": 1, "weight": 0.5}], "cik": cik})
    monkeypatch.setattr(P, "vix_term_structure", lambda: {"points": [], "dates_aligned": True, "spreads": {"a": 1}, "shape": "contango"})
    assert D.sec_insider_trades("AAPL") == {"trades": []}
    assert D.sec_13f_holdings(1)["holdings"] == [{"name": "A", "value": 1}]
    assert set(D.vix_term_structure()) == {"points", "dates_aligned"}


# ---------- 映射 ----------
def _bar(day, **kw):
    return {"date": day, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0, **kw}


@pytest.mark.parametrize("market,adjust,unit,currency,words", [
    ("US", "qfq", "美元", "USD", "含分红"), ("HK", "qfq", "港元", "HKD", "等差"), ("HK", "", "港元", "HKD", "断开"),
])
def test_global_kline_currency_and_adjustment(tmp_path, market, adjust, unit, currency, words):
    res = _run(tmp_path, M.global_kline_map, [_bar("2026-12-10"), _bar("2026-12-11", close=1.7)], symbol="X", market=market, args={"adjust": adjust})
    close = _by(res)[f"kline_close_{adjust or 'none'}"]
    assert (close["value"], close["unit"], close["currency"], close["adjustment"], close["period"]) == (1.7, unit, currency, adjust or "none", "2026-12-11")
    assert words in close["note"] and _by(res)["kline_volume"]["unit"] == "股"
    doc = json.loads((tmp_path / res["evidence"][0]["raw_ref"]).read_text(encoding="utf-8"))
    assert doc["attrs"] == {"symbol": "X", "market": market, "interval": "1d", "adjust": adjust or "none"}   # K 线备用靠它核对是不是同一只


@pytest.mark.parametrize("symbol,market", [("^HSI", "HK"), ("HSTECH.HK", "HK"), ("^GSPC", "US"), ("^TWII", "TW")])
def test_index_bars_are_points_in_the_right_market(tmp_path, symbol, market):
    close = _by(_run(tmp_path, M.index_kline_map, [_bar("2026-12-11")], symbol=symbol))["kline_close_none"]
    assert (close["unit"], close["currency"], close["market"]) == ("点", "n/a", market)
    assert "不是美股" not in close["note"]


@pytest.mark.parametrize("symbol,market", [("^TWII", "TW"), ("^FTSE", "US")])
def test_index_envelope_has_the_same_market_as_its_evidence(monkeypatch, tmp_path, capsys, symbol, market):
    import fetch_endpoint

    monkeypatch.setattr(P, "world_index_sina", lambda symbol, num=250: [_bar("2026-12-11")])
    monkeypatch.setattr(sys, "argv", ["fetch_endpoint.py", "--endpoint", "sina_world_index", "--symbol", symbol, "--out-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        fetch_endpoint.main()
    env = json.loads((tmp_path / "fetch" / "sina_world_index.json").read_text(encoding="utf-8"))
    assert exc.value.code == 0 and {env["market"]} == {e["market"] for e in env["evidence"]} == {market}


def test_index_outside_the_market_list_says_where_it_is(tmp_path):
    assert set(M._INDEX_PLACE) == set(P._SINA_INDEX) - {"^TWII"}
    close = _by(_run(tmp_path, M.index_kline_map, [_bar("2026-12-11")], symbol="^FTSE"))["kline_close_none"]
    assert "英国指数,不是美股" in close["note"]


def test_stale_series_is_partial_unless_an_end_was_asked(tmp_path):
    rows = [{"date": _ago(100), "price": 80.0}]
    res = _run(tmp_path, M.energy_prices_map, rows)
    assert res["status"] == "partial" and _ago(100) in res["degraded"]
    assert _run(tmp_path, M.energy_prices_map, rows, args={"end": _ago(99)}).get("status") is None
    assert _run(tmp_path, M.energy_prices_map, [{"date": _ago(6), "price": 80.0}]).get("status") is None
    key = [{"date": _ago(200), "deposit_facility": 2.0, "main_refinancing": 2.1, "marginal_lending": 2.4}]
    assert _run(tmp_path, M.ecb_key_rates_map, key).get("status") is None   # 只在调息日有记录,几个月不动是正常的


def test_policy_rates_take_latest_per_area_and_name_the_old_ones(tmp_path):
    rows = [{"area": "US", "name": "US", "source": "Fed", "date": d, "rate": r} for d, r in ((_ago(9), 4.0), (_ago(3), 3.75))]
    rows.append({"area": "AR", "name": "AR", "source": "BCRA", "date": _ago(400), "rate": 29.0})
    res = _run(tmp_path, M.policy_rates_map, rows)
    assert {e["record_key"]: e["value"] for e in res["evidence"] if e["field"] == "policy_rate"} == {f"US:{_ago(3)}": 3.75, f"AR:{_ago(400)}": 29.0}
    assert res["status"] == "partial" and "AR" in res["degraded"] and "US" not in res["degraded"]


@pytest.mark.parametrize("release,meta,field,unit,currency", [
    ("H10", {"name": "Euro", "quote": "USD per 1 NA", "multiplier": 1}, "fed_h10_rate", "比价", "n/a"),
    ("H6", {"name": "M2", "multiplier": 1e9}, "fed_h6_stock", "十亿美元", "USD"),
    ("H6", {"name": "X", "multiplier": 1e6}, "fed_h6_stock", "百万美元", "USD"),
])
def test_fed_release_unit_follows_multiplier(tmp_path, release, meta, field, unit, currency):
    res = _run(tmp_path, M.fed_release_map, {"release": release, "rows": [{"date": _ago(3), "S": 5.0}, {"date": _ago(2), "S": None}], "series": {"S": meta}})
    e = _by(res)[field]
    assert (e["value"], e["unit"], e["currency"], e["period"]) == (5.0, unit, currency, _ago(3))   # 最新一期是空的就用前一期,日期照实写


def test_bls_missing_indicator_is_partial(tmp_path):
    ok = {"name": "CPI-U", "unit": "index", "seasonally_adjusted": False, "series_id": "CUUR0000SA0", "rows": [{"date": "2026-10", "value": 1.0}, {"date": "2026-11", "value": None}]}
    res = _run(tmp_path, M.us_macro_map, {"indicators": {"cpi": ok, "ppi": {**ok, "rows": []}}})
    assert res["status"] == "partial" and "ppi" in res["degraded"] and _by(res)["bls_cpi"]["period"] == "2026-10"


def test_insider_window_not_fully_read_is_partial(tmp_path):
    t = {"accession": "a", "owner": "O", "role": "CEO", "date": "2026-12-08", "filed": "2026-12-10", "security": "Common Stock", "code": "S", "code_label": "公开市场卖出",
         "acquired_disposed": "D", "shares": 10.0, "price": 5.0, "owned_after": 90.0}
    res = _run(tmp_path, M.insider_trades_map, {"trades": [t, dict(t)], "form4_in_window": 40, "filings_scanned": 30, "days": 90})
    assert res["status"] == "partial" and "40" in res["degraded"]
    shares = [e for e in res["evidence"] if e["field"] == "insider_trade_shares"]
    assert len(shares) == 2 and shares[0]["period"] == "2026-12-08" and shares[0]["as_of"] == "2026-12-10"   # 两笔一模一样的申报都留着;知道的日子是申报日


def test_13f_principal_amount_is_not_shares(tmp_path):
    rows = [{"name": "A", "class": "COM", "cusip": "1", "value": 9, "shares": 5, "share_type": "SH"}, {"name": "B", "class": "NOTE", "cusip": "2", "value": 8, "shares": 7000, "share_type": "PRN"}]
    res = _run(tmp_path, M.holdings_13f_map, {"holdings": rows, "period": "2026-09-30", "filed": "2026-11-16", "accession": "x", "positions": 2, "reported_total": 17, "manager": "M"})
    got = [(e["field"], e["value"], e["unit"], e["currency"]) for e in res["evidence"] if e["field"] in ("form13f_shares", "form13f_principal")]
    assert got == [("form13f_shares", 5, "股", "n/a"), ("form13f_principal", 7000, "美元", "USD")]


def test_13f_put_and_common_stay_separate(tmp_path):
    h = {"name": "APPLE INC", "class": "COM", "cusip": "037833100", "value": 100, "shares": 1, "put_call": None}
    res = _run(tmp_path, M.holdings_13f_map, {"holdings": [h, dict(h, put_call="Put", value=7)], "period": "2026-09-30", "filed": "2026-11-16", "accession": "x", "positions": 2,
                                              "reported_total": 107, "manager": "M"})
    values = {e["record_key"]: e["value"] for e in res["evidence"] if e["field"] == "form13f_value"}
    assert sorted(values.values()) == [7, 100] and all(e["as_of"] == "2026-11-16" for e in res["evidence"])


def test_vix_dates_not_aligned_and_unknown_ids_are_partial(tmp_path):
    points = [{"index": "VIX", "days": 30, "date": "2026-12-11", "close": 23.0}, {"index": "VIX3M", "days": 93, "date": "2026-12-10", "close": 24.0}]
    res = _run(tmp_path, M.vix_term_map, {"points": points, "dates_aligned": False})
    assert res["status"] == "partial" and set(_by(res)) == {"vol_index_vix", "vol_index_vix3m"}
    res = _run(tmp_path, M.openfigi_map, {"AAPL": [{"ticker": "AAPL", "figi": "BBG1", "name": "APPLE"}], "ZZZ": []})
    assert res["status"] == "partial" and "ZZZ" in res["degraded"]


def test_tw_stock_without_trade_is_partial_not_zero(tmp_path):
    row = {"code": "2330", "name": "台積電", "market": "twse", "date": "2026-12-14", "close": None, "open": None, "high": None, "low": None, "volume": 0, "turnover": 0, "trades": 0}
    res = _run(tmp_path, M.tw_stock_map, row, symbol="2330", market="TW")
    assert res["status"] == "partial" and "price" not in _by(res)
    traded = _by(_run(tmp_path, M.tw_stock_map, {**row, "close": 2010.0}, symbol="2330", market="TW"))["price"]
    assert (traded["unit"], traded["currency"], traded["market"]) == ("新台币元", "TWD", "TW")
