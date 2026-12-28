"""A model family gets a short addition to a prompt; every other model gets
the prompt byte for byte as it is."""
import pytest

from services.prompt_manager import prompt_manager

KEYS = ("tool_area", "tool_preselect")


@pytest.mark.unit
@pytest.mark.parametrize("key", KEYS)
@pytest.mark.parametrize("lang", ["de", "en"])
def test_family_with_an_entry_gets_its_block(key, lang):
    text = prompt_manager.supplement("agent", key, "qwen4", lang)
    assert text.strip()
    # It is appended behind the previous exchange: it must open its own paragraph.
    assert text.startswith("\n\n")


@pytest.mark.unit
@pytest.mark.parametrize("model", ["qwen3.6", "qwen3:14b", "", None, "llama3.2:3b"])
@pytest.mark.parametrize("key", KEYS)
def test_model_without_an_entry_gets_nothing(model, key):
    assert prompt_manager.supplement("agent", key, model, "de") == ""


@pytest.mark.unit
def test_family_matches_by_prefix_and_case():
    base = prompt_manager.supplement("agent", "tool_area", "qwen4", "de")
    assert prompt_manager.supplement("agent", "tool_area", "Qwen4-35B-A3B:q4", "de") == base


@pytest.mark.unit
def test_unknown_key_file_or_language_is_empty_not_an_error():
    assert prompt_manager.supplement("agent", "no_such_key", "qwen4", "de") == ""
    assert prompt_manager.supplement("no_such_file", "tool_area", "qwen4", "de") == ""
    assert prompt_manager.supplement("agent", "tool_area", "qwen4", "xx") == ""


@pytest.mark.unit
def test_the_shared_prompt_is_unchanged_for_a_model_without_a_block():
    """Negative control for the two call sites: with an empty supplement the
    rendered prompt equals the one rendered without the call."""
    plain = prompt_manager.get(
        "agent", "tool_area_prompt", lang="de", message="m", thread="", area_list="- a: b",
    )
    with_block = prompt_manager.get(
        "agent", "tool_area_prompt", lang="de", message="m",
        thread="" + prompt_manager.supplement("agent", "tool_area", "qwen3.6", "de"),
        area_list="- a: b",
    )
    assert with_block == plain
    marked = prompt_manager.get(
        "agent", "tool_area_prompt", lang="de", message="m",
        thread=prompt_manager.supplement("agent", "tool_area", "qwen4", "de"),
        area_list="- a: b",
    )
    assert marked != plain


@pytest.mark.unit
def test_both_stages_ask_for_the_supplement():
    """The area question and the tool stage each append their family block."""
    import ast
    import inspect

    import services.agent_service as mod

    wanted = set()
    for node in ast.walk(ast.parse(inspect.getsource(mod))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "supplement"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
        ):
            wanted.add(node.args[1].value)
    assert wanted == set(KEYS)
