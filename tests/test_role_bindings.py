import pytest

from hermes_orchestrator.role_bindings import RoleBinding, RoleBindingsConfig


def test_plan_assertion_pr2_implementer_resolves_to_claude_code() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "pr2": {
                    "implementer": {
                        "runtime": "claude-code",
                        "model": "fable",
                        "role_package": "pr2-implementer-v3",
                    }
                }
            }
        }
    )

    binding = config.resolve("pr2", "implementer")

    assert binding.runtime == "claude-code"


def test_legacy_defaults_for_all_three_roles_with_empty_config() -> None:
    config = RoleBindingsConfig()

    orchestrator = config.resolve(None, "orchestrator")
    implementer = config.resolve("any-project", "implementer")
    merger = config.resolve("any-project", "merger")

    assert orchestrator == RoleBinding(
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        role_package="portfolio-orchestrator-v1",
    )
    assert implementer == RoleBinding(
        role="implementer",
        runtime="claude-code",
        model="fable",
        role_package="project-implementer-v1",
        max_slices=6,
    )
    assert merger == RoleBinding(
        role="merger",
        runtime="codex",
        model="gpt-5.6-sol",
        role_package="bounded-merger-v1",
    )


def test_per_project_override_of_only_the_merger_model() -> None:
    config = RoleBindingsConfig.model_validate(
        {"projects": {"pr2": {"merger": {"model": "opus-9"}}}}
    )

    merger = config.resolve("pr2", "merger")

    assert merger.model == "opus-9"
    assert merger.runtime == "codex"
    assert merger.role_package == "bounded-merger-v1"

    # An unrelated project still resolves to the untouched legacy default.
    other = config.resolve("other-project", "merger")
    assert other.model == "gpt-5.6-sol"


def test_two_projects_resolve_different_runtime_model_pairs_independently() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "pr2": {
                    "implementer": {
                        "runtime": "claude-code",
                        "model": "fable",
                        "role_package": "pr2-implementer-v3",
                    }
                },
                "pr3": {
                    "implementer": {
                        "runtime": "claude-code",
                        "model": "sonnet-5.1",
                        "role_package": "pr3-implementer-v1",
                    },
                    "merger": {
                        "runtime": "codex",
                        "model": "opus-9",
                        "role_package": "pr3-merger-v1",
                    },
                },
            }
        }
    )

    pr2_implementer = config.resolve("pr2", "implementer")
    pr3_implementer = config.resolve("pr3", "implementer")
    pr3_merger = config.resolve("pr3", "merger")

    assert pr2_implementer.runtime == "claude-code"
    assert pr2_implementer.model == "fable"
    assert pr3_implementer.runtime == "claude-code"
    assert pr3_implementer.model == "sonnet-5.1"
    assert pr3_merger.model == "opus-9"

    # pr2's merger keeps the untouched legacy default, unaffected by pr3.
    pr2_merger = config.resolve("pr2", "merger")
    assert pr2_merger.model == "gpt-5.6-sol"

    # The orchestrator binding does not depend on either project's config.
    orchestrator = config.resolve(None, "orchestrator")
    assert orchestrator.runtime == "hermes"
    assert orchestrator.model == "gpt-5.6-sol"


def test_unknown_runtime_adapter_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown runtime adapter"):
        RoleBinding(
            role="implementer",
            runtime="carrier-pigeon",
            model="fable",
            role_package="project-implementer-v1",
        )


def test_merger_bound_to_hermes_is_rejected_for_missing_capabilities() -> None:
    with pytest.raises(ValueError, match="git-write"):
        RoleBinding(
            role="merger",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="bounded-merger-v1",
        )


def test_max_slices_above_six_is_rejected() -> None:
    with pytest.raises(ValueError):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            max_slices=7,
        )


def test_validate_all_raises_for_a_bad_project() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "broken": {
                    "merger": {
                        "runtime": "hermes",
                    }
                }
            }
        }
    )

    with pytest.raises(ValueError, match="git-write"):
        config.validate_all()


def test_construction_from_a_plain_dict_shaped_like_the_spec_yaml() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "orchestrator": {
                "runtime": "hermes",
                "model": "gpt-5.6-sol",
                "role_package": "portfolio-orchestrator-v1",
            },
            "projects": {
                "pr2": {
                    "implementer": {
                        "runtime": "claude-code",
                        "model": "fable",
                        "role_package": "pr2-implementer-v3",
                        "capabilities": ["subagents", "structured-control"],
                        "max_slices": 6,
                    },
                    "merger": {
                        "runtime": "codex",
                        "model": "gpt-5.6-sol",
                        "role_package": "bounded-merger-v2",
                        "capabilities": ["structured-control", "git-write", "merge"],
                    },
                }
            },
        }
    )

    config.validate_all()

    implementer = config.resolve("pr2", "implementer")
    merger = config.resolve("pr2", "merger")

    assert implementer.role_package == "pr2-implementer-v3"
    assert implementer.max_slices == 6
    assert merger.role_package == "bounded-merger-v2"


def test_resolve_rejects_unknown_role() -> None:
    config = RoleBindingsConfig()

    with pytest.raises(ValueError, match="unknown role"):
        config.resolve("pr2", "reviewer")


# ---------------------------------------------------------------------------
# Configurable role inputs (operator item 4): prompt_file, required_skills,
# optional_skills, goal.
# ---------------------------------------------------------------------------


def test_unconfigured_role_inputs_default_to_none_and_empty() -> None:
    config = RoleBindingsConfig()

    implementer = config.resolve("any-project", "implementer")

    assert implementer.prompt_file is None
    assert implementer.required_skills == ()
    assert implementer.optional_skills == ()
    assert implementer.goal is None


def test_project_override_of_role_inputs_changes_only_that_project() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "projects": {
                "pr2": {
                    "implementer": {
                        "prompt_file": "custom-lead.md",
                        "required_skills": ["superpowers:testing"],
                        "optional_skills": ["superpowers:refactor"],
                        "goal": "ship the pr2 slice",
                    }
                }
            }
        }
    )

    pr2 = config.resolve("pr2", "implementer")
    assert pr2.prompt_file == "custom-lead.md"
    assert pr2.required_skills == ("superpowers:testing",)
    assert pr2.optional_skills == ("superpowers:refactor",)
    assert pr2.goal == "ship the pr2 slice"
    # Every other field of the overridden binding keeps its legacy default.
    assert pr2.runtime == "claude-code"
    assert pr2.model == "fable"
    assert pr2.role_package == "project-implementer-v1"
    assert pr2.max_slices == 6

    # An unrelated project is completely untouched.
    other = config.resolve("other-project", "implementer")
    assert other.prompt_file is None
    assert other.required_skills == ()
    assert other.optional_skills == ()
    assert other.goal is None


def test_orchestrator_override_configures_prompt_file_and_goal() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "orchestrator": {
                "prompt_file": "claude-orchestrator.md",
                "required_skills": ["superpowers:portfolio"],
                "goal": "keep every lane moving",
            }
        }
    )

    orchestrator = config.resolve(None, "orchestrator")

    assert orchestrator.prompt_file == "claude-orchestrator.md"
    assert orchestrator.required_skills == ("superpowers:portfolio",)
    assert orchestrator.goal == "keep every lane moving"
    # Untouched fields keep the legacy default.
    assert orchestrator.runtime == "hermes"
    assert orchestrator.model == "gpt-5.6-sol"


def test_orchestrator_without_prompt_file_override_stays_none() -> None:
    config = RoleBindingsConfig()

    orchestrator = config.resolve(None, "orchestrator")

    assert orchestrator.prompt_file is None


def test_duplicate_required_skill_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicates"):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            required_skills=("superpowers:testing", "superpowers:testing"),
        )


def test_duplicate_optional_skill_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicates"):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            optional_skills=("superpowers:refactor", "superpowers:refactor"),
        )


def test_skill_named_in_both_required_and_optional_is_rejected() -> None:
    with pytest.raises(ValueError, match="both required and optional"):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            required_skills=("superpowers:testing",),
            optional_skills=("superpowers:testing",),
        )


def test_blank_skill_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="blank skill name"):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            required_skills=("   ",),
        )


@pytest.mark.parametrize(
    "bad_prompt_file", ["../claude-lead.md", "sub/lead.md", "..", "."]
)
def test_prompt_file_with_path_separator_or_dotdot_is_rejected(
    bad_prompt_file: str,
) -> None:
    with pytest.raises(ValueError, match="prompt_file"):
        RoleBinding(
            role="implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            prompt_file=bad_prompt_file,
        )


def test_prompt_file_as_a_bare_file_name_is_accepted() -> None:
    binding = RoleBinding(
        role="implementer",
        runtime="claude-code",
        model="fable",
        role_package="project-implementer-v1",
        prompt_file="custom-lead.md",
    )

    assert binding.prompt_file == "custom-lead.md"


# ---------------------------------------------------------------------------
# provider (INFRA-215 Slice A: alternate-provider canary)
# ---------------------------------------------------------------------------


def test_provider_defaults_to_none_for_every_legacy_role() -> None:
    config = RoleBindingsConfig()

    assert config.resolve(None, "orchestrator").provider is None
    assert config.resolve("any-project", "implementer").provider is None
    assert config.resolve("any-project", "merger").provider is None


def test_hermes_runtime_accepts_an_explicit_provider() -> None:
    binding = RoleBinding(
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        role_package="portfolio-orchestrator-v1",
        provider="copilot",
    )

    assert binding.provider == "copilot"


def test_orchestrator_override_configures_provider() -> None:
    config = RoleBindingsConfig.model_validate(
        {
            "orchestrator": {
                "runtime": "hermes",
                "model": "gpt-5.6-sol",
                "role_package": "portfolio-orchestrator-v1",
                "provider": "copilot",
            }
        }
    )

    orchestrator = config.resolve(None, "orchestrator")

    assert orchestrator.provider == "copilot"


@pytest.mark.parametrize("runtime", ["claude-code", "codex"])
def test_provider_is_rejected_for_runtimes_with_a_fixed_provider(
    runtime: str,
) -> None:
    role_package = (
        "project-implementer-v1" if runtime == "claude-code" else "bounded-merger-v1"
    )
    role = "implementer" if runtime == "claude-code" else "merger"
    with pytest.raises(ValueError, match="provider is fixed by its own authentication"):
        RoleBinding(
            role=role,
            runtime=runtime,
            model="fable",
            role_package=role_package,
            provider="copilot",
        )


@pytest.mark.parametrize(
    "bad_provider", ["", "   ", "-copilot", "co pilot", "co/pilot", "co;pilot"]
)
def test_malformed_provider_token_is_rejected(bad_provider: str) -> None:
    with pytest.raises(ValueError):
        RoleBinding(
            role="orchestrator",
            runtime="hermes",
            model="gpt-5.6-sol",
            role_package="portfolio-orchestrator-v1",
            provider=bad_provider,
        )


def test_provider_token_grammar_mirrors_the_pane_command_grammar() -> None:
    """Guards ``role_bindings._PROVIDER_TOKEN`` against drifting from the
    grammar ``orchestrator_workspace.hermes_pane_command`` actually
    re-validates a materialized package's provider against -- the two
    are deliberately duplicated (see the comment on
    ``role_bindings._PROVIDER_TOKEN``) rather than sharing an import, so
    nothing but a test catches them diverging.
    """

    from hermes_orchestrator import orchestrator_workspace, role_bindings

    assert (
        role_bindings._PROVIDER_TOKEN.pattern
        == orchestrator_workspace._MODEL_OR_PROVIDER_TOKEN.pattern
    )
