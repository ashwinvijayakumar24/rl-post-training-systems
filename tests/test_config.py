from pts.config import load_config


def test_exponent_without_dot_is_a_float():
    # YAML 1.1 reads "1e-5" as a string; the async LoRA smoke run crashed on it.
    c = load_config({"grpo": {"learning_rate": 1e-6}}, None,
                    ["grpo.learning_rate=1e-5", "x=3", "y=abc", "z=[1e-3, 2]", "w=1.5e-2"])
    assert c["grpo"]["learning_rate"] == 1e-5 and isinstance(c["grpo"]["learning_rate"], float)
    assert c["x"] == 3 and c["y"] == "abc" and c["z"] == [1e-3, 2] and c["w"] == 1.5e-2
