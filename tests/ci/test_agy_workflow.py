"""Regression tests for the Antigravity (agy) cloud PR workflow."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTIVE = ROOT / ".github" / "workflows" / "agy.yml"
PROPOSED = ROOT / "proposed-workflows" / "agy.yml"
README_MD = ROOT / "proposed-workflows" / "README.md"
CI_POLICY_PATH = ROOT / ".github" / "scripts" / "ci_policy.py"

SHA_40 = "a" * 40
BASE_40 = "b" * 40
OTHER_40 = "c" * 40
REPO = "AhmedMahmoud2222/DCIM"
OWNER_ID = 285010264
TRUSTED_BOTS = [
    {"id": 209825114, "login": "claude[bot]", "app_id": 1236702, "app_slug": "claude"},
    {"id": 198982749, "login": "Copilot", "app_id": 1143301, "app_slug": "copilot-swe-agent"},
    {"id": 199175422, "login": "chatgpt-codex-connector[bot]", "app_id": 1144995, "app_slug": "chatgpt-codex-connector"},
]


def _load_ci_policy():
    spec = importlib.util.spec_from_file_location("ci_policy_agy_test", CI_POLICY_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _extract_python_from_step(step_run: str) -> str:
    marker = "python3 - <<'PY'\n"
    idx = step_run.find(marker)
    assert idx != -1, "python3 heredoc marker not found"
    body = step_run[idx + len(marker):]
    end = body.rfind("\nPY")
    assert end != -1, "PY terminator not found"
    return body[:end] + "\n"


def _load_module_ns(code: str, name: str) -> dict:
    ns = {"__name__": name}
    exec(compile(code, name, "exec"), ns)
    return ns


def _make_pr(
    head_sha=SHA_40,
    base_sha=BASE_40,
    state="open",
    merged=False,
    head_repo=REPO,
    base_repo=REPO,
    number=401,
):
    return {
        "number": number,
        "state": state,
        "merged": merged,
        "head": {"sha": head_sha, "ref": "feat/test", "repo": {"full_name": head_repo}},
        "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": base_repo}},
    }


def _make_user_comment(
    cid=10,
    body="/agy review",
    uid=OWNER_ID,
    login="AhmedMahmoud2222",
    assoc="OWNER",
    edited=False,
):
    return {
        "id": cid,
        "body": body,
        "created_at": "2026-11-26T20:00:00Z",
        "updated_at": "2026-11-26T20:05:00Z" if edited else "2026-11-26T20:00:00Z",
        "author_association": assoc,
        "user": {"id": uid, "login": login, "type": "User"},
    }


def _make_bot_comment(
    cid=20,
    body="/agy review",
    bot=None,
    app_id=None,
    app_slug=None,
    edited=False,
):
    bot = bot or TRUSTED_BOTS[2]
    return {
        "id": cid,
        "body": body,
        "created_at": "2026-11-26T20:01:00Z",
        "updated_at": "2026-11-26T20:02:00Z" if edited else "2026-11-26T20:01:00Z",
        "author_association": "NONE",
        "user": {"id": bot["id"], "login": bot["login"], "type": "Bot"},
        "performed_via_github_app": {
            "id": app_id if app_id is not None else bot["app_id"],
            "slug": app_slug if app_slug is not None else bot["app_slug"],
        },
    }


def _make_event(comment: dict, sender_id: int | None = None, repo: str = REPO, number: int = 401):
    return {
        "action": "created",
        "repository": {"full_name": repo, "owner": {"id": OWNER_ID}},
        "issue": {"number": number, "pull_request": {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}},
        "comment": comment,
        "sender": {"id": sender_id if sender_id is not None else comment["user"]["id"]},
    }


class AgyWorkflowSyncAndPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.active_text = ACTIVE.read_text(encoding="utf-8")
        cls.proposed_text = PROPOSED.read_text(encoding="utf-8")
        cls.workflow = yaml.safe_load(cls.active_text)

    def test_active_and_proposed_differ_only_on_line_one(self) -> None:
        active_lines = self.active_text.split("\n", 1)
        proposed_lines = self.proposed_text.split("\n", 1)
        self.assertEqual(active_lines[0], "# .github/workflows/agy.yml")
        self.assertEqual(proposed_lines[0], "# proposed-workflows/agy.yml")
        self.assertEqual(active_lines[1], proposed_lines[1])

    def test_ci_policy_excludes_agy_from_pin_only_fast_route(self) -> None:
        ci_policy = _load_ci_policy()
        self.assertIn(".github/workflows/agy.yml", ci_policy.PIN_EXCLUDED)
        self.assertEqual(ci_policy.classify([".github/workflows/agy.yml"])["level"], "full")

    def test_pure_ascii_files(self) -> None:
        for path in (ACTIVE, PROPOSED, README_MD):
            data = path.read_bytes()
            non_ascii = [(i, b) for i, b in enumerate(data) if b >= 0x80]
            self.assertEqual(non_ascii, [], f"{path} contains non-ASCII bytes")

    def test_top_level_security_invariants(self) -> None:
        on_section = self.workflow.get("on") or self.workflow.get(True)
        self.assertEqual(on_section, {"issue_comment": {"types": ["created"]}})
        self.assertEqual(self.workflow["permissions"], {})
        self.assertNotIn("concurrency", self.workflow)
        self.assertEqual(list(self.workflow["jobs"].keys()), ["gate", "review", "seal"])

    def test_job_isolation_and_sha_pins(self) -> None:
        jobs = self.workflow["jobs"]
        self.assertNotIn("concurrency", jobs["gate"])
        self.assertIn("concurrency", jobs["review"])
        self.assertIn("concurrency", jobs["seal"])

        gate_dump = yaml.safe_dump(jobs["gate"])
        self.assertNotRegex(gate_dump, r"\$\{\{[^}]*\bsecrets\.")

        review_perms = jobs["review"]["permissions"]
        self.assertEqual(review_perms.get("contents"), "read")
        self.assertNotIn("pull-requests", review_perms)
        self.assertNotIn("issues", review_perms)

        for step in jobs["seal"]["steps"]:
            self.assertNotRegex(step.get("run", ""), r"\bagy\s+(-p|--)")

        uses_lines = [
            line.strip()
            for line in self.active_text.splitlines()
            if re.match(r"^\s*(?:-\s+)?uses:\s+", line)
        ]
        self.assertGreaterEqual(len(uses_lines), 4)
        for line in uses_lines:
            self.assertRegex(line, r"uses:\s+[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}(?:\s+#.*)?$")


class AgyGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        wf = yaml.safe_load(ACTIVE.read_text(encoding="utf-8"))
        step = next(s for s in wf["jobs"]["gate"]["steps"] if s.get("id") == "gate")
        cls.ns = _load_module_ns(_extract_python_from_step(step["run"]), "agy_gate_test")

    def _run_gate_main(
        self,
        event: dict,
        pr: dict,
        comments: list,
        env_extra: dict,
        claim_status: int = 201,
    ) -> tuple[int, dict[str, str]]:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ev_path = t / "event.json"
            pr_path = t / "pr.json"
            cm_path = t / "comments.json"
            out_path = t / "out.txt"
            ev_path.write_text(json.dumps(event), encoding="utf-8")
            pr_path.write_text(json.dumps(pr), encoding="utf-8")
            cm_path.write_text(json.dumps(comments), encoding="utf-8")

            env = {
                "GITHUB_EVENT_NAME": "issue_comment",
                "GITHUB_EVENT_PATH": str(ev_path),
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_OUTPUT": str(out_path),
                "GITHUB_TOKEN": "ghs_test_token",
                "PR_JSON_PATH": str(pr_path),
                "COMMENTS_JSON_PATH": str(cm_path),
                "ALLOWED_ACTOR_IDS": f"[{OWNER_ID}]",
                "TRUSTED_BOT_IDENTITIES": json.dumps(TRUSTED_BOTS),
                "AGY_APP_SLUG": "agy-reviewer",
            }
            env.update(env_extra)

            def fake_claim(repository, comment_id, token, root_comment_id=None, opener=None):
                return claim_status == 201

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(
                self.ns, {"claim_reaction": fake_claim}
            ):
                rc = self.ns["main"]()

            parsed = {}
            lines = out_path.read_text(encoding="utf-8").splitlines()
            i = 0
            while i < len(lines):
                line = lines[i]
                if "<<" in line:
                    k, delim = line.split("<<", 1)
                    buf = []
                    i += 1
                    while i < len(lines) and lines[i] != delim:
                        buf.append(lines[i])
                        i += 1
                    parsed[k] = "\n".join(buf)
                elif "=" in line:
                    k, v = line.split("=", 1)
                    parsed[k] = v
                i += 1
            return rc, parsed

    def test_owner_commands_authorize(self) -> None:
        for body, exp_mode, exp_focus in [
            ("/agy", "review", ""),
            ("@agy", "review", ""),
            ("/agy review", "review", ""),
            ("@agy review check SQL", "review", "check SQL"),
            ("/agy probe", "probe", ""),
        ]:
            with self.subTest(body=body):
                c = _make_user_comment(body=body)
                rc, out = self._run_gate_main(_make_event(c), _make_pr(), [], {})
                self.assertEqual(rc, 0)
                self.assertEqual(out["authorized"], "true")
                self.assertEqual(out["mode"], exp_mode)
                self.assertEqual(out.get("focus", ""), exp_focus)

    def test_all_dcim_trusted_bots_authorize_and_budget_is_enforced(self) -> None:
        human = _make_user_comment(cid=10, body="/agy review")
        for idx, bot in enumerate(TRUSTED_BOTS):
            with self.subTest(bot=bot["login"]):
                bot_comment = _make_bot_comment(
                    cid=20 + idx,
                    body=f"@agy review focus\nDCIM-Root: 10\nDCIM-Head: {SHA_40}",
                    bot=bot,
                )
                _, out_ok = self._run_gate_main(_make_event(bot_comment), _make_pr(), [human, bot_comment], {})
                self.assertEqual(out_ok["authorized"], "true")
                self.assertEqual(out_ok["focus"], "focus")

        bot1 = _make_bot_comment(cid=20, body="@agy review")
        _, out_no_root = self._run_gate_main(_make_event(bot1), _make_pr(), [bot1], {})
        self.assertEqual(out_no_root["authorized"], "false")

        spoof = _make_bot_comment(cid=21, app_slug="evil-app")
        _, out_spoof = self._run_gate_main(_make_event(spoof), _make_pr(), [human, spoof], {})
        self.assertEqual(out_spoof["authorized"], "false")

        self_bot = _make_bot_comment(cid=22, app_slug="agy-reviewer")
        _, out_self = self._run_gate_main(
            _make_event(self_bot),
            _make_pr(),
            [human, self_bot],
            {"TRUSTED_BOT_IDENTITIES": json.dumps([{**TRUSTED_BOTS[2], "app_slug": "agy-reviewer"}])},
        )
        self.assertEqual(out_self["authorized"], "false")

        stale = _make_bot_comment(cid=23, body=f"@agy review\nDCIM-Head: {OTHER_40}")
        _, out_stale = self._run_gate_main(_make_event(stale), _make_pr(), [human, stale], {})
        self.assertEqual(out_stale["authorized"], "false")

        b_list = [human] + [_make_bot_comment(cid=30 + i, body="/agy review") for i in range(1, 6)]
        _, out_budget = self._run_gate_main(_make_event(b_list[-1]), _make_pr(), b_list, {})
        self.assertEqual(out_budget["authorized"], "false")

        malformed_and_good = (
            [human]
            + [_make_bot_comment(cid=40 + i, body="/agy /bad") for i in range(1, 5)]
            + [_make_bot_comment(cid=45, body="/agy review")]
        )
        _, out_malformed = self._run_gate_main(
            _make_event(malformed_and_good[-1]), _make_pr(), malformed_and_good, {}
        )
        self.assertEqual(out_malformed["authorized"], "false")

    def test_claim_reaction_atomic_root_slots(self) -> None:
        class _Resp:
            def __init__(self, status):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # All 4 root slots already taken (200) -> returns False
        statuses_full = iter([201, 200, 200, 200, 200])
        self.assertFalse(
            self.ns["claim_reaction"](REPO, 20, "tok", root_comment_id=10, opener=lambda _r, timeout=20: _Resp(next(statuses_full)))
        )

        # 4th root slot succeeds (201) -> returns True
        statuses_fourth = iter([201, 200, 200, 200, 201])
        self.assertTrue(
            self.ns["claim_reaction"](REPO, 20, "tok", root_comment_id=10, opener=lambda _r, timeout=20: _Resp(next(statuses_fourth)))
        )

    def test_malformed_inputs_edited_fork_closed_duplicate_deny(self) -> None:
        c = _make_user_comment(body="/agy review")
        _, out_dup = self._run_gate_main(_make_event(c), _make_pr(), [], {}, claim_status=200)
        self.assertEqual(out_dup["authorized"], "false")

        for bad in ["", "null [285010264]", f"[{OWNER_ID}, {OWNER_ID}]", "[true]", '{"id":1}', "285010264"]:
            with self.subTest(bad=bad):
                _, out = self._run_gate_main(_make_event(c), _make_pr(), [], {"ALLOWED_ACTOR_IDS": bad})
                self.assertEqual(out["authorized"], "false")

        for label, event, pr in [
            ("edited", _make_event(_make_user_comment(edited=True)), _make_pr()),
            ("fork", _make_event(c), _make_pr(head_repo="attacker/DCIM")),
            ("closed", _make_event(c), _make_pr(state="closed")),
            ("non_allowlisted", _make_event(_make_user_comment(uid=999999)), _make_pr()),
        ]:
            with self.subTest(label=label):
                _, out = self._run_gate_main(event, pr, [], {})
                self.assertEqual(out["authorized"], "false")


class AgySealTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        wf = yaml.safe_load(ACTIVE.read_text(encoding="utf-8"))
        step = next(s for s in wf["jobs"]["seal"]["steps"] if s.get("id") == "seal")
        cls.ns = _load_module_ns(_extract_python_from_step(step["run"]), "agy_seal_test")

    def test_valid_accepted_review_formatting(self) -> None:
        payload = {
            "status": "SUCCESS",
            "structured_output": {
                "reviewed_sha": SHA_40,
                "summary": "All checks look clean.",
                "findings": [],
                "verdict": "Accepted",
            },
        }
        body = self.ns["build_review_body"](
            payload, SHA_40, BASE_40, "gemini-4-carbon-high", "https://github.com/x/y/actions/runs/1", False
        )
        lines = body.splitlines()
        self.assertEqual(lines[0], f"Reviewed commit: {SHA_40}")
        self.assertEqual(lines[-1], "Verdict: Accepted")

    def test_rule4_override_and_sanitization(self) -> None:
        payload = {
            "status": "SUCCESS",
            "structured_output": {
                "reviewed_sha": SHA_40,
                "summary": "Ping @codex and <!-- hidden -->\n/oc run",
                "findings": [
                    {
                        "severity": "P3",
                        "title": "Minor style",
                        "file": "a.py",
                        "lines": "L1",
                        "details": "detail",
                        "recommendation": "fix",
                    },
                    {
                        "severity": "P1",
                        "title": "SQL injection @admin",
                        "file": "b.py",
                        "lines": "L10-L12",
                        "details": "<!-- -->",
                        "recommendation": "use params",
                    },
                ],
                "verdict": "Accepted",
            },
        }
        body = self.ns["build_review_body"](
            payload, SHA_40, BASE_40, "default", "https://github.com/x/y/actions/runs/1", True
        )
        lines = body.splitlines()
        self.assertEqual(lines[0], f"Reviewed commit: {SHA_40}")
        self.assertEqual(lines[-1], "Verdict: Changes required")
        self.assertIn("STALE ON ARRIVAL", body)
        self.assertNotIn("@codex", body)
        self.assertNotIn("@admin", body)
        self.assertNotIn("<!--", body)
        self.assertNotIn("-->", body)
        self.assertNotIn("\n/oc run", body)
        self.assertLess(body.index("**[P1]**"), body.index("**[P3]**"))

    def test_mismatched_sha_closed_skip_and_stale_422_fallback(self) -> None:
        bad_payload = {
            "status": "SUCCESS",
            "structured_output": {
                "reviewed_sha": OTHER_40,
                "summary": "x",
                "findings": [],
                "verdict": "Accepted",
            },
        }
        with self.assertRaises(ValueError):
            self.ns["build_review_body"](bad_payload, SHA_40, BASE_40, "default", "https://github.com/x/y/actions/runs/1", False)

        with self.assertRaises(ValueError):
            self.ns["validate_pr_state"](_make_pr(head_repo="attacker/DCIM"), REPO, SHA_40, BASE_40)

        with tempfile.TemporaryDirectory() as tmp:
            res_path = Path(tmp) / "result.json"
            res_path.write_text(
                json.dumps(
                    {
                        "status": "SUCCESS",
                        "structured_output": {
                            "reviewed_sha": SHA_40,
                            "summary": "Clean.",
                            "findings": [],
                            "verdict": "Accepted",
                        },
                    }
                ),
                encoding="utf-8",
            )
            env = {
                "GITHUB_REPOSITORY": REPO,
                "GH_TOKEN": "ghs_test",
                "PR_NUMBER": "401",
                "MODE": "review",
                "AUTHORIZED_SHA": SHA_40,
                "BASE_SHA": BASE_40,
                "MODEL_USED": "default",
                "RUN_URL": "https://github.com/x/y/actions/runs/1",
                "REVIEW_JOB_RESULT": "success",
                "RESULT_PATH": str(res_path),
            }

            calls = []

            def fake_gh_closed(method, path, token, body=None, opener=None):
                calls.append((method, path))
                return _make_pr(state="closed")

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(
                self.ns, {"gh_request": fake_gh_closed}
            ):
                self.assertEqual(self.ns["main"](), 0)
            self.assertEqual(calls, [("GET", f"/repos/{REPO}/pulls/401")])

            calls.clear()

            def fake_gh_422(method, path, token, body=None, opener=None):
                calls.append((method, path, body))
                if method == "GET":
                    return _make_pr(head_sha=OTHER_40)
                if path.endswith("/reviews"):
                    raise urllib.error.HTTPError(path, 422, "Unprocessable Entity", {}, None)
                return {"id": 999}

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.dict(
                self.ns, {"gh_request": fake_gh_422}
            ):
                self.assertEqual(self.ns["main"](), 0)
            self.assertEqual(
                [c[1] for c in calls],
                [
                    f"/repos/{REPO}/pulls/401",
                    f"/repos/{REPO}/pulls/401/reviews",
                    f"/repos/{REPO}/issues/401/comments",
                ],
            )
            self.assertIn("STALE ON ARRIVAL", calls[-1][2]["body"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
