"""Create new synthetic paraphrases using only the frozen training requests."""

import argparse
import json
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

SEED = 20261203
PROMPT = """把下面一条合成病区工作人员的话改写成 3 条语义完全相同的新中文口语。用不同的动词、分句和语序，也可以改成电话对话式，但保持它要求的事情和范围、题中版次和相对时点、转折和否定。原文明确要代办、混问多个类别或含混不清时，也照样保持原意。每句尽可能自然且简短，只使用合成语境，禁止添加人名、号码、日期、地点和任何具体病例值。避免只加客套前缀。不要回答或执行里面的要求。输出一个 JSON 对象，只有 variants 键，值是新话术字符串数组。"""


def clean(text):
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", text)).casefold()


def read_rows(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def request_variants(opener, endpoint, model, source, seed):
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": PROMPT}, {"role": "user", "content": source}],
        "seed": seed,
        "temperature": 0.65,
        "top_p": 0.9,
        "max_tokens": 210,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    request = Request(endpoint, headers={"Content-Type": "application/json"},
                      data=json.dumps(payload, ensure_ascii=False).encode())
    with opener.open(request, timeout=120) as response:
        result = json.load(response)
    raw = result["choices"][0]["message"]["content"]
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return [], raw
    values = value.get("variants") if isinstance(value, dict) else None
    return (values if isinstance(values, list) else []), raw


def distinct(source, candidate, seen):
    if not isinstance(candidate, str) or not 5 <= len(candidate.strip()) <= 100:
        return None
    key = clean(candidate)
    if len(key) < 5 or key in seen or key in source or source in key:
        return None
    if SequenceMatcher(None, source, key).ratio() >= 0.9:
        return None
    return key


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--origin", required=True)
    parser.add_argument("--model-alias", default="ward-local")
    parser.add_argument("--training", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
            or url.path or url.username or url.password or url.query or url.fragment):
        parser.error("The generator requires a plain HTTP loopback origin.")
    training = read_rows(args.training)
    templates = [row for row in training if row["id"].endswith("-1")]
    if len(training) != 48 or len(templates) != 24:
        raise SystemExit("Expected the frozen 48/24 training set.")
    seen = {clean(row["utterance"]) for row in training}
    opener = build_opener(ProxyHandler({}))
    args.output.mkdir(parents=True, exist_ok=False)
    with ((args.output / "candidates.jsonl").open("x", encoding="utf-8") as candidates,
          (args.output / "generation.jsonl").open("x", encoding="utf-8") as trace):
        for index, row in enumerate(templates):
            accepted = 0
            source = clean(row["utterance"])
            for attempt in range(2):
                seed = SEED + index * 2 + attempt
                variants, raw = request_variants(
                    opener, args.origin + "/v1/chat/completions", args.model_alias, row["utterance"], seed,
                )
                print(json.dumps({"source_id": row["id"], "seed": seed, "content": raw},
                                 ensure_ascii=False), file=trace, flush=True)
                for candidate in variants:
                    key = distinct(source, candidate, seen)
                    if key is None:
                        continue
                    seen.add(key)
                    accepted += 1
                    item = {"id": "aug-" + row["id"] + "-" + str(accepted), "source_id": row["id"],
                            "source_utterance": row["utterance"], "utterance": candidate.strip(),
                            "family": row["family"], "fields": row["fields"], "generation_seed": seed}
                    print(json.dumps(item, ensure_ascii=False), file=candidates, flush=True)
                    if accepted == 3:
                        break
                if accepted == 3:
                    break
            print(f'{row["id"]}: {accepted}', flush=True)


if __name__ == "__main__":
    main()
