"""The llama.cpp steer backend (llama-cpp-python, a GGUF file): states are read through the context's eval callback, which sees each
layer's output tensor (l_out-<il>); steering is a control vector set on the context for one reply. Called only through shared.steer,
on its one model thread and under its lock. llama_cpp is imported only when a model loads, so this module imports anywhere."""
import ctypes
import json
import re
from typing import Any

import numpy as np

SCALE = 1.5  # eps is stored in MLX units: the spike needed 0.12 here where MLX needed 0.08. shortcut: measured once on Qwen3.5-4B, remeasure per model
name = ""
n = 0
_L: dict[str, Any] = {}  # llm, the callback (kept alive while the context lives), the chat formatter, and what the callback grabs this call
_OUT = re.compile(rb"^l_out-(\d+)$")


def _ggml() -> Any:
    from llama_cpp import _ggml as g

    lib = g.libggml
    lib.ggml_get_name.restype, lib.ggml_get_name.argtypes = ctypes.c_char_p, [ctypes.c_void_p]
    lib.ggml_nrows.restype, lib.ggml_nrows.argtypes = ctypes.c_int64, [ctypes.c_void_p]
    lib.ggml_nelements.restype, lib.ggml_nelements.argtypes = ctypes.c_int64, [ctypes.c_void_p]
    lib.ggml_backend_tensor_get.restype = None
    lib.ggml_backend_tensor_get.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
    return lib


def _cb(t: int, ask: bool, _: Any) -> bool:
    """ggml_backend_sched_eval_callback. ask: do we want this tensor (only while a read runs, so generation keeps its graph whole)?
    Not ask: it is computed; copy its last row, or add its rows to the running mean. Always True then, or the graph stops."""
    try:
        g = _L.get("grab")
        if g is None:
            return not ask
        lib = _L["ggml"]
        m = _OUT.match(lib.ggml_get_name(t) or b"")
        if ask:
            return bool(m)
        rows = lib.ggml_nrows(t)
        if not m or rows == 0 or ctypes.c_int.from_address(t).value != 0:  # 0: GGML_TYPE_F32, the type l_out is
            return True
        width = lib.ggml_nelements(t) // rows
        mean = _L.get("pool") == "mean"
        buf = np.empty((rows if mean else 1, width), np.float32)
        lib.ggml_backend_tensor_get(t, buf.ctypes.data, 0 if mean else (rows - 1) * width * 4, buf.nbytes)  # it may live on the GPU
        il = int(m.group(1))
        if mean:  # a long text comes in several batches
            s, c = g.get(il, (0, 0))
            g[il] = (s + buf.sum(0), c + rows)
        else:
            g[il] = (buf[0], 1)
    except Exception:
        pass
    return True


def load(model_name: str) -> None:
    global name, n
    if _L.get("name") == model_name:
        return
    unload()
    import llama_cpp
    from llama_cpp import llama_chat_format
    from llama_cpp import llama_cpp as C

    cb = C.ggml_backend_sched_eval_callback(_cb)
    real = C.llama_context_default_params

    def with_cb() -> Any:  # Llama() builds its context from these defaults, and takes no callback of its own
        p = real()
        p.cb_eval, p.cb_eval_user_data = cb, None
        return p

    C.llama_context_default_params = with_cb
    try:
        llm = llama_cpp.Llama(model_name.removeprefix("gguf:"), n_gpu_layers=-1, n_ctx=4096, verbose=False)
    finally:
        C.llama_context_default_params = real
    tpl = llm.metadata.get("tokenizer.chat_template")
    if not tpl:
        llm.close()
        raise RuntimeError("This GGUF has no chat template.")
    text = lambda i: llm._model.token_get_text(i) if i != -1 else ""
    fmt = llama_chat_format.Jinja2ChatFormatter(template=tpl, eos_token=text(llm.token_eos()), bos_token=text(llm.token_bos()))
    _L.update(name=model_name, llm=llm, cb=cb, fmt=fmt, ggml=_ggml(), grab=None, pool="last", C=C)
    name, n = model_name, C.llama_model_n_layer(llm._model.model)


def unload() -> None:
    global name, n
    import gc

    if llm := _L.get("llm"):
        llm.close()
    _L.clear()
    name, n = "", 0
    gc.collect()


def _prompt(text: str | list[dict[str, str]]) -> str:
    msgs = [{"role": "user", "content": text}] if isinstance(text, str) else text
    return _L["fmt"](messages=msgs, enable_thinking=False).prompt  # without it Qwen3.5 opens every reply with "Thinking Process:"


def _tokens(text: str) -> list[int]:
    llm = _L["llm"]
    ids = llm.tokenize(text.encode(), add_bos=True, special=True)
    return ids[1:] if len(ids) > 1 and ids[0] == ids[1] == llm.token_bos() else ids  # a template that writes its own BOS


def _fresh() -> None:
    llm = _L["llm"]
    llm.reset()
    llm._ctx.kv_cache_clear()  # nothing reused from the last text: its states were made under another vector


def states(texts: list[str], pool: str, raw: bool) -> np.ndarray:
    llm, out = _L["llm"], []
    width = llm.n_embd()
    try:
        for t in texts:
            _L["grab"], _L["pool"] = {}, pool
            _fresh()
            llm.eval(_tokens(t if raw else _prompt(t)))
            g = _L["grab"]
            out.append(np.stack([g[i][0] / g[i][1] if i in g else np.zeros(width, np.float32) for i in range(n)]))
    finally:
        _L["grab"], _L["pool"] = None, "last"
    return np.stack(out, axis=1)


def generate(messages: list[dict], add: dict[int, np.ndarray], max_tokens: int, temp: float, schema: dict | None) -> str:
    from llama_cpp import LlamaGrammar

    llm, C = _L["llm"], _L["C"]
    width = llm.n_embd()
    try:
        if add:
            data = np.zeros((n - 1, width), np.float32)  # row il-1 steers layer il: llama.cpp keeps no row for layer 0
            for i, v in add.items():
                data[i - 1] = v
            if C.llama_set_adapter_cvec(llm._ctx.ctx, data.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), data.size, width, min(add), max(add)):
                raise RuntimeError("llama.cpp refused the control vector.")
        _fresh()
        grammar = LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False) if schema else None
        r = llm.create_completion(_tokens(_prompt(messages)), max_tokens=max_tokens, temperature=temp, grammar=grammar)
        return r["choices"][0]["text"]
    finally:
        C.llama_set_adapter_cvec(llm._ctx.ctx, None, 0, width, -1, -1)  # data NULL: cleared
