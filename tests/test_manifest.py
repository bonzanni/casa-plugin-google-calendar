import json
import re
from pathlib import Path


def _manifest():
    return json.loads(
        (Path(__file__).parent.parent / ".claude-plugin" / "plugin.json").read_text())


def test_manifest_declares_the_callback_and_no_stale_protected_tool():
    manifest = _manifest()
    assert manifest["casa"]["callbacks"] == [{"name": "oauth"}]
    names = [t["name"] for t in manifest["casa"]["protectedTools"]]
    assert "google_calendar_auth_collect" not in names        # must stay unprotected
    assert manifest["version"] == "0.1.1"


# ── casa.resultContract — Casa >= 0.290.0 refuses undeclared tools ──

def _registered_tool_names():
    import asyncio
    import server
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


def test_manifest_result_contract_has_exactly_version_and_tools():
    """Casa's validator (plugin_store.manifest_result_contract) refuses any
    member other than version/tools, and a refused declaration blocks
    install/update outright — worse than declaring nothing."""
    contract = _manifest()["casa"]["resultContract"]
    assert set(contract) == {"version", "tools"}
    assert contract["version"] == 1


def test_manifest_result_contract_covers_exactly_the_served_tools():
    """`tools` is exhaustive: a served tool absent from it is refused before
    it runs, silently from the plugin's point of view. The declaration lists
    every served tool, the setup tool included."""
    manifest = _manifest()
    declared = set(manifest["casa"]["resultContract"]["tools"])
    served = _registered_tool_names()
    assert manifest["casa"]["setupTool"] in served
    # Casa >= 0.318.0 admits the setup tool in the declaration as a capability
    # that delivers every slot it provides; every other tool must be there too.
    assert declared == served


READ_TOOLS = ["list_calendars", "list_events", "search_events", "get_event", "suggest_time"]
PROTECTED = ["send_invitation", "change_meeting", "cancel_meeting", "respond_to_event", "block_time",
             "erase_google_calendar", "erase_google_calendar_data"]


def _served_schema(tool):
    import anyio, server
    return {t.name: t.input_schema for t in anyio.run(server.mcp.list_tools)}[tool]


def _qualified(tool):
    servers = json.loads(
        (Path(__file__).parent.parent / ".mcp.json").read_text())["mcpServers"]
    return {"mcp__plugin_%s_%s__%s" % (_manifest()["name"], s, tool)
            for s in servers}


def test_manifest_provides_every_served_tool_fully_qualified():
    declared = _manifest()["casa"]["provides_tools"]
    assert len(declared) == len(set(declared))
    expected = set()
    for tool in _registered_tool_names():
        expected |= _qualified(tool)
    assert set(declared) == expected
    assert len(declared) == 17


def test_manifest_read_profile_is_exactly_the_tools_that_only_read():
    profiles = _manifest()["casa"]["profiles"]
    assert profiles == {"read": READ_TOOLS}
    served = _registered_tool_names()
    assert set(READ_TOOLS) <= served
    # Everything else writes to a calendar, erases, or signs in.
    assert served - set(READ_TOOLS) == {
        "setup_google_calendar", "google_calendar_auth_collect", "erase_google_calendar",
        "erase_google_calendar_data", "create_event", "update_event", "delete_event", "send_invitation",
        "change_meeting", "cancel_meeting", "respond_to_event", "block_time"}


def test_manifest_profiles_pass_casas_shape_rules():
    # plugin_store.manifest_profiles and plugin_registry.PROFILE_NAME_RE,
    # Casa 0.338.0: names are not "full", tools are bare and unique, and each
    # expansion is declared in provides_tools.
    import re
    casa = _manifest()["casa"]
    for name, tools in casa["profiles"].items():
        assert name != "full"
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", name)
        assert tools and len(tools) == len(set(tools))
        for t in tools:
            assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", t)
            assert "__" not in t and not t.startswith("mcp__")
            assert _qualified(t) <= set(casa["provides_tools"])


def test_manifest_result_contract_entries_are_safe_except_setup():
    """Every entry but setup_google_calendar's is exactly {"result": "safe"}.
    setup_google_calendar is the one tool that makes a link, and Casa delivers it:
    a capability providing exactly `auth_url`, delivered as an operator link,
    consuming nothing -- the only capability shape Casa accepts on a setup tool."""
    tools = _manifest()["casa"]["resultContract"]["tools"]
    assert tools["setup_google_calendar"] == {
        "result": "capability", "provides": ["auth_url"],
        "delivers": {"auth_url": "operator_link"}}
    # The slot the sign-in library hands the link to Casa in, and the key of
    # the setup tool's answer that carries Casa's reference to it.
    from casa_google_signin.service import AUTH_SLOT
    assert AUTH_SLOT == "auth_url"
    assert all(entry == {"result": "safe"} for name, entry in tools.items()
               if name != "setup_google_calendar")


def test_every_protected_tool_is_a_served_tool():
    names = [t["name"] for t in _manifest()["casa"]["protectedTools"]]
    assert set(names) <= _registered_tool_names()


# Casa's own grammar, copied from plugin_store.py:925 (`_SETUP_TOOL_RE`). A
# manifest that fails it raises StoreError(reason_code="setup_tool_invalid")
# from manifest_setup_tool(), which blocks install/update outright.
_CASA_SETUP_TOOL_RE = re.compile(r"^setup_[a-z0-9_]{1,64}$")


def test_manifest_declares_the_setup_tool_casa_auto_runs():
    """Without casa.setupTool, casa opens a setup episode with nothing to
    dispatch ("No setup tool shipped — nothing to hand back") and the operator
    has to ask for authorization by hand."""
    manifest = _manifest()
    name = manifest["casa"]["setupTool"]
    # Grammar FIRST: a name that fails it is a hard StoreError blocking
    # install/update, which is worse than merely naming the wrong tool.
    assert _CASA_SETUP_TOOL_RE.fullmatch(name), (
        f"{name!r} fails casa's ^setup_[a-z0-9_]{{1,64}}$ — install would be "
        "rejected with setup_tool_invalid")
    assert name == "setup_google_calendar"


def test_the_setup_tool_is_not_protected():
    """Casa dispatches it unprompted, so a tap-approval prompt would deadlock
    the episode — the same reason google_calendar_auth_collect stays unprotected.
    The five tools that need a tap stay protected, and so are the erasers, so
    only the operator's Erase tap at uninstall can run them (Casa >= 0.329.0)."""
    names = [t["name"] for t in _manifest()["casa"]["protectedTools"]]
    assert "setup_google_calendar" not in names
    assert names == PROTECTED


def test_protected_tools_are_exactly_the_seven():          # sheet §11 guard 1: what it must stop
    names = [t["name"] for t in _manifest()["casa"]["protectedTools"]]
    assert len(names) == 7 and set(names) == set(PROTECTED)


def test_tools_without_a_tap_are_not_protected():          # sheet §11 guard 1: what it must let through
    names = {t["name"] for t in _manifest()["casa"]["protectedTools"]}
    for tool in ["create_event", "update_event", "delete_event", "setup_google_calendar",
                 "google_calendar_auth_collect", *READ_TOOLS]:
        assert tool not in names, tool


def test_every_summary_placeholder_is_a_required_argument():
    import string
    for entry in _manifest()["casa"]["protectedTools"]:
        fields = {f for _, f, _, _ in string.Formatter().parse(entry["summary"]) if f}
        assert fields <= set(_served_schema(entry["name"]).get("required", [])), entry["name"]


def test_summaries_fit_casas_limit_and_say_who_else_gets_mail():
    """Casa refuses a summary over 200 characters (plugin_store._PROTECTED_TOOL_SUMMARY_MAX_CHARS). A first guest
    being added and a guestless series with guests on single dates are mailed too: the card's empty guest list
    must not read as "no mail". An entry whose only guest is the user is written without mail: the card must not
    promise any."""
    summaries = {entry["name"]: entry["summary"] for entry in _manifest()["casa"]["protectedTools"]}
    assert all(len(summary) <= 200 for summary in summaries.values())
    for tool in ("change_meeting", "cancel_meeting"):
        assert "has none" not in summaries[tool] and "for a whole series, those on single dates" in summaries[tool]
        assert "mails guests other than you" in summaries[tool] and "mails its guests" not in summaries[tool]
    assert "any being added" in summaries["change_meeting"]

