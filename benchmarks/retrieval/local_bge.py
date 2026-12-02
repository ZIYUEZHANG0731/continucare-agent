"""Offline comparison with one pinned Chinese encoder. Imported only on explicit opt-in."""

import hashlib
import json
import os
from pathlib import Path

REVISION = "7999e1d3359715c523056ef9478215996d62a620"
ASSETS = {
    "config.json": (776, "3853a7979202c348751b753e36f579c41d8da7d36af617d3d907e1fc9b441f2a"),
    "tokenizer.json": (439125, "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26"),
    "model.safetensors": (95827648, "354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026"),
}
QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


def verified_bytes(directory: Path, name: str) -> bytes:
    path = directory / name
    size, digest = ASSETS[name]
    if not path.is_file() or path.stat().st_size != size:
        raise ValueError(f"Missing or incomplete local asset: {name}")
    contents = path.read_bytes()
    if hashlib.sha256(contents).hexdigest() != digest:
        raise ValueError(f"Asset SHA-256 differs from the pinned revision: {name}")
    return contents


class Encoder:
    def __init__(self, directory: Path):
        config = json.loads(verified_bytes(directory, "config.json"))
        tokenizer = verified_bytes(directory, "tokenizer.json").decode()
        weights = verified_bytes(directory, "model.safetensors")
        os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
        import torch
        from safetensors.torch import load
        from tokenizers import Tokenizer
        from transformers import BertConfig, BertModel

        torch.set_num_threads(2)
        self.torch = torch
        self.tokenizer = Tokenizer.from_str(tokenizer)
        self.tokenizer.enable_padding(pad_id=0, pad_token="[PAD]")
        self.tokenizer.enable_truncation(max_length=512)
        self.model = BertModel(BertConfig.from_dict(config))
        state = load(weights)
        state.pop("embeddings.position_ids")  # Deterministic buffer stored by this revision.
        self.model.load_state_dict(state, strict=True)
        self.model.eval()

    def encode(self, texts):
        torch = self.torch
        vectors = []
        with torch.inference_mode():
            for i in range(0, len(texts), 4):
                batch = self.tokenizer.encode_batch(texts[i:i+4])
                ids = torch.tensor([row.ids for row in batch], dtype=torch.long)
                mask = torch.tensor([row.attention_mask for row in batch], dtype=torch.long)
                cls = self.model(input_ids=ids, attention_mask=mask).last_hidden_state[:, 0]
                vectors.append(torch.nn.functional.normalize(cls, dim=1))
        return torch.cat(vectors)
