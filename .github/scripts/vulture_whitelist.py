# ruff: noqa: F821, B018
"""Verified vulture false positives for ``scripts/``.

Each name below is reached dynamically, so vulture cannot see the reference.
Keep this list to items that were checked by hand; a new entry needs a note
that names the dispatch mechanism. The bare names are intentional: vulture
counts every name in this module as used, so ruff's F821/B018 are silenced for
the file above.
"""

# html.parser.HTMLParser dispatches these callbacks from feed(); subclasses
# only override them:
#   scripts/blackboard/bbml.py: handle_starttag (BBMLParser), handle_endtag,
#                               handle_data, handle_starttag (_LinkCollector)
#   scripts/blackboard/content_rules.py: handle_starttag (_LinkCollector)
handle_starttag
handle_endtag
handle_data

# yt-dlp discovers plugin extractors through the ``yt_dlp_plugins`` package
# namespace (``plugin_name="blackboard_ted_schema"``), not by import:
#   scripts/blackboard/ytdlp-plugins/ted-schema/yt_dlp_plugins/extractor/ted_schema.py
TedTalkSchemaIE
