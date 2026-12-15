"""Quest Doc notes constants and FEATURE_REQUIRES dependency engine tests."""

import pytest

import config.feature_gates as fg
from chat.docs import constants as dc

ADA = "ada@example.com"
BOB = "bob@example.com"


@pytest.fixture()
def gates_file(tmp_path, monkeypatch):
    """Per-test feature gates file (missing initially = every gate closed)."""
    path = tmp_path / "feature_gates.json"
    monkeypatch.setattr(fg, "FEATURE_GATES_FILE", path)
    return path


def _open(feature, allowed_users=None):
    fg.set_feature_enabled(feature, True)
    if allowed_users is not None:
        fg.set_feature_allowed_users(feature, allowed_users)


class TestFeatureRequires:
    def test_requirements_are_known_and_acyclic(self):
        for feature, required in fg.FEATURE_REQUIRES.items():
            assert feature in fg.KNOWN_FEATURES
            assert required in fg.KNOWN_FEATURES
            seen = {feature}
            while required is not None:
                assert required not in seen, f"cycle through {required!r}"
                seen.add(required)
                required = fg.FEATURE_REQUIRES.get(required)

    def test_dependency_and_cycle_handling(self, gates_file, monkeypatch):
        parent = fg.FEATURE_AUTOPROJECTS
        child = fg.FEATURE_DREAMING
        monkeypatch.setattr(fg, "FEATURE_REQUIRES", {child: parent})

        _open(child)
        assert not fg.is_feature_enabled_for_user(child, ADA)
        assert fg.is_feature_enabled(child)
        assert fg.enabled_features(ADA) == []

        _open(parent, [BOB])
        assert not fg.is_feature_enabled_for_user(child, ADA)
        assert fg.is_feature_enabled_for_user(child, BOB)
        assert fg.enabled_features(BOB) == [child, parent]

        # A cycle must still terminate, open only while every gate on it is open.
        monkeypatch.setattr(fg, "FEATURE_REQUIRES", {parent: child, child: parent})
        fg.set_feature_allowed_users(parent, None)
        assert fg.is_feature_enabled_for_user(child, ADA)
        assert fg.is_feature_enabled_for_user(parent, ADA)
        fg.set_feature_enabled(parent, False)
        assert not fg.is_feature_enabled_for_user(child, ADA)


class TestConstants:
    def test_caps(self):
        assert dc.DOC_INSTRUCTIONS_MAX_CHARS == 4_000
        assert dc.DOC_MEMORY_MAX_CHARS == 1_000
        assert dc.DOC_MAX_MEMORIES == 50
        assert dc.DOC_NOTE_MAX_PENDING_PER_DOC == 10
        assert dc.DOC_NOTE_MAX_PENDING_PER_CONVERSATION == 20
        assert dc.DOC_NOTES_DELIVERY_MAX_CHARS == 12_000
        assert dc.DOC_NOTES_PRECARD_MAX_CHARS == 4_200

    def test_suggestion_kinds(self):
        assert dc.DOC_NOTE_SUGGESTION_KINDS == ("instructions", "memory")
