"""
Reader for the Smart Environment v3 store (Smart Connections >= 4.7).

v3 no longer writes vectors into .smart-env/multi/*.ajson. Instead:

  .smart-env/smart_sources/smart_sources.ajson   item metadata (append log)
  .smart-env/smart_sources/<mf_xxx>              raw float32 rows, one per source
  .smart-env/smart_blocks/<mf_xxx>               raw float32 rows, one per block

Each source item (and each entry in its blocks_data) carries
embedding.default[<fingerprint>] = {"file": <mf_xxx>, "file_i": <row>}.
The fingerprint identifies the embedding model; it is
"mf_" + murmur3_32(JSON of the model data) in base 36, ported from the plugin.
Block text is not stored any more, only its line range in the note.
"""
import json
from pathlib import Path
from typing import Dict, Optional, Tuple

import numpy as np

# Plugin model_key -> Python (sentence-transformers) model id for query encoding.
# The plugin runs ONNX conversions of the same weights.
QUERY_MODELS = {
    "TaylorAI/bge-micro-v2": "TaylorAI/bge-micro-v2",
    "Xenova/multilingual-e5-small": "intfloat/multilingual-e5-small",
    "onnx-community/granite-embedding-97m-multilingual-r2-ONNX": "ibm-granite/granite-embedding-97m-multilingual-r2",
    "Snowflake/snowflake-arctic-embed-xs": "Snowflake/snowflake-arctic-embed-xs",
    "Snowflake/snowflake-arctic-embed-s": "Snowflake/snowflake-arctic-embed-s",
}


def _mul32(a: int, b: int) -> int:
    a &= 0xFFFFFFFF
    return ((a & 0xFFFF) * b + ((((a >> 16) * b) & 0xFFFF) << 16)) & 0xFFFFFFFF


def _rotl32(v: int, s: int) -> int:
    v &= 0xFFFFFFFF
    return ((v << s) | (v >> (32 - s))) & 0xFFFFFFFF


def murmur_hash_32_alphanumeric(s: str, seed: int = 0) -> str:
    """Port of the plugin's murmur_hash_32_alphanumeric (char codes masked to 8 bit)."""
    rem = len(s) & 3
    nbytes = len(s) - rem
    h1, i = seed, 0
    while i < nbytes:
        k1 = (ord(s[i]) & 255) | (ord(s[i + 1]) & 255) << 8 | (ord(s[i + 2]) & 255) << 16 | (ord(s[i + 3]) & 255) << 24
        i += 4
        k1 = _mul32(_rotl32(_mul32(k1, 3432918353), 15), 461845907)
        h1 = (_rotl32(h1 ^ k1, 13) * 5 + 3864292196) & 0xFFFFFFFF
    k1 = 0
    if rem >= 3:
        k1 ^= (ord(s[i + 2]) & 255) << 16
    if rem >= 2:
        k1 ^= (ord(s[i + 1]) & 255) << 8
    if rem >= 1:
        k1 ^= ord(s[i]) & 255
        h1 ^= _mul32(_rotl32(_mul32(k1, 3432918353), 15), 461845907)
    h1 ^= len(s)
    h1 ^= h1 >> 16
    h1 = _mul32(h1, 2246822507)
    h1 ^= h1 >> 13
    h1 = _mul32(h1, 3266489909)
    h1 ^= h1 >> 16
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = ""
    while True:
        h1, r = divmod(h1, 36)
        out = digits[r] + out
        if h1 == 0:
            return out


def read_ajson(path: Path) -> Dict:
    """Parse an append-log .ajson file; later lines win, null entries are dropped."""
    content = path.read_text(encoding="utf-8").strip().rstrip(",")
    data = json.loads("{" + content + "}") if content else {}
    return {k: v for k, v in data.items() if v is not None}


def is_v3(smart_env: Path) -> bool:
    return (smart_env / "smart_sources" / "smart_sources.ajson").exists()


def active_model(smart_env: Path) -> Optional[Dict]:
    """Resolve the plugin's default embedding model and its vector fingerprint."""
    env = json.loads((smart_env / "smart_env.json").read_text(encoding="utf-8"))
    default_key = (env.get("embedding_models") or {}).get("default_model_key")
    models = read_ajson(smart_env / "embedding_models" / "embedding_models.ajson")
    data = models.get(f"embedding_models:{default_key}")
    if not data:
        return None
    space_id = (data.get("semantic_profile") or {}).get("embedding_space_id", "")
    fp_data = {
        "provider_key": data.get("provider_key") or "",
        "model_key": data.get("model_key") or "",
        "dimensions": data.get("dims") or data.get("dimensions") or "",
        "max_tokens": int(data.get("max_tokens") or 0),
    }
    if space_id:
        fp_data["embedding_space_id"] = space_id
    fingerprint = "mf_" + murmur_hash_32_alphanumeric(json.dumps(fp_data, separators=(",", ":"), ensure_ascii=False))
    return {
        "model_key": data.get("model_key"),
        "query_model": QUERY_MODELS.get(data.get("model_key")),
        "query_prefix": (data.get("semantic_profile") or {}).get("query_prefix", ""),
        "dims": int(fp_data["dimensions"] or 0),
        "fingerprint": fingerprint,
    }


def snapshot_files(smart_env: Path, fingerprint: str):
    return [
        smart_env / "smart_env.json",
        smart_env / "embedding_models" / "embedding_models.ajson",
        smart_env / "smart_sources" / "smart_sources.ajson",
        smart_env / "smart_sources" / fingerprint,
        smart_env / "smart_blocks" / fingerprint,
    ]


def _rows(path: Path, dims: int) -> np.ndarray:
    if not path.exists() or dims <= 0:
        return np.empty((0, max(dims, 1)), dtype=np.float32)
    raw = np.fromfile(path, dtype="<f4")
    usable = raw.size - raw.size % dims  # tolerate a row being written right now
    return raw[:usable].reshape(-1, dims)


def _ref_vector(entry: Dict, fingerprint: str, rows: Dict[str, np.ndarray], base: Path, dims: int):
    ref = ((entry.get("embedding") or {}).get("default") or {}).get(fingerprint)
    if not ref:
        return None
    file = ref.get("file")
    if file not in rows:
        rows[file] = _rows(base / file, dims)
    i = ref.get("file_i")
    arr = rows[file]
    if not isinstance(i, int) or i < 0 or i >= arr.shape[0]:
        return None
    vec = arr[i]
    if not np.isfinite(vec).all() or float(np.linalg.norm(vec)) == 0.0:
        return None
    return vec


def load_cache(smart_env: Path, model: Dict) -> Tuple[Dict[str, Dict], int]:
    """Build the search cache in the legacy key format; returns (cache, skipped)."""
    fp, dims = model["fingerprint"], model["dims"]
    sources = read_ajson(smart_env / "smart_sources" / "smart_sources.ajson")
    source_rows: Dict[str, np.ndarray] = {}
    block_rows: Dict[str, np.ndarray] = {}
    cache: Dict[str, Dict] = {}
    skipped = 0
    for item in sources.values():
        path = item.get("path")
        if not path:
            continue
        vec = _ref_vector(item, fp, source_rows, smart_env / "smart_sources", dims)
        if vec is not None:
            key = f"smart_sources:{path}"
            cache[key] = {"path": path, "vector": vec, "text": None, "key": key,
                          "lines": [], "metadata": item.get("metadata", {})}
        for block in (item.get("blocks_data") or {}).values():
            # Blocks below min_chars keep stale refs of older models but
            # should_embed=False; only a missing vector for a wanted block counts.
            if not block or not block.get("embedding"):
                continue
            bvec = _ref_vector(block, fp, block_rows, smart_env / "smart_blocks", dims)
            if bvec is None:
                skipped += 1 if block.get("should_embed") else 0
                continue
            key = f"smart_blocks:{block.get('key')}"
            cache[key] = {"path": path, "vector": bvec, "text": None, "key": key,
                          "lines": block.get("lines") or [], "metadata": {}}
    return cache, skipped
