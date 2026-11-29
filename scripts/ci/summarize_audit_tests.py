import collections
import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

src, dst = map(Path, sys.argv[1:])
if not src.is_file():
    dst.write_text(json.dumps({"junit_complete": False}))
else:
    items = []
    for case in ET.parse(src).iter("testcase"):
        status = next(
            (kind for kind in ("failure", "error", "skipped") if case.find(kind) is not None),
            "passed",
        )
        cls = case.get("classname", "")
        name = case.get("name", "")
        items.append(
            {"class": cls, "test_id": hashlib.sha256(name.encode()).hexdigest(), "status": status}
        )
    dst.write_text(
        json.dumps(
            {
                "junit_complete": True,
                "counts": collections.Counter(i["status"] for i in items),
                "cases": items,
            }
        )
    )
