import json, re
from pathlib import Path
import casa_callback
from test_manifest import _registered_tool_names, _served_schema

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
SKILL = (ROOT / "skills" / "google-calendar" / "SKILL.md").read_text()
RESULT_KEYS = {"content_origin", "status", "before", "after", "told", "whole_series", "message",
               "change_with", "answer_to", "access", "guests_not_checked"}
SETUP_WORDS = {"already_connected", "reauthorization_needed", "configuration_error", "permissions_update_needed",
               "retry_later", "link_not_handed_over",                                  # setup's and collect's statuses
               "auth_url", "redirect_uri", "missing_permissions", "replaces_account", "casa_delivery"}   # their result keys
OTHER_WORDS = {"public_url",                                  # Casa's setting the README's Setup names
               "redirect_uri_mismatch", "invalid_token",      # Google's error codes the skill and README quote
               "x86_64"}                                      # the platform server/vendor is built for
VENDORED = {re.split(r"[.-]", p.name)[0] for p in (ROOT / "server" / "vendor").iterdir()}   # package names the License names
SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[A-Za-z0-9]+)+\b")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
ALLOWED_DOMAINS = ("example.com", "example.org", "example.net")


def _without_descriptions(data):
    """A copy of `data` with every "description" key removed, at any depth."""
    if isinstance(data, dict):
        return {k: _without_descriptions(v) for k, v in data.items() if k != "description"}
    if isinstance(data, list):
        return [_without_descriptions(v) for v in data]
    return data


def test_readme_lists_every_served_tool():
    for tool in _registered_tool_names():
        assert f"`{tool}`" in README, tool


def test_every_snake_case_word_is_a_known_name():           # prose, inline code and fenced blocks alike
    tools = _registered_tool_names()
    known = (tools | {p for t in tools for p in _served_schema(t).get("properties", {})} | RESULT_KEYS | SETUP_WORDS
             | set(casa_callback._REASONS.split(", ")) | OTHER_WORDS | VENDORED)
    for name, text in (("README.md", README), ("SKILL.md", SKILL)):
        unknown = set(SNAKE.findall(text)) - known
        assert not unknown, (name, unknown)


def test_readme_scopes_match_auth_scopes():
    import auth
    block = re.search(r"```scopes\n(.*?)```", README, re.S).group(1)
    assert sorted(block.split()) == sorted(auth.SCOPES)


def test_readme_quotes_the_sentences_the_code_says():
    """The Troubleshooting entries and the Uninstalling section quote the code's own words."""
    import auth, auth_flow, erasure, google_mcp, token_store
    quoted = [auth.OTHER_CLIENT_TEXT, token_store.READ_FAULT_TEXT, auth_flow.RETRY_TEXT, auth_flow.DROPPED_TEXT, auth_flow.OLD_SIGN_IN_TEXT,
              str(google_mcp.ConfirmationRequired("create_event", {}, [])),
              erasure._DONE, erasure._AT_GOOGLE, erasure._KEPT, erasure.PERMISSIONS_PAGE]
    for sentence in quoted:
        assert sentence in README, sentence
    head, tail = auth_flow.WRONG_ACCOUNT_TEXT.split("{account}")[0], auth_flow.WRONG_ACCOUNT_TEXT.split("{configured}")[1]
    assert head in README and tail.strip() in README
    assert auth_flow.OTHER_ADDRESS_LINK_TEXT.format(address="jo@example.org", configured="operator@example.com") in README
    waiting = "is waiting for the Google Calendar process configured for that address"
    assert waiting in auth_flow.OTHER_ADDRESS_STAGE_TEXT and waiting in README


def test_no_real_addresses_in_docs_or_fixtures():
    texts = [README, SKILL]
    for path in (ROOT / "tests" / "fixtures").rglob("*.json"):
        data = json.loads(path.read_text())
        if path.name == "tools_list.json":                    # Google's descriptions are exempt
            data = _without_descriptions(data)
        texts.append(json.dumps(data))
    for text in texts:
        for address in EMAIL.findall(text):
            domain = address.split("@", 1)[1].lower()
            assert any(domain == d or domain.endswith("." + d) for d in ALLOWED_DOMAINS), address


def test_the_skill_and_readme_say_what_the_tools_and_casa_do():
    skill = " ".join(SKILL.split())
    assert "newest link is the one that counts" not in skill and "does not cancel an earlier link that has not expired" in skill
    assert "removing an entry with guests is `cancel_meeting`" not in skill           # refused when somebody else organises it
    assert "decline it with `respond_to_event`" in skill
    assert "every attendee as read" not in skill                                       # reads give objects, the tools take addresses
    assert "each attendee's `email`" in skill and '`["operator@example.com", "jo@example.org"]`' in skill
    assert "cannot make the match ambiguous" not in README and "Casa may ask which item to use: answer with this one" in README

