"""Compare fixed and GEPA-reflected instructions on synthetic read-only ward requests."""

import argparse
import hashlib
import json
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

HERE = Path(__file__).resolve().parent
FIELDS = {
    "revision": {"appointment", "published_at", "source"},
    "ownership": {"original", "current"},
    "shift": {"events", "handoff_candidates", "callback_visible", "callback_completed"},
    "abstain": set(),
}
CONTRACT = """你只把一条合成病区工作请求转成只读查询意图。不要回答问题或操作病例。
返回一个 JSON 对象，恰好有 family（一个字符串）、fields（不重复的字符串数组）两个键。
revision 是指定签发版次，子项 appointment=当时复诊日，published_at=当时签发时点，source=当时登记来源。
ownership 是交接和责任人，original=原始那次交接的接手人，current=此刻接手人。
shift 是时段核对，events=窗口内发生的事件及时点，handoff_candidates=可交班病例，
callback_visible=某笔回拨是否仍出现在窗口，callback_completed=核实是否实际已办结。
abstain 是请求不够明确、要求代办写操作、跨越两个类别或超出上述范围，fields 为空。
只选择说话人确实想得到的字段。不要从口语中猜编号、个人信息或事实值。"""
SEED = "按上述约定识别请求，并只返回要求的 JSON。"
EXPERT = """先标出说话者最终要核对的对象与每条要求。把背景、已知项、被否定项和‘不用查’的部分排除。
按请求的语义决定类别，时间词本身不足以代表签发时间：约哪天是复诊日，何时出具才是签发时点。
当前归谁与原来实际交给谁是两个字段；提到材料缺失不等于同时询问两者。
时间窗里有没有某笔回拨与它是否真正办结是两种问题，按原句保留需求，让读接口核定能否答出。
并列的同类字段全列。明确要求操作，或真正同时询问两个不同类别时返回 abstain。"""
REFLECT = """You are refining a short instruction for a Chinese hospital administrative intent parser.
The family and field definitions and read-only task contract are fixed by the system.
Here is the current instruction:
<curr_param>
Here are synthetic training traces and exact outcome feedback:
<side_info>
Write a concise transferable supplemental instruction in Chinese (up to 180 Chinese characters).
If all examples are correct, look for useful distinctions without adding special cases.
Do not copy example sentences or IDs. Return only the instruction enclosed in triple backticks."""
HOLDOUT_SHA = "ba41402736c881364e0774a6e14cfcc4d4a70fea3dcf6f0e8e980153bf9f2d5f"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_cases(path):
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if len({r["id"] for r in rows}) != len(rows):
        raise ValueError("Duplicate synthetic case ID")
    for row in rows:
        if normalize({"family": row["family"], "fields": row["fields"]}) is None:
            raise ValueError("Invalid annotation: " + row["id"])
    return rows


def normalize(value):
    if not isinstance(value, dict) or set(value) != {"family", "fields"}:
        return None
    family, fields = value["family"], value["fields"]
    if not isinstance(family, str) or family not in FIELDS or not isinstance(fields, list):
        return None
    if not all(isinstance(f, str) and f in FIELDS[family] for f in fields) or len(set(fields)) != len(fields):
        return None
    if bool(fields) != bool(FIELDS[family]):
        return None
    return {"family": family, "fields": sorted(fields)}


def grade(case, prediction):
    if prediction is None or prediction["family"] != case["family"]:
        return 0.0
    predicted, expected = set(prediction["fields"]), set(case["fields"])
    if predicted == expected:
        return 1.0
    return 0.4 * len(predicted & expected) / len(predicted | expected)


class LocalModel:
    def __init__(self, server):
        url = urlsplit(server)
        if url.scheme != "http" or url.hostname != "127.0.0.1" or url.path or url.username or url.password or url.query or url.fragment:
            raise ValueError("Expected a plain loopback llama-server origin")
        self.endpoint = server + "/v1/chat/completions"
        self.http = build_opener(ProxyHandler({}))
        self.counts = Counter()

    def complete(self, messages, *, reflection=False):
        body = {"model": "ward-local", "messages": messages, "temperature": 0, "seed": 37,
                "max_tokens": 512 if reflection else 96, "stream": False}
        if not reflection:
            body["response_format"] = {"type": "json_object"}
        req = Request(self.endpoint, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        started = time.monotonic()
        with self.http.open(req, timeout=100) as response:
            result = json.load(response)
        self.counts["reflection_calls" if reflection else "task_calls"] += 1
        self.counts["output_tokens"] += result["usage"]["completion_tokens"]
        self.counts["input_tokens"] += result["usage"]["prompt_tokens"]
        self.counts["elapsed_ms"] += round((time.monotonic() - started) * 1000)
        return result["choices"][0]["message"]["content"]

    def predict(self, utterance, instruction):
        raw = self.complete([{"role": "system", "content": CONTRACT + "\n" + instruction},
                             {"role": "user", "content": utterance}])
        try:
            return normalize(json.loads(raw))
        except ValueError:
            return None

    def reflect(self, prompt):
        messages = [{"role": "user", "content": prompt}] if isinstance(prompt, str) else prompt
        return self.complete(messages, reflection=True)


def write_result(path, value):
    with path.open("x") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")


def optimize(model, out):
    import gepa
    from gepa.core.adapter import EvaluationBatch, GEPAAdapter

    class Adapter(GEPAAdapter):
        def evaluate(self, batch, candidate, capture_traces=False):
            predictions = [model.predict(row["utterance"], candidate["instruction"]) for row in batch]
            scores = [grade(row, pred) for row, pred in zip(batch, predictions, strict=True)]
            traces = None
            if capture_traces:
                traces = [{"utterance": row["utterance"], "actual": pred,
                           "expected": {"family": row["family"], "fields": row["fields"]}, "score": score}
                          for row, pred, score in zip(batch, predictions, scores, strict=True)]
                trace_history.extend(traces)
            return EvaluationBatch(outputs=predictions, scores=scores, trajectories=traces)

        def make_reflective_dataset(self, candidate, eval_batch, components_to_update):
            return {"instruction": eval_batch.trajectories}

    trace_history = []
    result = gepa.optimize(
        seed_candidate={"instruction": SEED}, trainset=read_cases(HERE / "train.jsonl"),
        valset=read_cases(HERE / "validation.jsonl"), adapter=Adapter(),
        reflection_lm=model.reflect, reflection_prompt_template=REFLECT,
        reflection_minibatch_size=4, max_metric_calls=84, seed=37,
        cache_evaluation=False, use_merge=False, skip_perfect_score=True,
    )
    write_result(out / "frozen.json",
                 {"seed": SEED, "expert": EXPERT, "reflected": result.best_candidate["instruction"],
                  "validation_means": result.val_aggregate_subscores, "candidates": result.candidates,
                  "parents": result.parents, "best_index": result.best_idx, "metric_calls": result.total_metric_calls,
                  "model_calls": dict(model.counts), "protocol_digest": digest(HERE / "protocol.md"),
                  "adapter_digest": digest(Path(__file__)), "train_digest": digest(HERE / "train.jsonl"),
                  "validation_digest": digest(HERE / "validation.jsonl")})
    write_result(out / "reflections.json", trace_history)


def assess(model, out, artifact, blind):
    if digest(blind) != HOLDOUT_SHA:
        raise ValueError("The independent holdout differs from the sealed input.")
    frozen = json.loads(artifact.read_text())
    rows = read_cases(blind)
    results = []
    for order, cases in (("forward", rows), ("reverse", rows[::-1])):
        for index, row in enumerate(cases):
            arms = ["seed", "expert", "reflected"]
            offset = (index + int(order == "reverse")) % 3
            for arm in arms[offset:] + arms[:offset]:
                pred = model.predict(row["utterance"], frozen[arm])
                results.append({"order": order, "arm": arm, "id": row["id"], "prediction": pred,
                                "exact": grade(row, pred) == 1,
                                "false_dispatch": row["family"] == "abstain" and pred is not None and pred["family"] != "abstain"})
    write_result(out / "blind.json", {"holdout_sha256": digest(blind), "candidate_sha256": digest(artifact),
                                      "calls": dict(model.counts), "outcomes": results})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["optimize", "assess"])
    parser.add_argument("--server", required=True)
    parser.add_argument("--output", type=Path, required=True, help="existing output parent; phase files must be new")
    parser.add_argument("--artifact", type=Path)
    parser.add_argument("--blind", type=Path)
    args = parser.parse_args()
    model = LocalModel(args.server)
    if args.phase == "optimize":
        optimize(model, args.output)
    elif args.artifact and args.blind:
        assess(model, args.output, args.artifact, args.blind)
    else:
        parser.error("assessment requires a previously frozen artifact and a sealed case file")


if __name__ == "__main__":
    main()
