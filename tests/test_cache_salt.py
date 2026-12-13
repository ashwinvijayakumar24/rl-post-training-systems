"""Each policy version gets its own vLLM prefix-cache namespace (stale-KV bug, M2)."""
import asyncio

from pts.rollout.http_engine import HTTPEngine


class _Tok:
    def apply_chat_template(self, msgs, **kw):
        return [1, 2, 3]


def _engine():
    e = HTTPEngine(0, _Tok())
    sent = []

    async def post(path, json=None, params=None):
        sent.append(json)
        return {"choices": [{"token_ids": [7], "logprobs": {"token_logprobs": [-0.1]}, "text": "x",
                             "finish_reason": "stop"}]}

    e.post = post
    return e, sent


ROW = {"id": "g", "prompt": [{"role": "user", "content": "q"}], "answer": "1"}


def test_salt_changes_with_version_and_adapter():
    e, sent = _engine()
    asyncio.run(e.generate_group(ROW, n=1, max_tokens=4))
    e.version = 3
    asyncio.run(e.generate_group(ROW, n=1, max_tokens=4))
    asyncio.run(e.generate_from_ids([1, 2], max_tokens=4))
    asyncio.run(e.greedy([ROW], max_tokens=4))
    e.adapter = "v3"
    asyncio.run(e.generate_from_ids([1, 2], max_tokens=4))
    salts = [p["cache_salt"] for p in sent]
    assert salts == ["policy-v0", "policy-v3", "policy-v3", "policy-v3", "v3-v3"]


def test_trajectory_version_matches_salt_version():
    e, sent = _engine()
    e.version = 5
    (t,) = asyncio.run(e.generate_group(ROW, n=1, max_tokens=4))
    assert t.policy_version == 5 and sent[0]["cache_salt"].endswith("-v5")


def test_salt_meets_vllm_rules():
    """vLLM: at most 128 characters, no '@', '/', '\\' or NUL (BadRequest otherwise)."""
    e, _ = _engine()
    for adapter in (None, "v12", "org/name@x\\y\x00" + "a" * 300):
        e.adapter = adapter
        salt = e.cache_salt(10**9)
        assert len(salt) <= 128
        assert not any(c in salt for c in "@/\\\x00")
