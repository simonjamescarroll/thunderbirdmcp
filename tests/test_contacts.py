"""Address book reads use synthetic Thunderbird stores; no real profile is opened."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from thunderbird_mcp import contacts, policy, server
from test_accounts import account_prefs
from test_calendars import write_prefs

SCHEMA = """
CREATE TABLE properties (card TEXT, name TEXT, value TEXT);
CREATE TABLE lists (uid TEXT PRIMARY KEY, name TEXT, nickName TEXT, description TEXT);
CREATE TABLE list_cards (list TEXT, card TEXT, PRIMARY KEY(list, card));
CREATE INDEX properties_card ON properties(card);
CREATE INDEX properties_name ON properties(name);
PRAGMA user_version=4;
"""

ANA = "\r\n".join([
    "BEGIN:VCARD", "VERSION:4.0", "FN:Ana García", "N:García;Ana;;;", "NICKNAME:Ani",
    "EMAIL;PREF=2:ana.work@example.test", "EMAIL:ana.other@example.test", "EMAIL;PREF=1:ana@example.test",
    "ORG:Example Co;R&D", "TITLE:Engineer\\, senior", "TEL;TYPE=cell:+34 600 000 000",
    'TEL;VALUE=uri;TYPE="work,voice":tel:+34-900-000-000', "UID:vc-1", "END:VCARD", ""])
# vCard 3.0 as Google CardDAV sends it: folded lines and an escaped colon.
DAV = "\r\n".join([
    "BEGIN:VCARD", "VERSION:3.0", "FN:Dav Per", " son", "N:Person;Dav;;;", "item1.EMAIL;TYPE=INTERNET:carddav@example.test",
    "ORG:Ops\\, Inc\\:;Sec\\;ret", "TITLE:Line\\none\\\\two", "END:VCARD", ""])


def write_book(path: Path, cards: dict, lists=(), members=()):
    """Leave the data only in an uncheckpointed WAL, as a running Thunderbird can."""
    staging = path.with_name("staging-" + path.name)
    conn = sqlite3.connect(staging)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(SCHEMA)
    for card, props in cards.items():
        conn.executemany("INSERT INTO properties VALUES (?,?,?)", [(card, k, v) for k, v in props.items()])
    conn.executemany("INSERT INTO lists VALUES (?,?,?,?)", lists)
    conn.executemany("INSERT INTO list_cards VALUES (?,?)", members)
    conn.commit()
    shutil.copyfile(staging, path)
    shutil.copyfile(str(staging) + "-wal", str(path) + "-wal")
    conn.close()
    for suffix in ("", "-wal", "-shm"):
        Path(str(staging) + suffix).unlink(missing_ok=True)


def build_profile(profile: Path):
    profile.mkdir(parents=True)
    prefs = account_prefs()
    # pab and history come from Thunderbird's default prefs; prefs.js keeps only their uid.
    prefs.update({"ldap_2.servers.pab.uid": "uid-pab", "ldap_2.servers.history.uid": "uid-history",
                  "ldap_2.servers.Team.description": "Team", "ldap_2.servers.Team.dirType": 102,
                  "ldap_2.servers.Team.filename": "abook-1.sqlite", "ldap_2.servers.Team.readOnly": True,
                  "ldap_2.servers.Team.carddav.url": "https://dav.example.test/team/",
                  "ldap_2.servers.Locked.description": "Locked", "ldap_2.servers.Locked.dirType": 101,
                  "ldap_2.servers.Locked.filename": "abook-2.sqlite",
                  "ldap_2.servers.Escape.description": "Escape", "ldap_2.servers.Escape.dirType": 101,
                  "ldap_2.servers.Escape.filename": "../outside.sqlite",
                  "ldap_2.servers.Corp.description": "Corp", "ldap_2.servers.Corp.uri": "ldap://ldap.example.test/o=x",
                  "ldap_2.servers.Corp.filename": "ldap.sqlite"})
    write_prefs(profile, prefs)
    write_book(profile / "abook.sqlite", {
        "legacy-1": {"DisplayName": "Zoë Ångström", "FirstName": "Zoë", "LastName": "Ångström",
                     "PrimaryEmail": "zoe@example.test", "SecondEmail": "z.angstrom@example.test",
                     "Company": "Ünited", "JobTitle": "Lead", "WorkPhone": "+1 555 0100",
                     "CellularNumber": "+1 555 0199", "LastModifiedDate": "1767225600"},
        "vc-1": {"_vCard": ANA, "DisplayName": "Stale cache", "PrimaryEmail": "ana@example.test",
                 "SecondEmail": "ana.work@example.test", "Company": "Ignored Inc"},
        "bad-1": {"_vCard": "not a vcard", "DisplayName": "Broken Card", "PrimaryEmail": "broken@example.test"},
    }, lists=[("list-1", "Friends", "pals", "Weekend")],
        members=[("list-1", "legacy-1"), ("list-1", "vc-1"), ("list-1", "gone")])
    write_book(profile / "history.sqlite", {"h-1": {"DisplayName": "", "PrimaryEmail": "collected@example.test"}})
    write_book(profile / "abook-1.sqlite", {"dav-1": {"_vCard": DAV, "DisplayName": "Dav Person"}})
    write_book(profile / "abook-2.sqlite", {"locked-1": {"PrimaryEmail": "hidden@example.test"}})


class VCardTests(unittest.TestCase):
    @staticmethod
    def emails(version, *lines):
        card = "\r\n".join(["BEGIN:VCARD", f"VERSION:{version}", "FN:x", *lines, "END:VCARD"])
        return contacts._from_vcard(card)["emails"]

    def test_type_pref_is_not_a_preference_like_thunderbird(self):
        # VCardProperties.getAllEntriesSorted reads only the PREF parameter.
        for preferred in ("EMAIL;TYPE=PREF:b@example.test", "EMAIL;TYPE=INTERNET,PREF:b@example.test",
                          "EMAIL;TYPE=internet;TYPE=pref:b@example.test", "EMAIL;PREF:b@example.test"):
            self.assertEqual(self.emails("3.0", "EMAIL;TYPE=INTERNET:a@example.test", preferred),
                             ["a@example.test", "b@example.test"], preferred)
        self.assertEqual(self.emails("3.0", "EMAIL:a@example.test", "EMAIL;PREF=1:b@example.test"),
                         ["b@example.test", "a@example.test"])

    def test_vcard_21_bare_pref_and_types(self):
        # translateVCard21 turns bare PREF into PREF=1 and CELL into TYPE=CELL.
        card = "\r\n".join(["BEGIN:VCARD", "VERSION:2.1", "FN:x", "EMAIL;INTERNET:a@example.test",
                             "EMAIL;PREF;INTERNET:b@example.test", "TEL;CELL;VOICE:+1", "END:VCARD"])
        parsed = contacts._from_vcard(card)
        self.assertEqual(parsed["emails"], ["b@example.test", "a@example.test"])
        self.assertEqual(parsed["phones"], [{"number": "+1", "types": ["cell"]}])

    def test_pref_ordering_matches_get_all_entries_sorted(self):
        # Keys: PREF value, or 101, 102, ... for unpreferred entries; stable sort.
        self.assertEqual(self.emails("4.0", "EMAIL;PREF=1:one@example.test", "EMAIL;PREF=0:zero@example.test"),
                         ["zero@example.test", "one@example.test"])
        self.assertEqual(self.emails("4.0", "EMAIL:u1@example.test", "EMAIL;PREF=102:p@example.test",
                                     "EMAIL:u2@example.test"),
                         ["u1@example.test", "p@example.test", "u2@example.test"])

    def test_only_crlf_or_lf_end_a_line(self):
        card = "\r\n".join(["BEGIN:VCARD", "VERSION:4.0", "FN:Real\u2028Name", "EMAIL:real@example.test",
                             "NOTE:hi\u2028EMAIL;PREF=1:spoof@attacker.test\x0bTEL:1\x85X", "END:VCARD"])
        parsed = contacts._from_vcard(card)
        self.assertEqual(parsed["emails"], ["real@example.test"])
        self.assertEqual((parsed["display_name"], parsed["phones"]), ("Real\u2028Name", []))

    def test_non_ascii_or_overlong_pref_digits_do_not_crash(self):
        self.assertEqual(self.emails("4.0", "EMAIL;PREF=\u00b2:a@example.test", "EMAIL;PREF=1:b@example.test",
                                     "EMAIL;PREF=" + "9" * 5000 + ":c@example.test"),
                         ["b@example.test", "a@example.test", "c@example.test"])


class ContactsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.profile = Path(temporary.name) / "profile"
        build_profile(self.profile)
        environment = {key: value for key, value in os.environ.items() if not key.startswith("TB_")}
        patcher = patch.dict(os.environ, {**environment, "TB_PROFILE": str(self.profile)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def snapshot(self):
        return {path.relative_to(self.profile): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in sorted(self.profile.rglob("*")) if path.is_file()}

    def test_tools_leave_every_profile_file_byte_for_byte_unchanged(self):
        before = self.snapshot()
        self.assertIn(Path("abook.sqlite-wal"), before)
        for call in (server.list_address_books, lambda: server.search_contacts("example"),
                     lambda: server.get_contact("pab:vc-1"), lambda: server.get_contact("pab:list-1"),
                     lambda: server.get_contact("Team:dav-1")):
            call()
            self.assertEqual(self.snapshot(), before)

    def test_list_address_books(self):
        result = server.list_address_books()
        books = {item["id"]: item for item in result["address_books"]}
        self.assertEqual(books["pab"]["name"], "Personal Address Book")
        self.assertEqual((books["pab"]["contact_count"], books["pab"]["list_count"]), (3, 1))
        self.assertEqual(books["history"]["name"], "Collected Addresses")
        self.assertEqual((books["Team"]["type"], books["Team"]["read_only"]), ("carddav", True))
        self.assertNotIn("dav.example.test", str(result))
        self.assertIn("valid file name", books["Escape"]["reason"])
        self.assertIn("LDAP", books["Corp"]["reason"])
        self.assertIsNotNone(books["pab"]["store_modified"])

    def test_search_matches_names_and_any_email_in_preference_order(self):
        found = server.search_contacts("ana.other")["results"]
        self.assertEqual([item["id"] for item in found], ["pab:vc-1"])
        self.assertEqual(found[0]["emails"], ["ana@example.test", "ana.work@example.test", "ana.other@example.test"])
        self.assertEqual(found[0]["display_name"], "Ana García")
        self.assertEqual(found[0]["organization"], "Example Co")
        self.assertEqual([item["id"] for item in server.search_contacts("ÅNGSTRÖM")["results"]], ["pab:legacy-1"])
        self.assertEqual([item["id"] for item in server.search_contacts("zoë ång")["results"]], ["pab:legacy-1"])
        self.assertEqual([item["id"] for item in server.search_contacts("ani")["results"]], ["pab:vc-1"])
        # The stale cached DisplayName of a vCard card is not what Thunderbird shows.
        self.assertEqual(server.search_contacts("stale")["total"], 0)
        friends = server.search_contacts("PALS")["results"]
        self.assertEqual(friends, [{"id": "pab:list-1", "type": "list", "address_book": "pab",
                                    "display_name": "Friends", "nickname": "pals", "member_count": 3}])

    def test_limits_and_address_book_selection(self):
        result = server.search_contacts("example.test", limit=2)
        self.assertEqual((result["count"], result["truncated"]), (2, True))
        self.assertGreaterEqual(result["total"], 5)
        only = server.search_contacts("example.test", address_book="history")
        self.assertEqual([item["id"] for item in only["results"]], ["history:h-1"])
        with self.assertRaises(LookupError):
            server.search_contacts("x", address_book="nope")
        for bad in ({"query": ""}, {"query": "x" * 201}, {"query": "x", "limit": 0}, {"query": "x", "limit": True}):
            with self.assertRaises(ValueError):
                server.search_contacts(**bad)

    def test_get_contact_legacy_vcard_and_list(self):
        legacy = server.get_contact("pab:legacy-1")
        self.assertEqual((legacy["first_name"], legacy["last_name"], legacy["organization"], legacy["title"]),
                         ("Zoë", "Ångström", "Ünited", "Lead"))
        self.assertEqual(legacy["emails"], ["zoe@example.test", "z.angstrom@example.test"])
        self.assertEqual(legacy["phones"], [{"number": "+1 555 0100", "types": ["work"]},
                                            {"number": "+1 555 0199", "types": ["cell"]}])
        self.assertEqual((legacy["stored_as"], legacy["last_modified"]), ("properties", "2026-01-01T00:00:00+00:00"))
        card = server.get_contact("pab:vc-1")
        self.assertEqual((card["display_name"], card["first_name"], card["last_name"], card["nickname"]),
                         ("Ana García", "Ana", "García", "Ani"))
        self.assertEqual((card["organization"], card["department"], card["title"]),
                         ("Example Co", "R&D", "Engineer, senior"))
        self.assertEqual(card["phones"], [{"number": "+34 600 000 000", "types": ["cell"]},
                                          {"number": "tel:+34-900-000-000", "types": ["voice", "work"]}])
        self.assertEqual(card["stored_as"], "vcard")
        group = server.get_contact("pab:list-1")
        self.assertEqual(group["member_count"], 3)
        self.assertEqual(group["members"][1], {"id": "pab:vc-1", "display_name": "Ana García", "email": "ana@example.test"})
        self.assertEqual(group["members"][2], {"id": "pab:gone", "missing": True})
        with self.assertRaises(LookupError):
            server.get_contact("pab:nobody")
        with self.assertRaises(ValueError):
            server.get_contact("no-separator")

    def test_carddav_vcard_unfolds_and_unescapes(self):
        card = server.get_contact("Team:dav-1")
        self.assertEqual((card["display_name"], card["emails"]), ("Dav Person", ["carddav@example.test"]))
        self.assertEqual((card["organization"], card["department"]), ("Ops, Inc:", "Sec;ret"))
        self.assertEqual(card["title"], "Line\none\\two")
        self.assertEqual(server.search_contacts("dav per")["results"][0]["id"], "Team:dav-1")

    def test_unreadable_vcard_is_reported_with_cached_fields(self):
        card = server.get_contact("pab:bad-1")
        self.assertIn("could not be read", card["problem"])
        self.assertEqual((card["display_name"], card["emails"]), ("Broken Card", ["broken@example.test"]))
        self.assertIn("problem", server.search_contacts("broken")["results"][0])

    @unittest.skipIf(sys.platform == "win32" or os.geteuid() == 0, "needs POSIX permissions as a normal user")
    def test_unreadable_store_is_reported_not_fatal(self):
        locked = self.profile / "abook-2.sqlite"
        locked.chmod(0)
        self.addCleanup(locked.chmod, 0o644)
        books = {item["id"]: item for item in server.list_address_books()["address_books"]}
        self.assertFalse(books["Locked"]["available"])
        self.assertIn("PermissionError", books["Locked"]["reason"])
        result = server.search_contacts("hidden")
        self.assertEqual(result["total"], 0)
        self.assertIn("Locked", [item["id"] for item in result["skipped_address_books"]])
        with self.assertRaisesRegex(LookupError, "No address book could be read"):
            server.search_contacts("hidden", address_book="Locked")

    def test_damaged_and_missing_stores_are_reported(self):
        for suffix in ("", "-wal"):
            Path(str(self.profile / "abook-2.sqlite") + suffix).unlink()
        books = {item["id"]: item for item in server.list_address_books()["address_books"]}
        self.assertIn("no abook-2.sqlite", books["Locked"]["reason"])
        (self.profile / "abook-2.sqlite").write_bytes(b"not a database" * 100)
        with tempfile.TemporaryDirectory() as scratch, patch.object(tempfile, "tempdir", scratch):
            books = {item["id"]: item for item in server.list_address_books()["address_books"]}
            self.assertEqual(list(Path(scratch).iterdir()), [])
        self.assertIn("unsupported or damaged", books["Locked"]["reason"])
        self.assertTrue(books["pab"]["available"])

    def test_null_and_non_text_columns_are_skipped_consistently(self):
        write_book(self.profile / "history.sqlite", {
            "h-1": {"PrimaryEmail": "legacy@example.test", "_vCard": None, "DisplayName": None, "SecondEmail": b"42"}},
            lists=[("l-1", None, 7, b"blob"), ("l-2", "Club", None, None)])
        card = server.get_contact("history:h-1")
        self.assertEqual((card["emails"], card["display_name"], card["stored_as"]), (["legacy@example.test"], "", "properties"))
        self.assertNotIn("problem", card)
        self.assertEqual(server.search_contacts("none", address_book="history")["total"], 0)
        self.assertEqual(server.search_contacts("42", address_book="history")["total"], 0)
        self.assertEqual(server.search_contacts("club", address_book="history")["results"][0]["nickname"], "")
        self.assertEqual((server.get_contact("history:l-1")["display_name"],
                          server.get_contact("history:l-1")["description"]), ("", ""))

    def test_out_of_range_last_modified_is_null(self):
        for value in ("999999999999999", "9" * 5000, "\u00b2"):
            write_book(self.profile / "history.sqlite", {"h-1": {"PrimaryEmail": "c@example.test",
                                                                 "LastModifiedDate": value}})
            card = server.get_contact("history:h-1")
            self.assertEqual((card["emails"], card["last_modified"]), (["c@example.test"], None))

    @unittest.skipIf(not hasattr(os, "mkfifo"), "needs FIFOs")
    def test_non_regular_files_are_refused_without_blocking(self):
        wal = self.profile / "abook-2.sqlite-wal"
        wal.unlink()
        os.mkfifo(wal)
        books = {item["id"]: item for item in server.list_address_books()["address_books"]}
        self.assertIn("not a regular file", books["Locked"]["reason"])
        self.assertTrue(books["pab"]["available"])

    def test_store_growing_after_the_size_check_is_bounded(self):
        with patch.object(contacts, "MAX_STORE_BYTES", 4096), \
                patch.object(contacts, "_signature", return_value=((10, 1), (10, 1))):
            books = {item["id"]: item for item in server.list_address_books()["address_books"]}
        self.assertIn("64 MiB read limit", books["pab"]["reason"])

    def test_account_restrictions_refuse_profile_wide_books(self):
        for accounts in ({"account1"}, {"account1", "account2"}):
            with policy.context(policy.Policy(accounts=accounts)):
                for call in (server.list_address_books, lambda: server.search_contacts("ana"),
                             lambda: server.get_contact("pab:vc-1")):
                    with self.assertRaisesRegex(policy.PolicyError, "shared by every account"):
                        call()
        with policy.context(policy.Policy(accounts={"account1"})), self.assertRaises(policy.PolicyError):
            contacts.list_address_books()

    def test_read_only_profile_tool_allowlist_and_toolset(self):
        with patch.dict(os.environ, TB_MCP_PROFILE="read-only"):
            self.assertEqual(server.search_contacts("ana")["total"], 1)
        with patch.dict(os.environ, TB_MCP_TOOLS="search_contacts"):
            server.search_contacts("ana")
            with self.assertRaises(policy.PolicyError):
                server.get_contact("pab:vc-1")
        names = {"list_address_books", "search_contacts", "get_contact"}
        self.assertEqual({policy.TOOL_CAPABILITIES[name] for name in names}, {"read"})
        self.assertEqual(policy.TOOLSETS["contacts"], names)
        self.assertFalse(names & policy.TOOLSETS["core"])


if __name__ == "__main__":
    unittest.main()
