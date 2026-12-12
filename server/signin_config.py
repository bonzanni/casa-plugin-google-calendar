"""What the shared sign-in library (`casa_google_signin`) is told about this
plugin: its names, the permissions it asks Google for, how it learns whose
sign-in it holds, and Google's Calendar MCP server.

Everything else about the sign-in is the library's: the on-disk format, the
order of a sign-in, the sentences. No field of `PluginConfig.texts` is
replaced here.
"""
from casa_google_signin import McpConfig, PluginConfig, ToolNames
from casa_google_signin.userinfo import account_email

# The permissions the sign-in asks for, in the order the consent screen is
# asked for them. `openid` and `userinfo.email` are what lets Google say
# whose sign-in it is (`account_email`).
SCOPES = (
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",
    "https://www.googleapis.com/auth/calendar.events.freebusy",
    "https://www.googleapis.com/auth/calendar.events.readonly",
    "https://www.googleapis.com/auth/calendar.events",
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
)

# Google's tools whose completed call may have changed a calendar.
WRITING_TOOLS = frozenset({"create_event", "update_event", "delete_event",
                           "respond_to_event"})

CONFIG = PluginConfig(
    product="Google Calendar",
    slug="google-calendar",             # its links at Casa are of kind "google-calendar-oauth"
    env_prefix="GOOGLE_CALENDAR",       # GOOGLE_CALENDAR_CLIENT_ID, _CLIENT_SECRET, _USER_EMAIL
    scopes=SCOPES,
    identity=account_email,
    tools=ToolNames(
        setup="setup_google_calendar",
        collect="google_calendar_auth_collect",
        erase="erase_google_calendar",
        erase_data="erase_google_calendar_data",
    ),
    mcp=McpConfig(
        url="https://calendarmcp.googleapis.com/mcp/v1",
        server_name="Calendar",
        maybe_done_tools=WRITING_TOOLS,
        check_suffix="Nothing confirms whether the change was made: read the entry before trying again.",
        unconfirmed_text=("Google may have made the change, but its answer could not be read; "
                          "read the entry before trying again."),
    ),
)
