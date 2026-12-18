"""Exercise public MCP schemas and workflows through a real stdio subprocess."""

from __future__ import annotations

import asyncio
import json
import mailbox
import os
import sys
import tempfile
import time
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from thunderbird_mcp import index


def wait_for_build(server, seconds=10):
    """Wait for the background build, which must not outlive a test's patches."""
    deadline = time.monotonic() + seconds
    while not server._build.get("finished") and time.monotonic() < deadline:
        time.sleep(0.02)


class ReplyRecipientsTests(unittest.TestCase):
    def test_reply_refuses_incomplete_legacy_headers(self):
        from thunderbird_mcp import server
        with patch.object(server._messages, "get_email", return_value={"headers_complete": False}), \
                patch.object(server._outgoing, "prepare_draft") as prepare:
            with self.assertRaisesRegex(ValueError, "reply headers"):
                server.draft_reply("123", "Hello")
            prepare.assert_not_called()

    def test_reply_all_honors_reply_to_and_excludes_self_and_duplicates(self):
        from thunderbird_mcp.server import _reply_headers
        result = _reply_headers({
            "from": "Robot <robot@example.test>", "reply_to": "Team <team@example.test>",
            "to": "Me <me@example.test>, Person <person@example.test>",
            "cc": "TEAM@example.test, other@example.test, me@example.test",
            "subject": "The project", "message_id": "<child@example.test>",
            "references": "<root@example.test> <child@example.test>",
        }, {"from_email": "me@example.test"}, True)
        self.assertEqual(result["to"], ["team@example.test", "person@example.test"])
        self.assertEqual(result["cc"], ["other@example.test"])
        self.assertEqual(result["references"], ["<root@example.test>", "<child@example.test>"])
        self.assertEqual(result["in_reply_to"], "<child@example.test>")
        self.assertEqual(result["subject"], "Re: The project")

    def test_reply_to_sent_mail_uses_original_recipient(self):
        from thunderbird_mcp.server import _reply_headers
        result = _reply_headers({"from": "me@example.test", "to": "person@example.test",
                                 "subject": "Re: Follow up"}, {"from_email": "me@example.test"}, False)
        self.assertEqual(result["to"], ["person@example.test"])
        self.assertEqual(result["subject"], "Re: Follow up")

    def test_reply_uses_account_bound_to_live_reference(self):
        from thunderbird_mcp import server
        message = {"account_id": "account2", "from": "sender@example.test",
                   "subject": "An update", "message_id": "<update@example.test>"}
        with patch.object(server._messages, "get_email", return_value=message), \
             patch.object(server._outgoing, "account_config", return_value={"from_email": "me@example.test"}) as config, \
             patch.object(server._outgoing, "prepare_draft", return_value={"draft_id": "synthetic"}) as prepare:
            server.draft_reply("thunderbird://imap/fixture", "Reviewed text")
        config.assert_called_once_with("account2")
        self.assertEqual(prepare.call_args.kwargs["account"], "account2")

    def test_reply_does_not_guess_between_unknown_local_accounts(self):
        from thunderbird_mcp import server
        with patch.object(server._messages, "get_email", return_value={"folder": "Local Folders/Archive"}), \
             patch.object(server._outgoing, "infer_account", return_value=None), \
             patch.object(server._outgoing, "list_accounts", return_value={"accounts": [{"account_id": "account1"}, {"account_id": "account2"}]}), \
             patch.object(server._outgoing, "prepare_draft") as prepare:
            with self.assertRaisesRegex(ValueError, "Select an account explicitly"):
                server.draft_reply("42", "Reviewed text")
        prepare.assert_not_called()

    def test_live_resource_preserves_encoded_folder_segments(self):
        from thunderbird_mcp import server
        folder = "Archive%2F100%25%20complete"
        with patch.object(server._messages, "get_email", return_value={"body": "fixture"}) as read:
            json.loads(server.live_message_resource("account1", "fingerprint", folder, "11", "22"))
        read.assert_called_once_with(reference=f"thunderbird://imap/account1/fingerprint/{folder}/11/22")


class ToolsetTests(unittest.TestCase):
    def test_every_registered_tool_belongs_to_a_toolset(self):
        from thunderbird_mcp import policy, server
        grouped = set().union(*policy.TOOLSETS.values())
        self.assertEqual(set(server.mcp._policy_capabilities) - grouped, set())

    def test_toolsets_narrow_discovery_and_dispatch_but_not_explicit_allowlists(self):
        from thunderbird_mcp import policy, server

        base = {key: value for key, value in os.environ.items() if not key.startswith("TB_MCP_")}

        def listed(**env):
            with patch.dict(os.environ, {**base, "TB_MCP_PROFILE": "full", **env}, clear=True):
                return {tool.name for tool in asyncio.run(server.mcp.list_tools())}

        everything = listed()
        core = listed(TB_MCP_TOOLSETS="core")
        self.assertEqual(core, set(policy.TOOLSETS["core"]))
        self.assertEqual(listed(TB_MCP_TOOLSETS="core,export"), core | policy.TOOLSETS["export"])
        self.assertEqual(listed(TB_MCP_TOOLSETS="all"), everything)
        self.assertEqual(listed(TB_MCP_TOOLSETS="core", TB_MCP_TOOLS="plan_export"), {"plan_export"})
        with patch.dict(os.environ, {**base, "TB_MCP_PROFILE": "full", "TB_MCP_TOOLSETS": "core"}, clear=True), \
                self.assertRaises(policy.PolicyError):
            asyncio.run(server.mcp.call_tool("plan_export", {"items": [], "directory": "/tmp"}))
        with patch.dict(os.environ, {"TB_MCP_TOOLSETS": "core,typo"}), self.assertRaises(ValueError):
            policy.enabled_toolsets()
        contacts = {"list_address_books", "search_contacts", "get_contact"}
        self.assertFalse((contacts | {"list_filters"}) & core)
        self.assertEqual(listed(TB_MCP_TOOLSETS="core,contacts"), core | contacts)
        self.assertIn("list_filters", listed(TB_MCP_TOOLSETS="core,organize"))


class BackgroundIndexTests(unittest.TestCase):
    def test_first_build_runs_in_background_and_search_explains_state(self):
        from thunderbird_mcp import server
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "profile" / "ImapMail" / "mail.example.test"
            folder.mkdir(parents=True)
            message = EmailMessage()
            message["From"], message["To"] = "a@example.test", "b@example.test"
            message["Subject"], message["Message-ID"] = "Background build", "<bg@example.test>"
            message.set_content("Quokka ledger")
            box = mailbox.mbox(folder / "INBOX")
            box.add(message)
            box.close()
            (folder / "INBOX.msf").touch()
            env = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            env.update(TB_PROFILE=str(root / "profile"), TB_MAIL_INDEX_DB=str(root / "index.sqlite"),
                       TB_MCP_PROFILE="draft-only")
            with patch.dict(os.environ, env, clear=True), patch.dict(server._build, clear=True), \
                    patch.object(server, "_background_builds", True):
                missing = server.search_email("quokka", semantic=False)
                self.assertIn("Call reindex", missing["error"])
                self.assertEqual(server.reindex()["status"], "started")
                wait_for_build(server)
                self.assertNotIn("error", server._build["outcome"])
                self.assertEqual(server.search_email("quokka", semantic=False)["count"], 1)
                refreshed = server.reindex()
                self.assertEqual(refreshed["last_background_build"]["messages_added"], 1)
                self.assertEqual(refreshed["messages_added"], 0)

    def test_scoped_reindex_runs_in_the_foreground_before_any_build(self):
        from thunderbird_mcp import server
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "profile" / "ImapMail" / "mail.example.test"
            folder.mkdir(parents=True)
            for name, word in (("INBOX", "quokka"), ("Archive", "wombat")):
                message = EmailMessage()
                message["Subject"], message["Message-ID"] = name, f"<{name}@example.test>"
                message.set_content(word)
                box = mailbox.mbox(folder / name)
                box.add(message)
                box.close()
                (folder / f"{name}.msf").touch()
            env = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            env.update(TB_PROFILE=str(root / "profile"), TB_MAIL_INDEX_DB=str(root / "index.sqlite"),
                       TB_MCP_PROFILE="draft-only")
            with patch.dict(os.environ, env, clear=True), patch.dict(server._build, clear=True), \
                    patch.object(server, "_background_builds", True):
                result = server.reindex(folder="mail.example.test/INBOX")
                self.assertEqual((result["folders_indexed"], result["messages_added"]), (1, 1))
                self.assertFalse(server._build)
                with self.assertRaises(ValueError):
                    server.reindex(folder="mail.example.test/Missing")

    def test_reindex_folders_and_status_report_what_each_file_holds(self):
        from thunderbird_mcp import cli, server
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "profile" / "Mail" / "Local Folders"
            folder.mkdir(parents=True)
            box = mailbox.mbox(folder / "Inbox")
            for name, status in (("kept", "0001"), ("gone", "0009")):
                message = EmailMessage()
                message["X-Mozilla-Status"] = status
                message["Subject"], message["Message-ID"] = name, f"<{name}@example.test>"
                message.set_content("Quokka")
                box.add(message)
            box.close()
            (folder / "Inbox.msf").touch()
            env = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            env.update(TB_PROFILE=str(root / "profile"), TB_MAIL_INDEX_DB=str(root / "index.sqlite"))
            # In the foreground, as tbmail runs it: the result then describes the folders parsed.
            with patch.dict(os.environ, env, clear=True), patch.dict(server._build, clear=True), \
                    patch.object(server, "_background_builds", False):
                expected = {"folder": "Local Folders/Inbox", "in_file": 2, "skipped": {"deleted": 1}}
                built = server.reindex()
                self.assertEqual(built["folders"], [{**expected, "indexed": 1}])
                # Status says where search by meaning keeps its model; nothing is downloaded to say so.
                with patch.dict(os.environ, {"FASTEMBED_CACHE_PATH": str(root / "models")}):
                    shown = server.mail_status()["search"]
                self.assertEqual((shown["model_cache"], shown["model_cached"]), (str(root / "models"), False))
                listed = server.list_folders()["folders"]
                self.assertEqual([{key: row[key] for key in (*expected, "messages")} for row in listed],
                                 [{**expected, "messages": 1}])
                self.assertEqual(server.mail_status()["index"]["skipped_messages"], {"folders_checked": 1, "deleted": 1})
                self.assertNotIn("folders", server.reindex())  # Nothing changed, nothing parsed.
                shown = cli.render(built, cli.parser().parse_args(["reindex"])).splitlines()
                self.assertEqual(shown[1:3], [
                    "Local Folders/Inbox: 1 indexed of 2 in the file",
                    "  1 not indexed: deleted in Thunderbird, in the file until the folder is compacted"])
                self.assertTrue(shown[0].startswith("Parsed 1 folder(s) (1 messages) in "))
                self.assertEqual(cli.render(server.list_folders(), cli.parser().parse_args(["folders"])).splitlines()[:2],
                                 ["1 folders, 1 messages indexed", "Local Folders/Inbox: 1 indexed of 2 in the file"])

    def test_scoped_reindex_during_a_build_says_the_folder_was_not_refreshed(self):
        from thunderbird_mcp import server
        with patch.dict(server._build, {"started": time.time(), "folders_started": 0}, clear=True), \
                patch.object(server, "_background_builds", True):
            result = server.reindex(folder="mail.example.test/INBOX")
        self.assertEqual(result["status"], "building")
        self.assertIn("mail.example.test/INBOX was not refreshed", result["notice"])


class IndexRecoveryTests(unittest.TestCase):
    def test_failed_build_is_reported_and_interrupted_build_is_marked(self):
        from thunderbird_mcp import index, server
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            env.update(TB_PROFILE=str(root / "missing"), TB_MAIL_INDEX_DB=str(root / "index.sqlite"))
            with patch.dict(os.environ, env, clear=True), patch.dict(server._build, clear=True), \
                    patch.object(server, "_background_builds", True):
                self.assertEqual(server.reindex()["status"], "started")
                wait_for_build(server)
                failure = server.search_email("anything", semantic=False)["error"]
                self.assertIn("failed", failure)
                self.assertIn("TB_PROFILE", failure)
                self.assertIn("error", server.mail_status()["index_build"]["outcome"])
                retried = server.reindex()
                self.assertIn("previous_error", retried)
                # Left running, the retry would go on against the real profile
                # and index once these patches are undone.
                wait_for_build(server)

            folder = root / "profile" / "ImapMail" / "mail.example.test"
            folder.mkdir(parents=True)
            box = mailbox.mbox(folder / "INBOX")
            message = EmailMessage()
            message["Subject"], message["Message-ID"] = "Partial", "<partial@example.test>"
            message.set_content("body")
            box.add(message)
            box.close()
            (folder / "INBOX.msf").touch()
            database = root / "partial.sqlite"
            with patch.object(index, "_iter_messages", side_effect=RuntimeError("interrupted")), \
                    self.assertRaises(RuntimeError):
                index.reindex(db_path=database, profile=root / "profile")
            self.assertTrue(index.build_incomplete(database))
            index.reindex(db_path=database, profile=root / "profile")
            self.assertFalse(index.build_incomplete(database))


class MCPProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_profiles_hide_and_reject_disallowed_protocol_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            base = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            base.update(TB_PROFILE=str(root / "unused-profile"),
                        TB_MAIL_INDEX_DB=str(root / "unused-index.sqlite"),
                        TB_OUTBOX_DB=str(root / "unused-outbox.sqlite"))
            for profile, names in (("read-only", "get_email,send_draft"),
                                   ("draft-only", "draft_email,send_draft")):
                env = {**base, "TB_MCP_PROFILE": profile, "TB_MCP_TOOLS": names}
                parameters = StdioServerParameters(command=sys.executable,
                    args=["-m", "thunderbird_mcp.server"], env=env,
                    cwd=str(Path(__file__).resolve().parents[1]))
                async with stdio_client(parameters) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        listed = {tool.name for tool in (await session.list_tools()).tools}
                        expected = {"get_email"} if profile == "read-only" else {"draft_email"}
                        self.assertEqual(listed, expected)
                        response = await session.call_tool("send_draft", {"draft_id": "synthetic"})
                        self.assertTrue(response.isError)
                        # Resource reads must not bypass a get_email allowlist.
                        if profile == "draft-only":
                            with self.assertRaises(Exception):
                                await session.read_resource("thunderbird://message/synthetic")
            self.assertFalse((root / "unused-outbox.sqlite").exists())
            self.assertFalse((root / "unused-index.sqlite").exists())

    async def test_tools_resources_prompts_search_read_and_draft(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "profile"
            account = profile / "ImapMail" / "mail.example.test"
            account.mkdir(parents=True)
            path = account / "INBOX"
            message = EmailMessage()
            message["From"] = "Sender <sender@example.test>"
            message["To"] = "Me <me@example.test>"
            message["Subject"] = "Synthetic mailbox integration"
            message["Message-ID"] = "<integration@example.test>"
            message["Date"] = "Mon, 02 Nov 2026 09:00:00 +0000"
            message.set_content("Fixture body for protocol verification.")
            message.add_attachment("The Zephyrlattice release is approved.\n", subtype="plain", filename="release.txt")
            box = mailbox.mbox(path)
            box.add(message)
            box.flush()
            box.close()
            path.with_suffix(".msf").touch()
            (profile / "prefs.js").write_text('\n'.join([
                'user_pref("mail.accountmanager.defaultaccount", "account1");',
                'user_pref("mail.account.account1.identities", "id1");',
                'user_pref("mail.account.account1.server", "server1");',
                'user_pref("mail.identity.id1.useremail", "me@example.test");',
                'user_pref("mail.identity.id1.fullName", "Test User");',
                'user_pref("mail.identity.id1.smtpServer", "smtp1");',
                'user_pref("mail.smtpserver.smtp1.hostname", "smtp.example.test");',
                'user_pref("mail.smtpserver.smtp1.port", 465);',
                'user_pref("mail.smtpserver.smtp1.try_ssl", 3);',
                'user_pref("mail.smtpserver.smtp1.username", "test");',
                'user_pref("mail.server.server1.hostname", "imap.example.test");',
                'user_pref("mail.server.server1.userName", "test");',
                'user_pref("mail.server.server1.directory-rel", "[ProfD]ImapMail/mail.example.test");',
            ]))
            database = root / "mail.sqlite"
            index.reindex(db_path=database, profile=profile)
            env = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            env.update(TB_PROFILE=str(profile), TB_MAIL_INDEX_DB=str(database),
                       TB_OUTBOX_DB=str(root / "outbox.sqlite"),
                       TB_SMTP_FROM="me@example.test", TB_FROM="me@example.test",
                       TB_IMAP_HOST="imap.example.test", TB_IMAP_USER="test")
            parameters = StdioServerParameters(command=sys.executable,
                args=["-m", "thunderbird_mcp.server"], env=env,
                cwd=str(Path(__file__).resolve().parents[1]))
            async with stdio_client(parameters) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialization = await session.initialize()
                    self.assertEqual(initialization.serverInfo.name, "thunderbird")
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    self.assertTrue({"search_email", "draft_reply", "get_email_reference", "reindex",
                                     "get_thread", "mail_status", "search_live_email",
                                     "list_accounts", "get_attachment_text", "save_draft_to_thunderbird"} <= set(tools))
                    # The default agent surface is draft-only and lean.
                    self.assertFalse({"send_draft", "send_email", "move_emails", "export_attachment"} & set(tools))
                    self.assertLessEqual(len(tools), 22)
                    self.assertTrue(tools["search_email"].annotations.readOnlyHint)
                    self.assertFalse(tools["save_draft_to_thunderbird"].annotations.readOnlyHint)
                    self.assertTrue(tools["save_draft_to_thunderbird"].annotations.openWorldHint)
                    self.assertTrue(tools["search_live_email"].annotations.readOnlyHint)
                    self.assertTrue(tools["search_live_email"].annotations.openWorldHint)
                    self.assertIn("account", tools["draft_email"].inputSchema["properties"])
                    self.assertIn("has_attachment", tools["search_email"].inputSchema["properties"])
                    self.assertEqual(tools["search_email"].inputSchema["properties"]["match"]["default"], "auto")
                    self.assertIn("find_mail", [p.name for p in (await session.list_prompts()).prompts])
                    templates = await session.list_resource_templates()
                    self.assertIn("thunderbird://message/{key}",
                                  [t.uriTemplate for t in templates.resourceTemplates])

                    async def call(name, arguments):
                        response = await session.call_tool(name, arguments)
                        self.assertFalse(response.isError, response.content)
                        return response.structuredContent or json.loads(response.content[0].text)

                    result = await call("search_email", {"query": "integration", "semantic": False})
                    self.assertEqual(result["count"], 1)
                    reference = result["results"][0]["reference"]
                    result = await call("get_email", {"reference": reference})
                    self.assertIn("Fixture body", result["body"])
                    resource = await session.read_resource(reference)
                    resource_message = json.loads(resource.contents[0].text)
                    self.assertEqual(resource_message["message_id"], "<integration@example.test>")
                    citation = await call("get_email_reference", {"reference": reference})
                    self.assertEqual(citation["reference"], reference)
                    accounts = await call("list_accounts", {})
                    self.assertEqual(accounts["default_account"], "account1")
                    scoped = await call("search_email", {"query": "integration", "account": "account1", "semantic": False})
                    self.assertEqual(scoped["count"], 1)
                    folders = await call("list_folders", {"account": "account1"})
                    self.assertEqual(folders["total_messages"], 1)
                    attachment_match = await call("search_email", {"query": "has:attachment Zephyrlattice", "semantic": False})
                    self.assertEqual(attachment_match["results"][0]["reference"], reference)
                    self.assertEqual(attachment_match["results"][0]["match_source"], "attachment")
                    attachment = await call("get_attachment_text", {"reference": reference, "attachment_id": "1"})
                    self.assertIn("Zephyrlattice release", attachment["text"])
                    draft = await call("draft_reply", {"reference": reference, "body": "A synthetic reply."})
                    self.assertIn("draft_id", draft)
                    # No network send tool is called. Inspecting a persistent draft
                    # verifies the full process contract without mailing anyone.
                    saved = await call("get_draft", {"draft_id": draft["draft_id"]})
                    self.assertIn("sender@example.test", json.dumps(saved))
                    self.assertIn("<integration@example.test>", json.dumps(saved))
                    phrase = await call("search_email", {"query": '"fixture body" subject:integration', "semantic": False})
                    self.assertEqual((phrase["count"], phrase["results"][0]["match_type"]), (1, "all_terms"))
                    self.assertEqual(phrase["diagnostics"]["tier"], "exact")
                    absent = await call("search_email", {"query": "integration unfindablewordxyz", "semantic": False, "match": "any"})
                    self.assertEqual((absent["count"], absent["diagnostics"]["tier"]), (0, "none"))
                    for query in ("before:nonsense", '"unclosed'):
                        error = await session.call_tool("search_email", {"query": query})
                        self.assertTrue(error.isError, query)
                    error = await session.call_tool("search_email", {"query": "integration", "match": "most"})
                    self.assertTrue(error.isError)

    async def test_calendar_and_invitation_tools_through_protocol(self):
        from test_calendars import build_profile
        from test_invitations import invitation
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "profile"
            build_profile(profile)
            account = profile / "ImapMail" / "imap.example.test-1"
            account.mkdir(parents=True)
            box = mailbox.mbox(account / "INBOX")
            box.add(invitation())
            box.flush()
            box.close()
            (account / "INBOX.msf").touch()
            database = root / "mail.sqlite"
            index.reindex(db_path=database, profile=profile)
            base = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
            base.update(TB_PROFILE=str(profile), TB_MAIL_INDEX_DB=str(database),
                        TB_OUTBOX_DB=str(root / "outbox.sqlite"), TB_MCP_TOOLSETS="core,calendar")

            async def run(environment, exercise):
                parameters = StdioServerParameters(command=sys.executable, args=["-m", "thunderbird_mcp.server"],
                                                   env=environment, cwd=str(Path(__file__).resolve().parents[1]))
                async with stdio_client(parameters) as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        await session.initialize()
                        await exercise(session)

            async def call(session, name, arguments):
                response = await session.call_tool(name, arguments)
                self.assertFalse(response.isError, response.content)
                return response.structuredContent or json.loads(response.content[0].text)

            async def full(session):
                calendars = await call(session, "list_calendars", {})
                self.assertEqual(calendars["count"], 4)
                events = await call(session, "list_events", {"start": "2026-03-30", "end": "2026-03-30",
                                                             "timezone": "Europe/Berlin"})
                self.assertEqual([(item["title"], item["start"]) for item in events["events"]],
                                 [("Standup", "2026-03-30T09:00:00+02:00")])
                occurrence = events["events"][0]
                detail = await call(session, "get_event", {"calendar_id": occurrence["calendar_id"],
                                                           "event_id": occurrence["event_id"],
                                                           "recurrence_id": occurrence["recurrence_id"]})
                self.assertEqual(detail["organizer"]["email"], "boss@example.test")
                found = await call(session, "search_email", {"query": "Budget", "semantic": False})
                reference = found["results"][0]["reference"]
                parsed = await call(session, "get_invitation", {"reference": reference})
                self.assertEqual(parsed["events"][0]["my_attendees"][0]["partstat"], "NEEDS-ACTION")
                draft = await call(session, "draft_invitation_reply", {"reference": reference, "response": "decline"})
                saved = await call(session, "get_draft", {"draft_id": draft["draft_id"]})
                self.assertIn("METHOD:REPLY", saved["calendar"])
                self.assertIn("PARTSTAT=DECLINED", saved["calendar"])
                self.assertEqual(saved["to"], ['"Boss, The" <boss@example.test>'])

            async def restricted(session):
                tools = {tool.name for tool in (await session.list_tools()).tools}
                self.assertTrue({"list_calendars", "list_events", "get_event", "get_invitation"} <= tools)
                self.assertNotIn("draft_invitation_reply", tools)
                denied = await session.call_tool("draft_invitation_reply", {"reference": "<invite@example.test>",
                                                                            "response": "accept"})
                self.assertTrue(denied.isError)
                calendars = await call(session, "list_calendars", {})
                self.assertEqual([item["id"] for item in calendars["calendars"]], ["cal-net"])

            await run(base, full)
            await run({**base, "TB_MCP_PROFILE": "read-only", "TB_MCP_ACCOUNTS": "account2"}, restricted)


if __name__ == "__main__":
    unittest.main()
