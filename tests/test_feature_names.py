from types import SimpleNamespace

from pr_reviewer.analysis import feature_names as fn

BOX = {"id": "b1", "technical": "NewScenarioComponent", "kind": "Screen", "file": "src/new-scenario.component.ts", "parts": ["load"]}
SET = SimpleNamespace(openai_api_key="k", openai_model="m", openai_base_url="")


def test_names_are_written_once_and_saved(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fn, "_ask", lambda s, items: calls.append(items) or {"b1": {"name": "Create a scenario", "shared": False}})
    store = fn.NameStore(tmp_path / "n.json")
    out, note = fn.name_boxes(SET, store, [BOX])
    assert out["b1"]["name"] == "Create a scenario" and out["b1"]["source"] == "ai" and not note
    out2, _ = fn.name_boxes(SET, fn.NameStore(tmp_path / "n.json"), [BOX])   # a new process: read from disk, no second call
    assert out2["b1"]["name"] == "Create a scenario" and len(calls) == 1


def test_a_changed_box_is_named_again(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(fn, "_ask", lambda s, items: calls.append(1) or {"b1": {"name": "Create a scenario", "shared": False}})
    store = fn.NameStore(tmp_path / "n.json")
    fn.name_boxes(SET, store, [BOX])
    fn.name_boxes(SET, store, [{**BOX, "parts": ["load", "save"]}])
    assert len(calls) == 2


def test_a_name_edited_by_a_person_is_never_overwritten(tmp_path, monkeypatch):
    monkeypatch.setattr(fn, "_ask", lambda s, items: {"b1": {"name": "AI name", "shared": False}})
    store = fn.NameStore(tmp_path / "n.json")
    store.put_edit("b1", "  Scenario builder ")
    out, _ = fn.name_boxes(SET, store, [{**BOX, "parts": ["changed"]}])
    assert out["b1"] == {"name": "Scenario builder", "shared": False, "source": "edited"}
    store.put_ai(BOX, "AI name", False)
    assert store.data["b1"]["name"] == "Scenario builder"
    store.put_edit("b1", "")      # taking the edit back lets the AI name it again
    assert "b1" not in store.data


def test_without_the_ai_the_box_is_left_unnamed_and_says_why(tmp_path):
    out, note = fn.name_boxes(SimpleNamespace(openai_api_key="", openai_model="", openai_base_url=""), fn.NameStore(tmp_path / "n.json"), [BOX])
    assert out == {} and "OPENAI_API_KEY" in note


def test_an_ai_failure_does_not_break_the_map(tmp_path, monkeypatch):
    def boom(s, items):
        raise RuntimeError("down")
    monkeypatch.setattr(fn, "_ask", boom)
    out, note = fn.name_boxes(SET, fn.NameStore(tmp_path / "n.json"), [BOX])
    assert out == {} and "not AI-written" in note


def test_code_words_in_an_ai_name_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(fn, "_ask", lambda s, items: {"b1": {"name": "Scenario Component", "shared": False}})
    out, _ = fn.name_boxes(SET, fn.NameStore(tmp_path / "n.json"), [BOX])
    assert out == {}
