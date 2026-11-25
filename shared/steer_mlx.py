"""The MLX steer backend: each decoder layer wrapped in a Tap that adds this call's vector to its output and keeps its state.
Called only through shared.steer, on its one model thread and under its lock."""
from typing import Any

import numpy as np

SCALE = 1.0  # eps is in MLX units everywhere: this backend's are the reference
name = ""
n = 0
_M: dict[str, Any] = {}  # loaded model: name, model, tokenizer, layers, and what the taps do this call


def _load(model_name: str) -> dict[str, Any]:
    if _M.get("name") == model_name:
        return _M
    import mlx.nn as nn
    from mlx_lm import load as mlx_load

    model, tok = mlx_load(model_name)
    inner = model
    for p in ("language_model", "model"):
        inner = getattr(inner, p, inner)

    class Tap(nn.Module):
        """One decoder layer as before, plus: add this call's vector to its output, and keep its last-token state."""
        def __init__(self, layer: Any, i: int):
            super().__init__()
            self.layer, self.i, self.is_linear = layer, i, getattr(layer, "is_linear", False)

        def __getattr__(self, k: str) -> Any:  # a model may read its layers' own fields (Gemma: layer_type)
            try:
                return super().__getattr__(k)
            except AttributeError:
                return getattr(super().__getattr__("layer"), k)

        def __call__(self, x: Any, *a: Any, **kw: Any) -> Any:  # other models pass more than mask and cache
            out = self.layer(x, *a, **kw)
            h = out[0] if isinstance(out, tuple) else out  # Gemma's layers return (hidden, kv, offset)
            if (v := _M["add"].get(self.i)) is not None:
                h = h + v
            if _M["grab"] is not None:
                _M["grab"][self.i] = h.mean(axis=1) if _M.get("pool") == "mean" else h[:, -1, :]
            return (h, *out[1:]) if isinstance(out, tuple) else h

    for i, layer in enumerate(inner.layers):  # pipeline_layers is the same list, so both paths see the taps
        inner.layers[i] = Tap(layer, i)
    _M.clear()
    _M.update(name=model_name, model=model, tok=tok, n=len(inner.layers), add={}, grab=None, norm={})
    return _M


def load(model_name: str) -> None:
    global name, n
    m = _load(model_name)
    name, n = m["name"], m["n"]


def unload() -> None:
    global name, n
    import gc

    import mlx.core as mx
    _M.clear()
    name, n = "", 0
    gc.collect()
    (getattr(mx, "clear_cache", None) or mx.metal.clear_cache)()


def _prompt(tok: Any, text: str | list[dict[str, str]]) -> str:
    msgs = [{"role": "user", "content": text}] if isinstance(text, str) else text
    try:
        return tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
    except TypeError:
        return tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)


def states(texts: list[str], pool: str, raw: bool) -> np.ndarray:
    import mlx.core as mx

    m, out = _M, []
    try:
        for t in texts:
            m["grab"], m["pool"] = {}, pool
            ids = mx.array(m["tok"].encode(t if raw else _prompt(m["tok"], t)))[None]
            m["model"](ids)
            out.append(np.stack([np.array(m["grab"][i][0].astype(mx.float32)) for i in range(m["n"])]))
    finally:
        m["grab"], m["pool"] = None, "last"
    return np.stack(out, axis=1)


def generate(messages: list[dict], add: dict[int, np.ndarray], max_tokens: int, temp: float, schema: dict | None) -> str:
    """schema is not enforced on MLX: the prompt asks for the JSON and the caller parses it, as before."""
    import mlx.core as mx
    from mlx_lm import generate as gen
    from mlx_lm.sample_utils import make_sampler

    m = _M
    m["add"] = {i: mx.array(v.astype(np.float32)) for i, v in add.items()}
    try:
        return gen(m["model"], m["tok"], _prompt(m["tok"], messages), max_tokens=max_tokens, sampler=make_sampler(temp=temp))
    finally:
        m["add"] = {}
