import pytest

from metascan.core import storyboard_wording as w

NAMES = {1: "Mara", 2: "Joss"}


@pytest.mark.parametrize(
    "text",
    [
        "She sits on a couch or seat.",
        "He does not move. He holds a rope or a chain.",
        "The burnt cake is gone or hidden",
        "her immobility reads as either surrender or paralysis",
    ],
)
def test_open_choice(text):
    assert len(w.ambiguous_choices(text)) == 1


@pytest.mark.parametrize(
    "text",
    [
        "she does not blink or shift",
        "held without offering or setting down",
        "She doesn't turn the bolt or release it",
        "for a second or so he waits",
        "An orange door in the corridor",
        "<d>[English] Now or never.</d>",
        None,
    ],
)
def test_no_open_choice(text):
    assert w.ambiguous_choices(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Mara's lips move as she speaks",
        "Joss whispers to her",
        "Her voice drops",
        "Mara's low voice carries over the wind",
    ],
)
def test_speech(text):
    assert w.says_speech(text)


@pytest.mark.parametrize(
    "text",
    [
        "opens his mouth but no words come",
        "He does not speak",
        "Joss is about to speak",
        "She walks away without saying anything",
        "A loudspeaker hangs on the wall",
        "",
    ],
)
def test_no_speech(text):
    assert w.says_speech(text) is None


def test_lint_speech():
    talk = {"action": "Mara speaks to Joss."}
    line = {"subject_id": 2, "text": "I sold it."}
    assert "no line" in w.lint_speech("beat 1", talk, [], NAMES)[0]
    assert w.lint_speech("beat 1", talk, [line], NAMES) == []
    mute = {"action": "Mara waits; Joss opens his mouth but no words come."}
    assert "Joss does not speak" in w.lint_speech("beat 1", mute, [line], NAMES)[0]
    assert w.lint_speech("beat 1", mute, [{**line, "subject_id": 1}], NAMES) == []
    assert w.lint_speech("beat 1", mute, [], NAMES) == []
