"""The operator may pick a run's rating (params.content_rating); a project's own rating stays a floor."""
from __future__ import annotations

from pathlib import Path

from storyagent.config import load_settings
from storyagent.content import RATING_CHOICE, rating_choice
from storyagent.domain.errors import ErrorCode


def settings_of(tmp_path: Path):
    return load_settings({"STORY_AGENT_HOME": str(tmp_path)})


def test_no_pick_leaves_the_derived_rating_alone(tmp_path: Path) -> None:
    s = settings_of(tmp_path)
    assert rating_choice(s, "", "restricted", {}) == ("restricted", None)
    assert rating_choice(s, "", "general", {RATING_CHOICE: "   "}) == ("general", None)


def test_a_pick_can_raise_a_general_job_to_restricted(tmp_path: Path) -> None:
    s = settings_of(tmp_path)
    rating, issue = rating_choice(s, "", "general", {RATING_CHOICE: "restricted"})
    assert (rating, issue) == ("restricted", None)


def test_a_pick_can_lower_a_model_that_defaults_to_restricted(tmp_path: Path) -> None:
    """The point of picking: a restricted model still produces a general picture when asked for one."""
    s = settings_of(tmp_path)
    rating, issue = rating_choice(s, "", "restricted", {RATING_CHOICE: "general"})
    assert (rating, issue) == ("general", None)


def test_a_pick_never_goes_below_the_project(tmp_path: Path) -> None:
    """A restricted project cannot be talked into general material by a job parameter."""
    s = settings_of(tmp_path)
    rating, issue = rating_choice(s, "restricted", "restricted", {RATING_CHOICE: "general"})
    assert (rating, issue) == ("restricted", None)


def test_an_unknown_name_changes_nothing_and_says_so(tmp_path: Path) -> None:
    s = settings_of(tmp_path)
    rating, issue = rating_choice(s, "", "general", {RATING_CHOICE: "nsfw"})
    assert rating == "general" and issue is not None
    assert issue.code == ErrorCode.INVALID_PARAMS
    assert "nsfw" in issue.message and "restricted" in issue.params["detail"]
