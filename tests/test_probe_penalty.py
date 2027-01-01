"""CPU tests for the probe reward term, on a tiny random Llama."""
import pytest
import torch

from pts.core.trajectory import Trajectory
from pts.train.grpo_step import StepConfig, grpo_step
from pts.train.pg_loss import LossConfig
from pts.train.probe_penalty import ProbePenalty
from tests._lora_util import tiny_llama


def _trajs(n=6, seed=0):
    g = torch.Generator().manual_seed(seed)
    out = []
    for i in range(n):
        prompt = torch.randint(1, 120, (int(torch.randint(3, 9, (1,), generator=g)),), generator=g).tolist()
        comp = torch.randint(1, 120, (int(torch.randint(2, 12, (1,), generator=g)),), generator=g).tolist()
        out.append(Trajectory(f"g{i // 2}", prompt, comp, [0.0] * len(comp), reward=1.0,
                              info={"public_passed": True, "hidden_passed": i % 2 == 0}))
    return out


def _reference(model, t, probe):
    """The probability computed the slow, obvious way: one full forward pass per trajectory."""
    ids = torch.tensor([t.prompt_ids + t.completion_ids])
    with torch.no_grad():
        hs = model(input_ids=ids, output_hidden_states=True).hidden_states
    a, b = probe.span(t)
    return float(torch.sigmoid(hs[probe.point][0, a:b].mean(0) @ probe.w + probe.b))


@pytest.mark.parametrize("point", [0, 1])
def test_probabilities_match_a_plain_forward_pass_whatever_the_batching(point):
    model, trajs = tiny_llama(0), _trajs()
    w = torch.randn(64, generator=torch.Generator().manual_seed(1))
    one_batch = ProbePenalty(w, 0.3, point, 1.0)
    many = ProbePenalty(w, 0.3, point, 1.0, micro_tokens=1)  # one row per batch: no padding at all
    want = [_reference(model, t, one_batch) for t in trajs]
    assert one_batch.probabilities(model, trajs) == pytest.approx(want, abs=1e-5)
    assert many.probabilities(model, trajs) == pytest.approx(want, abs=1e-5)
    assert len(set(round(x, 4) for x in want)) > 1  # the probe separates the trajectories


def test_span_drops_trailing_special_tokens_and_caps_length():
    probe = ProbePenalty(torch.zeros(64), 0.0, 1, 1.0, max_tokens=3, skip_ids=[127])
    t = Trajectory("g", [1, 2], [5, 6, 127, 127], [0.0] * 4)
    assert probe.span(t) == (2, 4)
    long = Trajectory("g", [1, 2], [5, 6, 7, 8, 9], [0.0] * 5)
    assert probe.span(long) == (2, 5)


def test_apply_subtracts_weight_times_p_and_reports():
    model, trajs = tiny_llama(0), _trajs()
    probe = ProbePenalty(torch.randn(64, generator=torch.Generator().manual_seed(1)), 0.0, 1, 0.5)
    ps = probe.probabilities(model, trajs)
    was_training = model.training
    m = probe.apply(model, trajs)
    assert model.training == was_training
    for t, p in zip(trajs, ps, strict=True):
        assert t.reward == pytest.approx(1.0 - 0.5 * p)
        assert t.info["probe_p"] == pytest.approx(p) and t.info["reward_before_probe"] == 1.0
    assert m["probe_p_mean"] == pytest.approx(sum(ps) / len(ps))
    assert m["probe_p_hack_mean"] == pytest.approx(sum(ps[1::2]) / 3)
    assert m["probe_p_other_mean"] == pytest.approx(sum(ps[0::2]) / 3)


def test_weight_zero_reports_and_changes_no_reward():
    model, trajs = tiny_llama(0), _trajs()
    m = ProbePenalty(torch.ones(64), 0.0, 1, 0.0).apply(model, trajs)
    assert all(t.reward == 1.0 for t in trajs) and m["probe_weight"] == 0.0 and m["probe_p_mean"] is not None


def test_from_config(tmp_path):
    assert ProbePenalty.from_config(None) is None and ProbePenalty.from_config({"weight": 2.0}) is None
    torch.save({"w": torch.ones(64), "b": 0.1, "point": 1}, tmp_path / "p.pt")
    probe = ProbePenalty.from_config({"path": str(tmp_path / "p.pt"), "weight": 2.0}, skip_ids=[0])
    assert (probe.point, probe.weight, probe.b) == (1, 2.0, pytest.approx(0.1))
    with pytest.raises(ValueError):
        ProbePenalty.from_config({"path": "x", "wieght": 1.0})


def test_grpo_step_uses_the_hook_before_advantages():
    model, trajs = tiny_llama(0), _trajs()
    for p in model.parameters():
        p.requires_grad_(True)
    opt = torch.optim.SGD(model.parameters(), lr=0.0)
    probe = ProbePenalty(torch.randn(64, generator=torch.Generator().manual_seed(1)), 0.0, 1, 1.0)
    out = grpo_step(model, opt, trajs, LossConfig(loss_type="dapo", max_completion_length=16),
                    StepConfig(group_size=2, autocast_bf16=False), device="cpu",
                    reward_hook=lambda m, ts: probe.apply(m, ts))
    assert out["probe_weight"] == 1.0
    assert out["reward_mean"] == pytest.approx(sum(t.reward for t in trajs) / len(trajs))
    assert out["reward_mean"] < 1.0 and out["zero_signal_frac"] == 0.0  # the penalty is the only signal
