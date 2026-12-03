import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import policy, workflow
from service.scenario import load_steps, play


class VoteLedger(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / "ledger.sqlite3",
                               workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        play(self.app, load_steps(Path("fixtures/demo.json"))[:4])

    def issue(self, decision, visitor="editor-a", query="walk cycle", time=120):
        body, _ = self.app.dispatch(policy.ACTION, {
            "key": "main", "decision": decision, "time": time,
            "visitor": visitor, "query": query})
        return body

    def slate(self, decision):
        return self.app.dispatch("inspect-decision", {"decision": decision})[0]["body"]["ranking"]

    def click(self, decision, event, position, team, when, visitor="editor-a"):
        slot = next(row for row in self.slate(decision) if row["position"] == position)
        self.assertEqual(slot["team"], team)
        self.app.dispatch("record-signal", {
            "event": event, "subject": decision, "kind": "preview-click",
            "time": when, "value": position,
            "details": {"id": slot["id"], "visitor": visitor, "team": team}})

    def credit(self, decision):
        return self.app.dispatch("read-preview-credit", {"decision": decision})[0]

    def standings(self):
        body = self.app.dispatch("summarize-preview-experiment",
                                 {"key": "main", "generation": 1})[0]
        return body["votes"], body["leader"]

    def test_first_issue_starts_tied_and_interleaves(self):
        body = self.issue("one")
        self.assertEqual(body["basis"]["mode"], policy.INTERLEAVE)
        self.assertEqual(body["basis"]["votes"], {"editorial": 0, "render-aware": 0})
        self.assertIsNone(body["basis"]["leader"])
        self.assertEqual({row["team"] for row in body["ranking"]}, set(policy.TEAMS))

    def test_earliest_valid_click_is_the_only_vote(self):
        body = self.issue("one")
        editorial = next(row for row in body["ranking"] if row["team"] == "editorial")
        self.click("one", "early", editorial["position"], "editorial", 122)
        render = next(row for row in body["ranking"] if row["team"] == "render-aware")
        self.click("one", "later", render["position"], "render-aware", 130)
        self.assertEqual(self.credit("one")["credited_team"], "editorial")
        self.assertEqual(self.standings(), ({"editorial": 1, "render-aware": 0}, "editorial"))

    def test_late_recorded_earlier_click_takes_over(self):
        body = self.issue("one")
        editorial = next(row for row in body["ranking"] if row["team"] == "editorial")
        render = next(row for row in body["ranking"] if row["team"] == "render-aware")
        self.click("one", "seen-first", editorial["position"], "editorial", 130)
        self.assertEqual(self.credit("one")["selection"], editorial["id"])
        # Recorded afterwards but happened earlier: it becomes the primary vote.
        self.click("one", "arrived-late", render["position"], "render-aware", 124)
        credited = self.credit("one")
        self.assertEqual((credited["receipt"], credited["credited_team"]),
                         ("arrived-late", "render-aware"))
        self.assertEqual(self.standings(), ({"editorial": 0, "render-aware": 1}, "render-aware"))

    def test_same_second_breaks_by_receipt_number(self):
        body = self.issue("one")
        editorial = next(row for row in body["ranking"] if row["team"] == "editorial")
        render = next(row for row in body["ranking"] if row["team"] == "render-aware")
        # Same event second: ordering is by receipt number, not by intake order.
        self.click("one", "zeta-receipt", render["position"], "render-aware", 128)
        self.click("one", "alpha-receipt", editorial["position"], "editorial", 128)
        credited = self.credit("one")
        self.assertEqual(credited["receipt"], "alpha-receipt")
        self.assertEqual(credited["credited_team"], "editorial")

    def test_leading_team_issues_its_ranking_and_ignores_its_clicks(self):
        self.issue("one")
        self.click("one", "vote", 1, "editorial", 122)
        body = self.issue("two")
        self.assertEqual(body["basis"]["mode"], policy.WINNER)
        self.assertEqual(body["basis"]["leader"], "editorial")
        self.assertEqual(body["basis"]["votes"], {"editorial": 1, "render-aware": 0})
        self.assertEqual({row["team"] for row in body["ranking"]}, {"editorial"})

        self.click("two", "winner-tap", 1, "editorial", 123)
        self.assertFalse(self.credit("two")["counted"])
        self.assertIsNone(self.credit("two")["credited_team"])
        self.assertEqual(self.standings(), ({"editorial": 1, "render-aware": 0}, "editorial"))

    def test_tie_between_slates_restores_interleaving(self):
        self.issue("one")
        self.issue("two")
        self.click("one", "ed", 1, "editorial", 122)
        render = next(row for row in self.slate("two") if row["team"] == "render-aware")
        self.click("two", "rd", render["position"], "render-aware", 123)
        self.assertEqual(self.standings(), ({"editorial": 1, "render-aware": 1}, None))
        tied = self.issue("three")
        self.assertEqual(tied["basis"]["votes"], {"editorial": 1, "render-aware": 1})
        self.assertEqual(tied["basis"]["mode"], policy.INTERLEAVE)
        self.assertIsNone(tied["basis"]["leader"])

    def test_backfilled_earlier_vote_withdraws_the_original_and_ends_winner_phase(self):
        self.issue("one")
        self.issue("two")
        self.click("one", "ed", 1, "editorial", 121)
        render = next(row for row in self.slate("two") if row["team"] == "render-aware")
        self.click("two", "ed-later", 1, "editorial", 140)
        self.assertEqual(self.standings(), ({"editorial": 2, "render-aware": 0}, "editorial"))
        winner = self.issue("three")
        self.assertEqual(winner["basis"]["mode"], policy.WINNER)
        # A render-aware click that happened earlier arrives late on slate two; it
        # replaces slate two's editorial vote, withdrawing that original vote.
        self.click("two", "rd-backfill", render["position"], "render-aware", 125)
        self.assertEqual(self.credit("two")["credited_team"], "render-aware")
        self.assertEqual(self.standings(), ({"editorial": 1, "render-aware": 1}, None))
        restored = self.issue("four")
        self.assertEqual(restored["basis"]["votes"], {"editorial": 1, "render-aware": 1})
        self.assertEqual(restored["basis"]["mode"], policy.INTERLEAVE)

    def test_generations_keep_separate_ledgers(self):
        self.issue("one")
        self.click("one", "vote", 1, "editorial", 122)
        steps = load_steps(Path("fixtures/demo.json"))
        rules = steps[1].data
        rules["policy"]["click_window"] = 90
        self.app.dispatch("stage-policy", rules)
        self.app.dispatch("publish-policy", {"key": "main", "revision": 2,
                                             "generation": 1, "reason": "updated rules"})
        fresh = self.issue("two")
        self.assertEqual(fresh["basis"]["generation"], 2)
        self.assertEqual(fresh["basis"]["votes"], {"editorial": 0, "render-aware": 0})
        self.assertEqual(fresh["basis"]["mode"], policy.INTERLEAVE)
        old = self.app.dispatch("summarize-preview-experiment",
                                {"key": "main", "generation": 1})[0]
        self.assertEqual(old["votes"], {"editorial": 1, "render-aware": 0})

    def test_retry_keeps_the_issued_snapshot(self):
        body = self.issue("one")
        self.click("one", "vote", 1, "editorial", 122)
        again = self.issue("one")
        self.assertEqual(again["basis"], body["basis"])
        self.assertFalse(again["inserted"])
        self.click("one", "extra", 1, "editorial", 124)
        stored = self.app.dispatch("inspect-decision", {"decision": "one"})[0]["body"]["basis"]
        self.assertEqual(stored, body["basis"])

    def test_issued_basis_survives_reopening_the_database(self):
        from service.application import Application as Reopened
        body = self.issue("one")
        self.click("one", "vote", 1, "editorial", 122)
        self.issue("two")
        reopened = Reopened(self.app.storage.path, workflow.configure, workflow.ACTIONS,
                            workflow.REPLAY_ACTIONS)
        read_back = reopened.dispatch("read-preview-credit", {"decision": "one"})[0]
        self.assertEqual(read_back["basis"], body["basis"])
        self.assertEqual(read_back["counted"], True)
        winner = reopened.dispatch("inspect-decision", {"decision": "two"})[0]["body"]
        self.assertEqual(winner["basis"]["mode"], policy.WINNER)
