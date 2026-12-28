"""eval.keep_checkpoints decides whether a finished run keeps <out>/ckpt/."""
from pts.train.grpo_async import DEFAULTS, drop_checkpoints


def _ckpt(tmp_path):
    d = tmp_path / "ckpt" / "step10"
    d.mkdir(parents=True)
    (d / "adapter.bin").write_text("x")
    return tmp_path / "ckpt"


def test_default_deletes(tmp_path):
    d = _ckpt(tmp_path)
    assert DEFAULTS["eval"]["keep_checkpoints"] is False
    assert drop_checkpoints(DEFAULTS["eval"], d) is True
    assert not d.exists()


def test_keep_leaves_them(tmp_path):
    d = _ckpt(tmp_path)
    assert drop_checkpoints({"keep_checkpoints": True}, d) is False
    assert (d / "step10" / "adapter.bin").exists()
