"""The app needs only the milestone the model points at. Closing it, or a long text in it, must not stop the run."""
import hashlib
import json
import pytest
from src.adapters.GitHubMilestoneClient import MAX_MILESTONE_DESCRIPTION_CHARS, GitHubMilestoneClient
from src.context import build_analysis_context
from src.prompts import build_evil_user_story_prompt, build_relevance_prompt
from src.validation import CHARS_PER_TOKEN_ESTIMATE, MAX_CONTEXT_TOKENS, MAX_FIELD_LENGTH, ValidationError

PROVENANCE = {"source_type": "x", "location": "x", "retrieved_at": "x", "content_hash": "x"}
THREAT = {
    "id": "t1", "type": "cornucopia", "cardNumber": "VE3", "number": 1, "title": "Title",
    "description": "Description", "mitigation": "Mitigation",
}
CARD = {"sectionID": "VE3", "name": "webapp", "description": "Card"}
EXPLANATION = {
    "scenario": "Scenario", "what_can_go_wrong": "Wrong", "requirement": "Requirement",
    "mitigation": "Requirement", "provenance": PROVENANCE,
}


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


class FakeSession:
    """Answers like GitHub: one milestone per URL, whatever its state."""
    def __init__(self, payload):
        self.payload, self.calls = payload, []

    def mount(self, *args):
        pass

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs["headers"]))
        return FakeResponse(self.payload)


def build(threat=THREAT, explanation=EXPLANATION, milestone_text="Milestone"):
    milestone = {"number": 2, "title": "Phase 2", "description": milestone_text, "state": "open"}
    return build_analysis_context(threat, PROVENANCE, CARD, PROVENANCE, explanation, milestone, PROVENANCE)


def test_get_milestone_returns_a_closed_milestone_and_asks_only_for_that_one():
    closed = {"number": 1, "title": "Phase 1", "description": "Done", "state": "closed"}
    session = FakeSession(closed)
    client = GitHubMilestoneClient("owner/repo", token="fake-token", session=session)
    assert client.get_milestone(1) == closed
    url = "https://api.github.com/repos/owner/repo/milestones/1"
    assert session.calls == [(url, {"Accept": "application/vnd.github+json", "Authorization": "Bearer fake-token"})]
    assert client.get_provenance()["location"] == url


def test_get_milestone_rejects_an_invalid_milestone():
    client = GitHubMilestoneClient("owner/repo", session=FakeSession({"number": 1, "title": ""}))
    with pytest.raises(ValidationError, match="title"):
        client.get_milestone(1)


def test_get_milestone_reports_a_response_that_is_not_json():
    client = GitHubMilestoneClient("owner/repo", session=FakeSession(ValueError("no json")))
    with pytest.raises(RuntimeError, match="milestone #1 response"):
        client.get_milestone(1)


def test_long_milestone_text_does_not_use_up_the_budget_of_prompts_that_never_send_it():
    assert build(milestone_text="m" * 5_900).estimated_tokens == build().estimated_tokens


@pytest.mark.parametrize("field, where", [("scenario", "explanation"), ("mitigation", "threat")])
def test_text_that_is_sent_still_counts_and_is_rejected_over_the_limit(field, where):
    explanation = {**EXPLANATION, "what_can_go_wrong": "w" * 4_000, "requirement": "r" * 4_000}
    threat = dict(THREAT)
    (explanation if where == "explanation" else threat)[field] = "x" * 5_500
    with pytest.raises(ValidationError, match="over the 3000 token limit"):
        build(threat=threat, explanation=explanation)


@pytest.mark.parametrize("texts", [
    {"scenario": "s" * 4_500, "what_can_go_wrong": "w" * 4_400},  # fits only without the instructions around it
    {"scenario": '"' * 4_500},  # every quote gets escaped, so it takes twice the space
])
def test_instructions_and_escaping_count_towards_the_limit(texts):
    with pytest.raises(ValidationError, match="over the 3000 token limit"):
        build(explanation={**EXPLANATION, **texts})


def test_a_prompt_right_at_the_limit_passes_and_one_character_more_does_not():
    free = MAX_CONTEXT_TOKENS * CHARS_PER_TOKEN_ESTIMATE - len(build_evil_user_story_prompt(build()))
    threat = {**THREAT, "description": THREAT["description"] + "d" * 4_000}
    explanation = {**EXPLANATION, "scenario": EXPLANATION["scenario"] + "s" * (free - 4_000)}
    assert build(threat, explanation).estimated_tokens == MAX_CONTEXT_TOKENS
    explanation["scenario"] += "s"
    with pytest.raises(ValidationError, match="over the 3000 token limit"):
        build(threat, explanation)


def test_a_milestone_text_over_the_field_limit_is_cut_instead_of_stopping_the_run():
    long_one = {"number": 2, "title": "Phase 2", "description": "m" * (MAX_FIELD_LENGTH + 130), "state": "open"}
    client = GitHubMilestoneClient("owner/repo", session=FakeSession(long_one))
    description = client.get_milestone(2)["description"]
    assert description == "m" * MAX_MILESTONE_DESCRIPTION_CHARS + "... [truncated]"
    full_text = json.dumps(long_one, sort_keys=True, ensure_ascii=False).encode("utf-8")
    assert client.get_provenance()["content_hash"] == hashlib.sha256(full_text).hexdigest()
    issues = [{"number": n, "title": "Issue", "body": "b" * 4_000} for n in (5, 6)]
    assert "... [truncated]" in build_relevance_prompt(build(milestone_text=description), issues)
