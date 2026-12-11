"""Google's own argument descriptions, per tool, from the recorded tools/list.

Each is Google's description with its whitespace normalised; an argument that
takes Google's values or one of its objects also gets "Takes:" and those
values, or the object's fields with Google's descriptions of them (output-only
fields left out). create_event's and update_event's arguments are served under
the plugin's own names (server.py), so where one of their descriptions names
another argument, it names it as served (`served` below). Generated from
tests/fixtures/tools_list.json, from the repo's root, by the code below
(test_every_google_tool_has_descriptions runs it too); the module is this
docstring, then "ARGUMENTS = " and `body`:

    import json, pprint, re
    schemas = {t["name"]: t["inputSchema"] for t in json.load(open("tests/fixtures/tools_list.json"))["tools"]}
    options = {name: f"with_{name}" for name in ("addGoogleMeetUrl", "overrideReminders", "timeZone")}
    served = {"create_event": {"startTime": "start", "endTime": "end", "eventType": "with_eventType", **options},
              "update_event": {"startTime": "change_start", "endTime": "change_end", **options}}

    def as_served(tool, description):
        names = served.get(tool, {})
        return re.sub("`([A-Za-z]+)`", lambda m: f"`{names.get(m[1], m[1])}`", description)

    def text(p):
        return " ".join(p.get("description", "").split())

    def takes(p, defs):
        p = {**defs.get(p.get("$ref", "").rsplit("/", 1)[-1], {}), **p}
        if p.get("type") == "array":
            return "a list of " + takes(p["items"], defs)
        if "enum" in p:
            return " | ".join(f'"{value}"' for value in p["enum"])
        if "properties" in p:
            return "{" + ", ".join(f'"{name}": {takes(f, defs)}' + (f" ({text(f)})" if text(f) else "")
                                   for name, f in p["properties"].items() if not f.get("readOnly")) + "}"
        return p["type"]

    def described(p, defs):
        own = p.get("items", p)
        return text(p).rstrip(".") + f". Takes: {takes(p, defs)}." if "$ref" in own or "enum" in own else text(p)

    arguments = {tool: {name: as_served(tool, described(p, s.get("$defs", {})))
                        for name, p in s.get("properties", {}).items() if text(p)}
                 for tool, s in schemas.items()}
    body = pprint.pformat(arguments, width=116, sort_dicts=False)
"""

ARGUMENTS = {'list_events': {'calendarId': 'Optional. ID of the calendar containing the events. Email address - can be '
                               'resolved using `list_calendars`. Default: primary calendar.',
                 'endTime': 'Optional. The upper bound of a time range. Must only be set when a specific timeframe '
                            'or a time in the past is requested by the user. Must be an ISO 8601 timestamp greater '
                            'than `startTime`. Default: `startTime` + 7 days. Follows the same rules as '
                            '`startTime`, including when passing `startTime` + 7 days: no UTC offset and no '
                            'trailing `Z`.',
                 'eventType': 'Optional. The event types to return. If empty, only the following event types are '
                              'returned: `DEFAULT`, `OUT_OF_OFFICE`, `FOCUS_TIME`, `FROM_GMAIL`. Takes: a list of '
                              '"EVENT_TYPE_UNSPECIFIED" | "DEFAULT" | "OUT_OF_OFFICE" | "FOCUS_TIME" | '
                              '"WORKING_LOCATION" | "BIRTHDAY" | "FROM_GMAIL".',
                 'eventTypeFilter': 'Optional. Deprecated: use `eventType` instead.',
                 'fullText': 'Optional. Free-form case-insensitive search matching title, description, location, '
                             'or attendees. Matches events containing all query terms verbatim (AND search).',
                 'orderBy': 'Optional. The order in which events should be returned. Possible values are: - '
                            '`default` - Unspecified, but deterministic ordering (default). - `startTime` - Order '
                            'by start time ascending. - `startTimeDesc` - Order by start time descending. - '
                            '`lastModified` - Order by last modification time ascending.',
                 'pageSize': 'Optional. Max events per page (default `100`, max `250`). Recommended: `10`.',
                 'pageToken': "Optional. Next page token. Use the value from the previous page's `nextPageToken`.",
                 'startTime': 'Optional. The lower bound of a time range. Must only be set when a specific '
                              'timeframe is requested by the user. Must be an ISO 8601 timestamp less than '
                              '`endTime`. Default: now. Pass the local time with no UTC offset and no trailing `Z` '
                              '(for example `2026-04-30T10:00:00`), including when passing now; only include an '
                              'offset if the user themselves stated one. If the user named a time zone, leave this '
                              "without offset and put its IANA name in this request's top-level `timeZone` field.",
                 'timeZone': 'Optional. The time zone (IANA ID, for example `Europe/Zurich`) used to resolve '
                             'timezone-less dates. Only use this parameter if the user explicitly states a time '
                             "zone, but always set it when they do, even if that time zone looks like the user's "
                             "own. Otherwise leave it unset: the server resolves the user's time zone "
                             'automatically.'},
 'get_event': {'calendarId': 'Optional. ID of the calendar containing the event. Email address - can be resolved '
                             'using `list_calendars`. Default: primary calendar.',
               'eventId': 'Required. Event ID. Can be resolved using `list_events` or `search_events`.'},
 'list_calendars': {'pageSize': 'Optional. Max results per page. Default `100`, max `250`.',
                    'pageToken': 'Optional. Token specifying which result page to return.'},
 'suggest_time': {'attendeeEmails': 'Required. Attendee emails to find free time for. Attendees whose calendar '
                                    'cannot be resolved or accessed are omitted from the calculation and returned '
                                    'in `omittedAttendees`.',
                  'durationMinutes': 'Optional. Min duration of free slot in minutes. Default: `30`.',
                  'endTime': 'Required. Query interval end (ISO 8601). Follows the same rules as `startTime`.',
                  'preferences': 'Preferences to find suggested time. Takes: {"endHour": string (Preferred end '
                                 'hour as "HH:mm" (24-hour format).), "excludeWeekends": boolean (Exclude '
                                 'weekends.), "pageSize": integer (Max number of slots to return. Default: `5`.), '
                                 '"startHour": string (Preferred start hour as "HH:mm" (24-hour format).)}.',
                  'startTime': 'Required. Query interval start (ISO 8601). Pass the local time with no UTC offset '
                               'and no trailing `Z` (for example `2026-04-30T10:00:00`); only include an offset if '
                               'the user themselves stated one. If the user named a time zone, leave this without '
                               "offset and put its IANA name in this request's top-level `timeZone` field.",
                  'timeZone': 'Optional. The time zone the search times should be interpreted in (IANA ID, for '
                              'example `Europe/Zurich`). Only use this parameter if the user explicitly states a '
                              'time zone, but always set it when they do, even if that time zone looks like the '
                              "user's own. Otherwise leave it unset: the server resolves the user's time zone "
                              'automatically.'},
 'create_event': {'addGoogleMeetUrl': 'Optional. Create and add a Google Meet URL. Default: `false`.',
                  'allDay': 'Optional. Whether the event spans the entire day. If true, start/end times are '
                            'treated as midnight. Set this to true when the user asks for one or more whole days '
                            '(for example, "all day" or "block out the entire day on Monday"), with `start` on the '
                            'first day and `end` on the day after the last day. Do NOT limit a whole day to '
                            'working hours. For `OUT_OF_OFFICE` and `FOCUS_TIME`, leave this unset and use '
                            'midnight-to-midnight times.',
                  'attachments': 'Optional. File attachments. Takes: a list of {"fileUrl": string (Required. URL '
                                 'link to the attachment.), "title": string (Optional. Attachment title.)}.',
                  'attendeeEmails': 'Optional. Deprecated: use `attendees` instead.',
                  'attendees': "Optional. Attendees of the event. For events that are created on the user's "
                               'primary calendar with at least one other attendee, the current user will '
                               'automatically be added as an attendee if not already included. Takes: a list of '
                               '{"additionalGuests": integer (Optional. Number of additional guests. Default: '
                               '`0`.), "displayName": string (Optional. Name.), "email": string (Required. '
                               'Attendee\'s email address.), "optionalAttendee": boolean (Optional. Whether '
                               'attendee is optional. Default: `false`.), "resource": boolean (Optional. Whether '
                               'attendee is a resource (for example, room). Immutable, can only be set when the '
                               'attendee is initially added. Default: `false`.), "responseStatus": string '
                               '(Optional. Response status. Possible values are: * `needsAction` - Attendee has '
                               'not responded to the invitation (recommended for new events). * `declined` - '
                               'Attendee has declined the invitation. * `tentative` - Attendee has tentatively '
                               'accepted the invitation. * `accepted` - Attendee has accepted the invitation.)}.',
                  'availability': 'Optional. Availability setting. Takes: "AVAILABILITY_UNSPECIFIED" | '
                                  '"AVAILABILITY_BUSY" | "AVAILABILITY_FREE".',
                  'calendarId': 'Optional. ID of the calendar to create the event on. Email address - can be '
                                'resolved using `list_calendars`. Default: primary calendar.',
                  'colorId': 'Optional. The color of the event. For a list of color IDs, refer to the '
                             'documentation of the Event resource.',
                  'description': 'Optional. Description. Can contain HTML.',
                  'endTime': 'Required. End time (ISO 8601, for example `2026-04-30T11:00:00`). Follows the same '
                             'rules as `start`.',
                  'eventType': 'Optional. Type of the event. Takes: "EVENT_TYPE_UNSPECIFIED" | "DEFAULT" | '
                               '"OUT_OF_OFFICE" | "FOCUS_TIME" | "WORKING_LOCATION" | "BIRTHDAY" | "FROM_GMAIL".',
                  'googleMeetUrl': 'Optional. Specific Google Meet URL or meeting ID. Overrides '
                                   '`with_addGoogleMeetUrl`.',
                  'guestPermissions': 'Optional. Guest permissions. Takes: {"guestsCanInviteOthers": boolean '
                                      '(Optional. Whether guests can invite others.), "guestsCanModify": boolean '
                                      '(Optional. Whether guests can modify the event.), "guestsCanSeeGuests": '
                                      'boolean (Optional. Whether guests can see other guests.)}.',
                  'location': 'Optional. Location.',
                  'notificationLevel': 'Optional. Which email notification should be sent for this event update. '
                                       'Default: `ALL`. Takes: "NOTIFICATION_LEVEL_UNSPECIFIED" | "NONE" | '
                                       '"EXTERNAL_ONLY" | "ALL".',
                  'overrideReminders': 'Optional. Reminders override calendar defaults. Takes: a list of '
                                       '{"method": string (Required. Delivery method. Possible values are: * '
                                       '`email` - Reminders are sent via email. * `popup` - Reminders are sent via '
                                       'a UI popup.), "minutes": integer (Required. Minutes in advance that the '
                                       'reminder is triggered.)}.',
                  'recurrenceData': 'Optional. Recurrence rules as `RRULE`, `RDATE`, or `EXDATE` strings (per RFC '
                                    '5545).',
                  'startTime': 'Required. Start time (ISO 8601, for example `2026-04-30T10:00:00`). Pass the local '
                               'time with no UTC offset and no trailing `Z`; only include an offset if the user '
                               'themselves stated one. If the user named a time zone, leave this without offset '
                               "and put its IANA name in this request's top-level `with_timeZone` field.",
                  'summary': 'Required. Title.',
                  'timeZone': 'Optional. The time zone the event should be created in, as an IANA Time Zone '
                              'Database name (for example, `America/Los_Angeles`). Only use this parameter if the '
                              'user explicitly states a time zone, but always set it when they do, even if that '
                              "time zone looks like the user's own. Otherwise leave it unset: the server resolves "
                              "the user's time zone automatically.",
                  'useDefaultReminders': 'Optional. Whether to use the default reminders for the event. If true, '
                                         'the event will use default reminders. Cannot be set to true if '
                                         '`with_overrideReminders` are specified. If set to false and '
                                         '`with_overrideReminders` is empty or unset, the event will have no '
                                         'reminders. Defaults to `false` if `with_overrideReminders` is set, '
                                         'otherwise defaults to `true`.',
                  'visibility': 'Optional. Visibility of the event. Possible values are: - `default` - Uses the '
                                'default visibility for events on the calendar. Default value. - `public` - The '
                                'event is public and event details are visible to all readers of the calendar. - '
                                '`private` - Only event attendees may view event details.',
                  'workingLocationProperties': 'Optional. Working location properties (if `with_eventType` is '
                                               '`WORKING_LOCATION`). Takes: {"customLocationLabel": string '
                                               '(Optional. The label for a custom location. Required if type is '
                                               '`CUSTOM_LOCATION`. Only one of this field or officeLocation should '
                                               'be set.), "officeLocation": {"buildingId": string (Optional. The '
                                               'building ID.), "deskId": string (Optional. The desk ID.), '
                                               '"floorId": string (Optional. The floor ID.), "floorSectionId": '
                                               'string (Optional. The floor section ID.), "label": string '
                                               '(Optional. Human-readable label for the office location.)} '
                                               '(Optional. The office location details. Required if type is '
                                               '`OFFICE_LOCATION`. Only one of this field or customLocationLabel '
                                               'should be set.), "type": "WORKING_LOCATION_TYPE_UNSPECIFIED" | '
                                               '"HOME_OFFICE" | "CUSTOM_LOCATION" | "OFFICE_LOCATION" (Optional. '
                                               'Working location type.)}.'},
 'update_event': {'addGoogleMeetUrl': 'Optional. If true, creates or updates a Google Meet URL for the event. '
                                      'Ignored if Meet is disabled.',
                  'addedAttachments': 'Optional. File attachments to add to the event. Takes: a list of '
                                      '{"fileUrl": string (Required. URL link to the attachment.), "title": string '
                                      '(Optional. Attachment title.)}.',
                  'addedAttendeeEmails': 'Optional. Deprecated: use `addedAttendees` instead.',
                  'addedAttendees': 'Optional. Attendees to add to the event. Takes: a list of '
                                    '{"additionalGuests": integer (Optional. Number of additional guests. Default: '
                                    '`0`.), "displayName": string (Optional. Name.), "email": string (Required. '
                                    'Attendee\'s email address.), "optionalAttendee": boolean (Optional. Whether '
                                    'attendee is optional. Default: `false`.), "resource": boolean (Optional. '
                                    'Whether attendee is a resource (for example, room). Immutable, can only be '
                                    'set when the attendee is initially added. Default: `false`.), '
                                    '"responseStatus": string (Optional. Response status. Possible values are: * '
                                    '`needsAction` - Attendee has not responded to the invitation (recommended for '
                                    'new events). * `declined` - Attendee has declined the invitation. * '
                                    '`tentative` - Attendee has tentatively accepted the invitation. * `accepted` '
                                    '- Attendee has accepted the invitation.)}.',
                  'allDay': 'Optional. Changes the event to all-day. Set this to true when the user asks to move '
                            'the event to one or more whole days, with `change_start` on the first day and '
                            '`change_end` on the day after the last day. If set, `change_start`/`change_end` must '
                            'also be provided. For `OUT_OF_OFFICE` and `FOCUS_TIME` events, leave this unset and '
                            'use midnight-to-midnight times.',
                  'availability': 'Optional. Whether the event blocks time on the calendar. Takes: '
                                  '"AVAILABILITY_UNSPECIFIED" | "AVAILABILITY_BUSY" | "AVAILABILITY_FREE".',
                  'calendarId': 'Optional. ID of the calendar containing the event. Email address - can be '
                                'resolved using `list_calendars`. Default: primary calendar.',
                  'colorId': 'Optional. New color of the event. For a list of color IDs, refer to the '
                             'documentation of the Event resource.',
                  'description': 'Optional. New description. Can contain HTML.',
                  'endTime': 'Optional. New end time (ISO 8601). Follows the same rules as `change_start`.',
                  'eventId': 'Required. Event ID. Can be resolved using `list_events` or `search_events`.',
                  'googleMeetUrl': 'Optional. Allows attaching an existing Google Meet URL or meeting ID to the '
                                   'event. Overrides the value of `with_addGoogleMeetUrl`.',
                  'guestPermissions': 'Optional. Guest permission settings for this event. Takes: '
                                      '{"guestsCanInviteOthers": boolean (Optional. Whether guests can invite '
                                      'others.), "guestsCanModify": boolean (Optional. Whether guests can modify '
                                      'the event.), "guestsCanSeeGuests": boolean (Optional. Whether guests can '
                                      'see other guests.)}.',
                  'location': 'Optional. New location.',
                  'notificationLevel': 'Optional. Email notification to send for this event update. Default: '
                                       '`NONE` for room-only updates, `ALL` otherwise. Takes: '
                                       '"NOTIFICATION_LEVEL_UNSPECIFIED" | "NONE" | "EXTERNAL_ONLY" | "ALL".',
                  'overrideReminders': 'Optional. If set, replaces all existing reminders for the event. Takes: a '
                                       'list of {"method": string (Required. Delivery method. Possible values are: '
                                       '* `email` - Reminders are sent via email. * `popup` - Reminders are sent '
                                       'via a UI popup.), "minutes": integer (Required. Minutes in advance that '
                                       'the reminder is triggered.)}.',
                  'removedAttachmentFileUrls': 'Optional. File attachments to remove from the event.',
                  'removedAttendeeEmails': 'Optional. The attendees of the event to remove, as email addresses.',
                  'startTime': 'Optional. New start time (ISO 8601). Preserves duration if updating only start. '
                               'Pass the local time with no UTC offset and no trailing `Z` (for example '
                               '`2026-04-30T10:00:00`); only include an offset if the user themselves stated one. '
                               'If the user named a time zone, leave this without offset and put its IANA name in '
                               "this request's top-level `with_timeZone` field.",
                  'summary': 'Optional. New title.',
                  'timeZone': 'Optional. The time zone the event should be updated to, as an IANA Time Zone '
                              'Database name (for example, `America/Los_Angeles`). Only use this parameter if the '
                              'user explicitly states a time zone, but always set it when they do, even if that '
                              "time zone looks like the user's own. Otherwise leave it unset: the server resolves "
                              "the user's time zone automatically.",
                  'useDefaultReminders': 'Optional. Whether to use the default reminders for the event. If true, '
                                         'the event will use default reminders (and clear override reminders). '
                                         'Cannot be set to true if `with_overrideReminders` are specified. If set '
                                         'to false and `with_overrideReminders` is empty or unset, all reminders '
                                         'are removed.',
                  'visibility': 'Optional. New visibility of the event. Possible values are: - `default` - Uses '
                                'the default visibility for events on the calendar. Default value. - `public` - '
                                'Event details are visible to all readers of the calendar. - `private` - The event '
                                'is private and only event attendees may view event details.'},
 'delete_event': {'calendarId': 'Optional. ID of the calendar containing the event. Email address - can be '
                                'resolved using `list_calendars`. Default: primary calendar.',
                  'eventId': 'Required. The ID of the event to delete.',
                  'notificationLevel': 'Optional. Which email notification should be sent for this event update. '
                                       'Default: `ALL`. Takes: "NOTIFICATION_LEVEL_UNSPECIFIED" | "NONE" | '
                                       '"EXTERNAL_ONLY" | "ALL".'},
 'respond_to_event': {'calendarId': 'Optional. ID of the calendar containing the event. Email address - can be '
                                    'resolved using `list_calendars`. Default: primary calendar.',
                      'eventId': 'Required. The ID of the event to respond to.',
                      'notificationLevel': 'Optional. Which email notification should be sent for this event '
                                           'update. Default: `EXTERNAL_ONLY`. Takes: '
                                           '"NOTIFICATION_LEVEL_UNSPECIFIED" | "NONE" | "EXTERNAL_ONLY" | "ALL".',
                      'responseComment': "Optional. The user's comment attached to the response.",
                      'responseStatus': "Required. The new user's response status of the event. Possible values "
                                        'are: - `declined` - The attendee has declined the invitation. - '
                                        '`tentative` - The attendee has tentatively accepted the invitation. - '
                                        '`accepted` - The attendee has accepted the invitation.'},
 'search_events': {'pageSize': 'Optional. Maximum number of entries returned on one result page. Default `20`, max '
                               '`50` (values above `50` are clamped to `50`).',
                   'pageToken': 'Optional. Token specifying which result page to return. Must be the '
                                '`nextPageToken` from a previous `search_events` call with the same `query`.',
                   'query': 'Required. Non-empty query string to search for events (case-insensitive, max 10240 '
                            'UTF-8 bytes). Must contain at least one non-whitespace character. Use `list_events` '
                            'to list or filter events by time range without a search query.'}}
