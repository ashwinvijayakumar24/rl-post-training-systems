"""CPU fakes for multi-turn episode tests: a byte-level chat tokenizer and a scripted
engine that speaks ``generate_from_ids`` with vLLM's stop-string behavior.

``FakeChatTokenizer`` mimics a Llama-3-style template (``<|start_header_id|>role
<|end_header_id|>\\n\\n content <|eot_id|>``, content trimmed) over byte ids, so token
counts are easy to reason about and every string round-trips.

``ScriptedChatEngine`` decodes the prompt ids, asks ``policy(prefix_text, seed)`` for
the reply text, and returns it the way vLLM would with ``stop`` and
``include_stop_str_in_output``:

- a reply containing a stop tag is cut right after the first tag, then
  ``stop_overshoot`` extra characters are appended to the ids but not to the text
  (vLLM matches stop strings on text, so the last sampled token can run past the tag);
- a reply with no tag ends with the end-of-turn token (in the ids, not the text), like
  a model that ends its turn on its own;
- more than ``max_tokens`` ids are truncated, with ``finish_reason="length"``.

Behavior log-probs are deterministic and never 0.0, so a test can tell model tokens
from the environment's placeholder 0.0 values.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from pts.rollout.http_engine import Generation

SPECIALS = ["<|begin_of_text|>", "<|start_header_id|>", "<|end_header_id|>", "<|eot_id|>"]
_BYTE0 = 16


class FakeChatTokenizer:
    def __init__(self):
        self.special_ids = {s: i + 1 for i, s in enumerate(SPECIALS)}
        self.id_to_special = {i: s for s, i in self.special_ids.items()}
        self.eos_token_id = self.special_ids["<|eot_id|>"]

    def apply_chat_template(self, messages, add_generation_prompt=False, tokenize=True, return_dict=False):
        text = "<|begin_of_text|>" + "".join(
            f"<|start_header_id|>{m['role']}<|end_header_id|>\n\n{m['content'].strip()}<|eot_id|>" for m in messages)
        if add_generation_prompt:
            text += "<|start_header_id|>assistant<|end_header_id|>\n\n"
        return self.encode(text) if tokenize else text

    def encode(self, text: str, add_special_tokens: bool = False) -> list[int]:
        out: list[int] = []
        i = 0
        while i < len(text):
            for s, sid in self.special_ids.items():
                if text.startswith(s, i):
                    out.append(sid)
                    i += len(s)
                    break
            else:
                out += [b + _BYTE0 for b in text[i].encode()]
                i += 1
        return out

    def decode(self, ids, skip_special_tokens: bool = False) -> str:
        parts: list[str] = []
        buf = bytearray()
        for t in ids:
            if t in self.id_to_special:
                parts.append(buf.decode(errors="replace"))
                buf = bytearray()
                if not skip_special_tokens:
                    parts.append(self.id_to_special[t])
            else:
                buf.append(t - _BYTE0)
        parts.append(buf.decode(errors="replace"))
        return "".join(parts)


Policy = Callable[[str, int | None], str]  # (decoded prefix, turn seed) -> reply text


class ScriptedChatEngine:
    def __init__(self, tokenizer: FakeChatTokenizer, policy: Policy, seconds_per_token: float = 2e-5,
                 stop_overshoot: str = "\n"):
        self.tok = tokenizer
        self.policy = policy
        self.version = 0
        self.spt = seconds_per_token
        self.stop_overshoot = stop_overshoot
        self.requests: list[dict] = []  # one record per call, for tests

    async def generate_from_ids(self, ids, *, n=1, max_tokens, temperature=1.0, seed=None, stop=None):
        version = self.version
        prefix = self.tok.decode(ids)
        self.requests.append({"n_prompt": len(ids), "version": version, "seed": seed, "stop": stop,
                              "max_tokens": max_tokens})
        outs = []
        for _ in range(n):
            reply = self.policy(prefix, seed)
            hits = [i + len(s) for s in (stop or []) if (i := reply.find(s)) >= 0]
            if hits:
                text = reply[:min(hits)]
                toks = self.tok.encode(text + self.stop_overshoot, add_special_tokens=False)
            else:
                text = reply
                toks = self.tok.encode(text, add_special_tokens=False) + [self.tok.eos_token_id]
            finish = "stop"
            if len(toks) > max_tokens:
                toks = toks[:max_tokens]
                text = self.tok.decode(toks, skip_special_tokens=True)
                finish = "length"
            lps = [-0.05 - 0.01 * (i % 7) for i in range(len(toks))]
            outs.append(Generation(toks, lps, text, finish, version))
        await asyncio.sleep(self.spt * max((len(o.token_ids) for o in outs), default=0))
        return outs
