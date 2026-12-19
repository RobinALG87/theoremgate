import hashlib
import json

import pytest

from theoremgate.config import Settings
from theoremgate.profiles import environment_digest, validate_environment
from theoremgate.service import _render_prompt


def profile(**overrides):
    value = {
        "id": "theoremgate",
        "version": "1.0",
        "os": "windows",
        "toolchain": [{"name": "python", "version": "3.12"}],
        "build": ["python -m build"],
        "test": ["python -m pytest -q"],
    }
    value.update(overrides)
    return value


def test_validates_and_defaults_reference_profile():
    result = validate_environment(profile())
    assert result["start"] == []
    assert result["limitations"] == []
    assert result["toolchain"] == [{"name": "python", "version": "3.12"}]


@pytest.mark.parametrize("operating_system", ["windows", "linux", "macos"])
def test_accepts_supported_operating_systems(operating_system):
    assert validate_environment(profile(os=operating_system))["os"] == operating_system


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 1),
        ("version", 1),
        ("os", "solaris"),
        ("toolchain", "python"),
        ("build", "cmd"),
        ("test", []),
    ],
)
def test_rejects_malformed_or_coercible_values(field, value):
    with pytest.raises(ValueError):
        validate_environment(profile(**{field: value}))


def test_rejects_unknown_fields_and_bad_command_text():
    with pytest.raises(ValueError):
        validate_environment(profile(extra="nope"))
    with pytest.raises(ValueError):
        validate_environment(profile(build=["  "]))
    with pytest.raises(ValueError):
        validate_environment(profile(test=["ok\x00bad"]))
    with pytest.raises(ValueError):
        validate_environment(profile(toolchain=[{"name": "python", "version": 3.12}]))
    with pytest.raises(ValueError):
        validate_environment(profile(toolchain=tuple(profile()["toolchain"])))
    with pytest.raises(ValueError):
        validate_environment(
            profile(toolchain=[{"name": "python", "version": "3.12", "extra": True}])
        )
    with pytest.raises(ValueError):
        validate_environment(profile(limitations="none"))


@pytest.mark.parametrize(
    "field,value",
    [
        ("build", ["x"] * 17),
        ("test", ["x"] * 17),
        ("start", ["x"] * 17),
        ("limitations", ["x"] * 17),
        ("toolchain", [{"name": "x", "version": "1"}] * 17),
    ],
)
def test_rejects_lists_over_sixteen_entries(field, value):
    with pytest.raises(ValueError):
        validate_environment(profile(**{field: value}))


def test_rejects_command_over_two_thousand_characters():
    with pytest.raises(ValueError):
        validate_environment(profile(build=["x" * 2001]))


def test_digest_is_canonical_and_changes_with_version():
    one = profile()
    reordered = {key: one[key] for key in reversed(one)}
    expected = hashlib.sha256(
        json.dumps(
            validate_environment(one),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    assert environment_digest(one) == expected
    assert environment_digest(one) == environment_digest(reordered)
    assert environment_digest(one) != environment_digest(profile(version="1.1"))
    assert environment_digest(one) != environment_digest(
        profile(toolchain=[{"name": "python", "version": "3.13"}])
    )


def test_repository_policy_validates_environment_and_keeps_override_from_weakening_it():
    data = {
        "db_path": "theoremgate.db",
        "tokens": [
            {
                "token_sha256": "a" * 64,
                "actor": "admin",
                "role": "admin",
                "teams": ["alpha"],
            }
        ],
        "repositories": {
            "demo": {
                "required_checks": ["pytest"],
                "environment": profile(),
                "overrides": {"alpha": {"additional_checks": ["lint"]}},
            }
        },
    }
    settings = Settings.model_validate(data)
    policy = settings.repository_policy("demo", "alpha")
    assert policy["environment"] == validate_environment(profile())
    assert policy["required_checks"] == ["pytest", "lint"]
    assert "pytest" in policy["required_checks"]
    policy["environment"]["build"][0] = "changed"
    assert settings.repository_policy("demo", "alpha")["environment"]["build"] == [
        "python -m build"
    ]


def test_repository_policy_environment_is_optional():
    data = {
        "db_path": "theoremgate.db",
        "tokens": [
            {
                "token_sha256": "a" * 64,
                "actor": "admin",
                "role": "admin",
                "teams": ["alpha"],
            }
        ],
        "repositories": {"demo": {"required_checks": ["pytest"], "environment": None}},
    }
    assert Settings.model_validate(data).repository_policy("demo", "alpha")["environment"] is None


def test_repository_policy_rejects_environment_override():
    data = {
        "db_path": "theoremgate.db",
        "tokens": [
            {
                "token_sha256": "a" * 64,
                "actor": "admin",
                "role": "admin",
                "teams": ["alpha"],
            }
        ],
        "repositories": {
            "demo": {
                "required_checks": ["pytest"],
                "overrides": {"alpha": {"environment": profile()}},
            }
        },
    }
    with pytest.raises(ValueError):
        Settings.model_validate(data)


def test_prompt_renders_environment_as_reference_without_executing_commands():
    brief = {
        "task": {
            "id": "task-1",
            "title": "Synthetic task",
            "team": "alpha",
            "repository": "demo",
            "base_revision": "a" * 40,
            "priority": "P2",
            "owner": "admin",
            "required_checks": ["pytest"],
            "state": "open",
            "version": 1,
            "tags": [],
        },
        "repository_policy": {
            "generation": "other",
            "description": "",
            "guidance": "",
            "skills": [],
            "required_checks": ["pytest"],
            "environment": validate_environment(profile()),
        },
        "claude_tags": {},
        "knowledge": [],
        "definition_of_done": [],
        "workflow": [],
        "notes": [],
    }
    prompt = _render_prompt(brief)
    assert "windows" in prompt
    assert "python 3.12" in prompt
    assert "python -m build" in prompt
    assert "python -m pytest -q" in prompt
    assert "reference only" in prompt.lower()
