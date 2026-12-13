import torch

from pts.sync.full_weights import add_tied_head, is_tied, serving_tensors


class _Cfg:
    def __init__(self, tied):
        self.tie_word_embeddings = tied


class _Tiny(torch.nn.Module):
    def __init__(self, tied):
        super().__init__()
        self.config = _Cfg(tied)
        self.model = torch.nn.Module()
        self.model.embed_tokens = torch.nn.Embedding(5, 3)
        self.lm_head = torch.nn.Linear(3, 5, bias=False)
        if tied:
            self.lm_head.weight = self.model.embed_tokens.weight


def test_tied_model_sends_lm_head_equal_to_embedding():
    m = _Tiny(tied=True)
    names = [n for n, _ in m.named_parameters()]
    assert "lm_head.weight" not in names  # HF-style dedup of the tied parameter
    t = dict(serving_tensors(m))
    assert torch.equal(t["lm_head.weight"], t["model.embed_tokens.weight"])
    assert t["lm_head.weight"].dtype == torch.bfloat16


def test_untied_model_is_unchanged():
    m = _Tiny(tied=False)
    assert not is_tied(m)
    t = serving_tensors(m)
    assert [n for n, _ in t] == [n for n, _ in m.named_parameters()]


def test_add_tied_head_is_idempotent():
    x = [("model.embed_tokens.weight", torch.ones(2, 2))]
    once = add_tied_head(x, True)
    assert add_tied_head(once, True) == once and len(once) == 2
