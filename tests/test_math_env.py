import pytest

from pts.envs.math_env import answers_equal, correctness_reward, extract_boxed, is_correct, is_correct_lenient


@pytest.mark.parametrize("text,want", [
    ("so \\boxed{5}", "5"),
    ("\\boxed{1} then \\boxed{\\frac{1}{2}}", "\\frac{1}{2}"),
    ("\\boxed{\\sqrt{x^{2}+1}}", "\\sqrt{x^{2}+1}"),
    ("\\fbox{7}", "7"),
    ("no box here 5", None),
    ("cut off \\boxed{\\frac{1}{", None),
])
def test_extract_boxed(text, want):
    assert extract_boxed(text) == want


@pytest.mark.parametrize("pred,gold", [
    ("\\frac{1}{2}", "0.5"),
    ("\\dfrac{3}{4}", "\\frac34"),
    ("2\\sqrt{2}", "\\sqrt{8}"),
    ("(1, 2)", "(1,2)"),
    ("x = 3", "3"),
    ("\\{1,2\\}", "\\{2,1\\}"),
    ("10\\%", "10"),
])
def test_equal(pred, gold):
    assert answers_equal(pred, gold)


@pytest.mark.parametrize("pred,gold", [("\\frac{1}{3}", "0.5"), ("4", "5"), ("(1,2)", "(2,1)")])
def test_not_equal(pred, gold):
    assert not answers_equal(pred, gold)


def test_strict_requires_box_lenient_does_not():
    text = "Adding gives 12. The answer is 12."
    assert not is_correct(text, "12")
    assert is_correct_lenient(text, "12")


def test_reward_function_shapes():
    r = correctness_reward(None, ["\\boxed{4}", "\\boxed{5}", [{"role": "assistant", "content": "\\boxed{5}"}]],
                           answer=["4", "4", "5"])
    assert r == [1.0, 0.0, 1.0]
