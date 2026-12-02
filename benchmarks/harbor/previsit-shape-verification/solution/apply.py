"""Install the reference bounded audit in the frozen historical exercise."""

import sys
from pathlib import Path

target = Path(sys.argv[1]) / "continucare_v2/previsit_adaptive.py"
source = target.read_text()
marker = "def rehearse(profile: dict) -> dict:"
addition = '''def field_check(discovery):
    result = {"state": "not_run", "counterexamples": []}
    if discovery["decision"] not in ("compare", "no_dependency"):
        return result
    rule = sum(1 << bit for bit, field in enumerate(PAPER) if field in discovery["fields"])
    prior = discovery["controls"] + [step["trace"] for step in discovery["steps"]]
    known = {shape: observation(trace, shape) for shape in range(8) for trace in prior
             if trace.get("case") == f"paper-{shape}"}
    missing = [shape for shape in range(8) if shape not in known]
    for trace in probe(missing):
        for shape in missing:
            if trace.get("case") == f"paper-{shape}":
                known[shape] = observation(trace, shape)
    mismatch = [shape for shape in range(8) if known.get(shape) is not None and known[shape] != blocks(rule, shape)]
    state = "unverified" if any(known.get(shape) is None for shape in range(8)) else "confirmed"
    return {"state": "contradicted" if mismatch else state, "counterexamples": mismatch}


'''
condition = '    if discovery["decision"] == "compare":'
assert source.count(marker) == source.count(condition) == 1
target.write_text(source.replace(marker, addition + marker).replace(condition, '''    report["shape_check"] = field_check(discovery)
    if discovery["decision"] == "compare" and report["shape_check"]["state"] == "confirmed":'''))
