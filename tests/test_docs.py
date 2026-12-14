import json, re
from pathlib import Path
from casa_google_signin import casa_callback
from signin_config import CONFIG, SCOPES
from test_manifest import _registered_tool_names, _served_schema

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text()
SKILL = (ROOT / "skills" / "google-calendar" / "SKILL.md").read_text()
RESULT_KEYS = {"content_origin", "status", "before", "after", "told", "whole_series", "message",
               "change_with", "answer_to", "access", "guests_not_checked"}
SETUP_WORDS = {"already_connected", "reauthorization_needed", "configuration_error", "permissions_update_needed",
               "retry_later", "link_not_handed_over",                                  # setup's and collect's statuses
               "auth_url", "redirect_uri", "missing_permissions", "casa_delivery"}     # their result keys
OTHER_WORDS = {"public_url",                                  # Casa's setting the README's Setup names
               "redirect_uri_mismatch", "invalid_token", "invalid_scope",   # Google's error codes the skill and README quote
               "x86_64",                                      # the platform server/vendor is built for
               "casa_google_signin",                          # the sign-in library's directory under server/
               "replaces_account"}                            # a result key 0.2.0 removed, named where the README says so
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
             | set(casa_callback.REASONS.split(", ")) | OTHER_WORDS | VENDORED)
    for name, text in (("README.md", README), ("SKILL.md", SKILL)):
        unknown = set(SNAKE.findall(text)) - known
        assert not unknown, (name, unknown)


def test_readme_scopes_match_the_configured_scopes():
    block = re.search(r"```scopes\n(.*?)```", README, re.S).group(1)
    assert sorted(block.split()) == sorted(SCOPES)


def test_readme_quotes_the_sentences_the_code_says():
    """The Troubleshooting entries and the Uninstalling section quote the
    sentences as the plugin says them: the sign-in library's, made with the
    plugin's configuration."""
    T = CONFIG.texts
    quoted = [T.read_fault, T.stage_retry, T.dropped, T.old_sign_in, T.no_mint_time, T.confirmation,
              T.wrong_account.format(account="jo@example.org", configured="operator@example.com"),
              T.other_session_address.format(address="b@example.com", configured="operator@example.com"),
              T.other_session_client, T.busy, T.nothing_held,
              T.erase_data_done.split(" Google lists")[0],
              T.setup_link_not_handed_over.format(code="…"),
              CONFIG.mcp.unconfirmed_text]
    for sentence in quoted:
        assert f'"{sentence}' in README, sentence
    # The full erase's report is quoted in two parts: what it did, then what
    # it left at Google.
    done, at_google = T.erase_done.split(". ", 1)
    assert f'"{done}."' in README and f'"{at_google}"' in README


def test_readme_names_the_changes_of_0_2_0():
    """Each change of behaviour in 0.2.0 has its sentence under "Updating to
    0.2.0"; `tests/test_changed_in_0_2_0.py` holds the test of each."""
    start = README.index("#### Updating to 0.2.0")
    section = README[start:README.index("### Uninstalling", start)]
    for phrase in ("does not read the files an earlier version wrote", "one new sign-in",
                   "gets no link over it", "`retry_later` after 20 seconds",
                   "erased while setup was asking Google", "`invalid_scope`", "`replaces_account`",
                   "another address or OAuth client", "taken over by a running session where it stands",
                   "goes on serving with the grant it has", "cannot be read for a moment",
                   "that call fails and the next one is served",
                   "Run setup_google_calendar to check the connection: it says whether another sign-in is needed.",
                   "only while the sign-in it announces is the stored one", "recorded no time for",
                   "is not kept in memory", CONFIG.texts.nothing_held):
        assert phrase in section, phrase
    assert "**Casa 0.397.0 or later.**" in README and "0.344" not in README


def test_readme_names_the_changes_of_0_3_0_and_asks_for_no_new_sign_in():
    """Each change of behaviour in 0.3.0 has its sentence under "Updating to
    0.3.0"; `tests/test_changed_in_0_3_0.py` holds the tests. The sign-in
    files keep their format, so the update needs no new sign-in and the
    section asks for none."""
    start = README.index("#### Updating to 0.3.0")
    section = README[start:README.index("#### Updating to 0.2.0", start)]
    for phrase in ("stays connected, and no new sign-in is needed", "answers `already_connected`",
                   "neither a result nor says the request was not run", "`status` `unconfirmed`",
                   "read the entry before trying again", "Google did not run the request is still a refusal",
                   "judged by Google's last answer", "refreshed and the write sent once more",
                   "nothing confirms whether the change was made", "`<Google access token>`",
                   "no longer carries the error it came from"):
        assert phrase in section, phrase
    for asks in ("needs one new sign-in", "sign in again", "grant access", "hands over a link"):
        assert asks not in section, asks
    assert "the update to 0.2.0 is the one exception" in README       # the only update that needs a new sign-in


def test_readme_names_the_changes_of_0_3_1_and_asks_for_no_new_sign_in():
    """Each change of behaviour in 0.3.1 has its sentence under "Updating to
    0.3.1"; `tests/test_changed_in_0_3_1.py` holds the tests. Nothing on disk
    changes, so the update needs no new sign-in and the section asks for
    none."""
    start = README.index("#### Updating to 0.3.1")
    section = README[start:README.index("#### Updating to 0.3.0", start)]
    for phrase in ("stays connected, and no new sign-in is needed", "answers `already_connected`",
                   "Nothing on disk changes", "`status` `unconfirmed`", "read the entry before trying again",
                   "only looks like a finished result", "no longer reported as refused, or as over Google's "
                   "request limit", "an HTTP 429, and an error result whose text names it, are still the request limit",
                   "**A write is sent to Google once.**", "That error no longer has the write sent again",
                   "only to answer Google's confirmation question or to post back the state Google asked for",
                   "unless Google had said the write may be under way", "**Redirects are not followed.**"):
        assert phrase in section, phrase
    for asks in ("needs one new sign-in", "sign in again", "grant access", "hands over a link"):
        assert asks not in section, asks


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

