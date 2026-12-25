#!/usr/bin/env python3
"""Compare the Python and JavaScript policy SDKs on synthetic CEL expressions.

From the repository root, after installing both SDKs' development dependencies:
    python/.venv/bin/python scripts/differential_policy.py --seed 7
The generated expressions and input maps are reproducible. The report includes
all new disagreements with each SDK's verdict and whether its linter warned.
"""

import argparse
import json
import logging
import random
import subprocess
import tempfile
from pathlib import Path

from warrant.policy import CelPolicyEngine, PolicyBundle, PolicyError, lint_clause

ROOT = Path(__file__).resolve().parents[1]
NODE_SCRIPT = Path(__file__).with_name("differential_policy.mjs")


def generate(seed):
    rng = random.Random(seed)
    amount = rng.randint(2, 99)
    fraction = rng.randint(1, 9) / 10
    text = rng.choice(["café", "😀", "चाँद", "branch"])
    flags = rng.sample(["vip", "pep", "verified", "new"], 2)
    examples = [
        ("true", {}),
        ("foir <= 0.45", {"foir": 0}),
        ("amount > 0.5", {"amount": amount}),
        ("amount == 0.0", {"amount": 0}),
        ("amount == 1.0", {"amount": 1}),
        ("a + b > 1", {"a": amount, "b": fraction}),
        ("a - b < 0", {"a": 0, "b": fraction}),
        ("a * b > 1", {"a": amount, "b": fraction}),
        ("a / b == 0", {"a": -1, "b": 2}),
        ("a % b == -1", {"a": -1, "b": 2}),
        ("a / b < 1", {"a": amount, "b": amount + 1}),
        ("double(a) / double(b) < 1.0", {"a": amount, "b": amount + 1}),
        ("a / b > 0", {"a": amount, "b": 0}),
        ("a == b", {"a": amount, "b": float(amount)}),
        ("a < b", {"a": amount, "b": amount + fraction}),
        ("a == b", {"a": False, "b": 0}),
        ("a == b", {"a": "1", "b": 1}),
        ("a != null", {"a": 0}),
        ("size(text) == 1", {"text": "😀"}),
        ("text.contains('a')", {"text": text}),
        ("text.matches('^.$')", {"text": "😀"}),
        ("text.startsWith('b')", {"text": text}),
        ("flags.all(f, size(f) > 2)", {"flags": flags}),
        ("flags.exists(f, f == 'vip')", {"flags": flags}),
        ("flags.exists_one(f, f == 'vip')", {"flags": flags}),
        ("flags[0] == flags[1]", {"flags": flags}),
        ("flags[2] == 'vip'", {"flags": flags}),
        ("flags[-1] == 'vip'", {"flags": flags}),
        ("1 in flags", {"flags": [1.0, "1"]}),
        ("size(flags) == 0", {"flags": []}),
        ("flags.all(f, f == 'vip')", {"flags": []}),
        ("has(applicant.score)", {"applicant": {"score": None}}),
        ("has(applicant.score)", {"applicant": {}}),
        ("applicant.score > 0 && false", {"applicant": {}}),
        ("applicant.score > 0 || true", {"applicant": {}}),
        ("false && applicant.score > 0", {"applicant": {}}),
        ("true || applicant.score > 0", {"applicant": {}}),
        ("'score' in applicant", {"applicant": {"score": amount}}),
        ("applicant['score'] > 0", {"applicant": {"score": amount}}),
        ("timestamp(at) < timestamp('2026-01-01T00:00:00Z')", {"at": "2025-12-31T23:00:00Z"}),
        ("timestamp(at).getHours() == 0", {"at": "2026-01-01T00:00:00Z"}),
        ("timestamp(at) + duration('1h') == timestamp('2026-01-01T01:00:00Z')", {"at": "2026-01-01T00:00:00Z"}),
        ("timestamp(at) < timestamp('2026-01-01T00:00:00Z')", {"at": "invalid"}),
        ("duration(elapsed) > duration('30s')", {"elapsed": "60s"}),
    ]
    return [{"when": when, "inputs": inputs} for when, inputs in examples]


def python_results(cases):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory, "policy.json")
        for case in cases:
            path.write_text(json.dumps({"policy_id": "DIFF", "version": "1", "classes": ["t.run"],
                                        "fail_mode": "escalate", "default": "deny",
                                        "clauses": [{"id": "x", "when": case["when"], "result": "allow"}]}), encoding="utf-8")
            try:
                verdict = CelPolicyEngine(PolicyBundle.load(path)).evaluate("t.run", case["inputs"])
                result = "error" if verdict.flagged else verdict.result == "allow"
            except PolicyError:
                result = "error"
            yield {"result": result, "lint": bool(lint_clause(case["when"]))}


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    cases = generate(args.seed)
    done = subprocess.run(["node", str(NODE_SCRIPT)], input=json.dumps(cases),
                          capture_output=True, text=True, check=True, timeout=120)
    javascript = json.loads(done.stdout)
    python = list(python_results(cases))
    if len(javascript) != len(cases):
        raise RuntimeError("JavaScript did not evaluate every case")
    if python[0]["result"] is not True or javascript[0]["result"] is not True:
        raise RuntimeError("both SDKs must evaluate the literal true before comparing cases")
    differences = [{**case, "python": py["result"], "javascript": js["result"],
                    "python_lint": py["lint"], "javascript_lint": js["lint"]}
                   for case, py, js in zip(cases, python, javascript) if py["result"] != js["result"]]
    known = json.loads((ROOT / "conformance" / "policy-cases.json").read_text(encoding="utf-8"))["divergent"]
    for difference in differences:
        difference["already_pinned"] = any(
            json.dumps({key: difference[key] for key in ("when", "inputs", "python", "javascript")}, sort_keys=True)
            == json.dumps({key: case[key] for key in ("when", "inputs", "python", "javascript")}, sort_keys=True)
            for case in known
        )
    print(json.dumps({"seed": args.seed, "evaluated": len(cases), "differences": differences}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
