"""What this plugin tells the shared sign-in library about itself.

A wrong value here is quiet: a scope left out is a permission the tools then
lack, a tool name that is not the served one sends the agent to a tool that
does not exist, and another link kind is a sign-in Casa hands to nobody.
"""
import dataclasses
import json
from pathlib import Path

from casa_google_signin import Texts
from casa_google_signin.userinfo import account_email

import server
from helpers import run
from signin_config import CONFIG, SCOPES, WRITING_TOOLS

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())


def test_the_six_scopes_in_the_order_they_are_asked_for():
    assert CONFIG.scopes == SCOPES == (
        "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
        "https://www.googleapis.com/auth/calendar.events.freebusy",
        "https://www.googleapis.com/auth/calendar.events.readonly",
        "https://www.googleapis.com/auth/calendar.events",
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
    )


def test_the_sign_in_tools_are_the_ones_the_manifest_names_and_the_server_serves():
    tools, casa = CONFIG.tools, MANIFEST["casa"]
    assert tools.setup == casa["setupTool"] == "setup_google_calendar"
    assert tools.erase == casa["eraseTool"] == "erase_google_calendar"
    assert tools.erase_data == casa["eraseDataOnlyTool"] == "erase_google_calendar_data"
    assert tools.collect == "google_calendar_auth_collect"
    served = {tool.name for tool in run(server.mcp.list_tools)}
    assert set(dataclasses.astuple(tools)) <= served
    assert len(set(dataclasses.astuple(tools))) == 4


def test_googles_calendar_mcp_server_and_the_tools_that_write_through_it():
    assert CONFIG.mcp.url == "https://calendarmcp.googleapis.com/mcp/v1"
    assert CONFIG.mcp.server_name == "Calendar"
    assert CONFIG.mcp.maybe_done_tools == WRITING_TOOLS == frozenset(
        {"create_event", "update_event", "delete_event", "respond_to_event"})


def test_the_mcp_options_are_the_librarys_defaults():
    """A write that got no answer, or a 5xx, says Google is unavailable and
    that nothing confirms the change; it is not reported as unconfirmed. A
    call may answer Google's confirmation in either mode (the tools use
    "once")."""
    assert CONFIG.mcp.unanswered_write_is_unconfirmed is False
    assert CONFIG.mcp.confirm_modes == frozenset({"once", "always"})


def test_a_write_that_may_have_been_made_says_to_read_the_entry_before_trying_again():
    """When Google's answer to a write is lost, the change may have been
    made. Both sentences the library then gives for a Calendar write end by
    saying so and by asking for a read first: a blind retry could make the
    entry twice."""
    again = "read the entry before trying again."
    assert CONFIG.mcp.check_suffix == f"Nothing confirms whether the change was made: {again}"
    assert CONFIG.mcp.unconfirmed_text == (
        f"Google may have made the change, but its answer could not be read; {again}")


def test_the_link_kind_the_settings_and_the_callback_are_the_plugins_own():
    assert CONFIG.mint_kind == "google-calendar-oauth"
    assert (CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env) == (
        "GOOGLE_CALENDAR_CLIENT_ID", "GOOGLE_CALENDAR_CLIENT_SECRET", "GOOGLE_CALENDAR_USER_EMAIL")
    # The settings Casa wires into the server are exactly the three it reads.
    wired = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["google-calendar"]["env"]
    assert {name for name in wired if name != "PYTHONPATH"} == {
        CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env}
    assert MANIFEST["casa"]["callbacks"] == [{"name": "oauth"}]


def test_the_account_is_the_one_googles_userinfo_verifies():
    """The scopes include `openid` and `userinfo.email` for exactly this."""
    assert CONFIG.identity is account_email
    assert {"openid", "https://www.googleapis.com/auth/userinfo.email"} <= set(CONFIG.scopes)


def test_every_sentence_is_the_librarys_for_this_product():
    assert CONFIG.product == "Google Calendar"
    assert CONFIG.texts == Texts.defaults("Google Calendar", CONFIG.tools, "GOOGLE_CALENDAR", "Calendar")
    assert CONFIG.erase.extra_keep == frozenset() and CONFIG.erase.report_note == ""
