"""Thin policy subprocess. Its JSON input omits case IDs, strata, questions, counterfactual packets and grading data."""

import importlib.util
import json
import sys
from pathlib import Path


def load(path):
    path = Path(path).resolve()
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location("frozen_policy_adapter", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main():
    policy_module = load(sys.argv[1])
    for line in sys.stdin:
        case = json.loads(line)
        policy = policy_module.new_policy()
        for scope, source, usable in case["history"]:
            policy.observe(scope, source, usable)
        selected = policy.choose(case["scope"], tuple(case["eligible"]))
        if selected is not None and not isinstance(selected, str):
            raise TypeError("choose must return one source name or None")
        print(json.dumps(selected))


if __name__ == "__main__":
    main()
