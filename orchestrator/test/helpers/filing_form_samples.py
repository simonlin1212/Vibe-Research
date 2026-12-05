"""Build offline comparison inputs with the product's two filing mappers."""
import json
import sys
from pathlib import Path

scripts = Path(__file__).resolve().parents[3] / ".agents/skills/data-access/scripts"
sys.path.insert(0, str(scripts))
from common import result_skeleton
from sources import gve_form4a
from sources.mappers_global import sec_filings_map


def envelope(endpoint, source, mapper, payload):
    ctx = dict(script=endpoint, endpoint=endpoint, source=source, symbol="NVDA", market="US", raw_ref=None)
    mapped = mapper(payload, ctx)
    return {**result_skeleton(endpoint, "NVDA", "US"), "used_sources": [source],
            "primary_source": source, "status": "partial" if mapped["missing"] else "ok", **mapped}


def sec(form, description, accession):
    filing = {"form": form, "description": description, "accession_number": accession,
              "date": gve_form4a.FILING_DATE}
    return envelope("sec_filings", "sec", sec_filings_map,
                    {"company_name": "NVIDIA", "cik": "0001045810", "filings": [filing]})


if __name__ == "__main__":
    accession = gve_form4a.ACCESSION
    synthetic_owner = {"form": "4/A", "node_text": "", "reporting_owner_cik": "0000000001",
                       "reporting_owner_name": "Synthetic owner", "role_director": False}
    print(json.dumps({
        "gve": envelope("gve_us_form4a_offline", "gve_v5_ro", gve_form4a.map_sample, synthetic_owner),
        "same": sec("4/A", "", accession),
        "different": sec("4", "", accession),
        "described": sec("4/A", "Example description", accession),
        "other": sec("4", "", "0000000001-26-000001"),
        "untyped": sec(None, "4/A mentioned in a title", accession),
    }))
