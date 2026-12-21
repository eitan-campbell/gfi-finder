"""Offline tests: no network needed. Run with `python -m unittest discover tests`."""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import gfi_finder as g  # noqa: E402

NOW = g.now_utc()


def ts(days_ago):
    return (NOW - dt.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def user(login, kind="User"):
    return {"login": login, "type": kind}


class FakeGitHub:
    def __init__(self, pulls, issues):
        self.pulls, self.issues = pulls, issues

    def get(self, path, params=None):
        if path.endswith("/pulls"):
            return self.pulls
        if path.endswith("/issues"):
            return self.issues
        if "/pulls/" in path:
            return {"additions": 3, "deletions": 1} if path.endswith("/1") else {"additions": 80, "deletions": 9}
        return None


class RepoSignals(unittest.TestCase):
    def setUp(self):
        pulls = [
            {"number": 1, "user": user("alice"), "author_association": "FIRST_TIME_CONTRIBUTOR",
             "created_at": ts(12), "merged_at": ts(10)},
            {"number": 2, "user": user("dependabot[bot]", "Bot"), "author_association": "NONE",
             "created_at": ts(5), "merged_at": ts(5)},
            {"number": 3, "user": user("o"), "author_association": "CONTRIBUTOR",  # owner, mislabeled
             "created_at": ts(30), "merged_at": ts(29)},
            {"number": 4, "user": user("bob"), "author_association": "CONTRIBUTOR",
             "created_at": ts(60), "merged_at": ts(50)},
            {"number": 5, "user": user("carol"), "author_association": "NONE",  # outside window
             "created_at": ts(400), "merged_at": ts(300)},
            {"number": 6, "user": user("dave"), "author_association": "NONE",  # closed, not merged
             "created_at": ts(20), "merged_at": None},
        ]
        issues = [
            {"user": user("x"), "author_association": "NONE", "created_at": ts(3)},
            {"user": user("y"), "author_association": "NONE", "created_at": ts(40)},
            {"user": user("y"), "author_association": "NONE", "created_at": ts(41)},
            {"user": user("o"), "author_association": "OWNER", "created_at": ts(2)},
            {"user": user("z"), "author_association": "NONE", "created_at": ts(9), "pull_request": {}},
        ]
        info = g.base_info({"full_name": "o/r", "stargazers_count": 50, "forks_count": 9,
                            "created_at": ts(900), "pushed_at": ts(1)})
        self.r = g.enrich_rest(FakeGitHub(pulls, issues), info, NOW - dt.timedelta(days=182), deep=True)

    def test_counts(self):
        self.assertEqual(self.r["merged_prs"], 4)          # bots counted, old + unmerged not
        self.assertEqual(self.r["merged_human_prs"], 3)    # dependabot excluded
        self.assertEqual(self.r["external_authors"], 2)    # alice + bob; owner excluded
        self.assertEqual(self.r["first_timer_merged"], 1)
        self.assertEqual(self.r["unique_reporters"], 2)    # x, y; owner and PRs excluded
        self.assertEqual(self.r["small_merged"], 1)

    def test_core_committer_not_outside(self):
        prs = [{"number": i, "user": user("core"), "author_association": "CONTRIBUTOR",
                "created_at": ts(5), "merged_at": ts(4)} for i in range(5)]
        prs.append({"number": 9, "user": user("stranger"), "author_association": "NONE",
                    "created_at": ts(5), "merged_at": ts(4)})
        stats = g.pr_stats(prs, len(prs), "someorg")
        self.assertEqual(stats["external_names"], ["stranger"])


class IssueScoring(unittest.TestCase):
    def test_one_liner_beats_big_task(self):
        easy, _ = g.issue_score({
            "title": "Typo in README: 'recieve' should be 'receive'", "body": "See docs/usage.md:42",
            "labels": [{"name": "good first issue"}], "comments": 0, "created_at": ts(5), "user": user("x")})
        hard, _ = g.issue_score({
            "title": "Refactor plugin architecture to support async",
            "body": "- [ ] a\n- [ ] b\n- [ ] c\n- [ ] d\n" + "x" * 5000,
            "labels": [{"name": "enhancement"}], "comments": 9, "created_at": ts(700), "user": user("x")})
        self.assertGreater(easy, 80)
        self.assertLess(hard, 20)

    def test_claim_detection(self):
        self.assertTrue(g.CLAIM_RE.search("Hi! Can I work on this?"))
        self.assertTrue(g.CLAIM_RE.search("I've opened a PR for this"))
        self.assertFalse(g.CLAIM_RE.search("This also happens on Windows."))


if __name__ == "__main__":
    unittest.main()
