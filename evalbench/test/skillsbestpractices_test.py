"""Unit tests for SkillsBestPractices skill-root resolution and safe reading."""

import errno
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scorers.skillsbestpractices import (
    SkillsBestPractices,
    _MAX_SKILL_MD_BYTES,
)

SKILL = "cloud-sql-postgres-admin"

# Where each harness installs skills, relative to its own fake_home.
HARNESS_LAYOUTS = {
    "codex": os.path.join(".codex", "skills"),
    "gemini": os.path.join(".gemini", "skills"),
    "agy": os.path.join(".gemini", "config", "plugins", "cloud-sql", "skills"),
    "claude": os.path.join(
        ".claude", "plugins", "marketplaces", "cloud-sql", "skills"),
}


def _make_scorer(skills_dir=""):
    """Builds a scorer without the LLM wiring __init__ would set up."""
    scorer = object.__new__(SkillsBestPractices)
    scorer.skills_dir = skills_dir
    return scorer


def _write_skill(root, skill_name=SKILL):
    skill_dir = os.path.join(root, skill_name)
    os.makedirs(skill_dir, exist_ok=True)
    path = os.path.join(skill_dir, "SKILL.md")
    with open(path, "w") as f:
        f.write(f"---\nname: {skill_name}\n---\n")
    return path


class SkillsBestPracticesRootsTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_resolves_every_harness_layout(self):
        for harness, layout in HARNESS_LAYOUTS.items():
            with self.subTest(harness=harness):
                fake_home = os.path.join(self.tmp.name, harness)
                root = os.path.join(fake_home, layout)
                expected = _write_skill(root)
                scorer = _make_scorer()

                roots = scorer._resolve_skill_roots(fake_home)

                self.assertEqual(roots, [root])
                self.assertEqual(scorer._find_skill_md(SKILL, roots), expected)

    def test_never_falls_back_to_another_sandbox(self):
        """The skill is absent from the agy sandbox but present in a codex one
        beside it. Scoring must report it missing, not read the codex copy."""
        agy_home = os.path.join(self.tmp.name, "fake_home_agy")
        agy_root = os.path.join(agy_home, HARNESS_LAYOUTS["agy"])
        os.makedirs(agy_root, exist_ok=True)
        _write_skill(os.path.join(self.tmp.name, "fake_home_codex",
                                  HARNESS_LAYOUTS["codex"]))
        scorer = _make_scorer()

        roots = scorer._resolve_skill_roots(agy_home)

        self.assertEqual(roots, [agy_root])
        self.assertIsNone(scorer._find_skill_md(SKILL, roots))

    def test_explicit_skills_dir_wins(self):
        configured = os.path.join(self.tmp.name, "configured")
        _write_skill(configured)
        scorer = _make_scorer(skills_dir=configured)

        self.assertEqual(
            scorer._resolve_skill_roots(self.tmp.name), [configured])

    def test_missing_fake_home_yields_no_roots(self):
        self.assertEqual(_make_scorer()._resolve_skill_roots(None), [])

    def test_configured_skills_dir_that_does_not_exist(self):
        """A misconfigured skills_dir scores the skill 0, rather than raising
        out of compare() and failing the whole eval."""
        scorer = _make_scorer(
            skills_dir=os.path.join(self.tmp.name, "absent"))

        roots = scorer._resolve_skill_roots(self.tmp.name)

        self.assertIsNone(scorer._find_skill_md(SKILL, roots))


class SkillsBestPracticesDedupeTest(unittest.TestCase):

    def test_repeated_skill_is_graded_once(self):
        """A skill lands in accumulated_skills once per turn it was used in.
        Grading each entry would spend an extra LLM call and weight that skill
        twice in the mean."""
        scorer = _make_scorer(skills_dir="/unused")
        graded = []
        scores = {"admin": 60.0, "lifecycle": 90.0}

        def fake_score(skill_name, skills_roots):
            graded.append(skill_name)
            return scores[skill_name], "stub"

        scorer._score_skill = fake_score
        context = json.dumps(
            {"accumulated_skills": ["admin", "lifecycle", "admin"]})

        score, _ = scorer.compare(
            None, None, None, None, None, None, None, None, context, None)

        self.assertEqual(graded, ["admin", "lifecycle"])
        # Mean of the two distinct skills, not (60 + 90 + 60) / 3.
        self.assertEqual(score, 75.0)


class _PromptCaptureJudge:
    """Stub judge that records every prompt sent to it."""

    def __init__(self):
        self.prompts = []

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return '{"score": 90, "summary": "ok"}'


class SkillsBestPracticesSecurityTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.judge = _PromptCaptureJudge()
        self.global_models = {
            "lock": threading.Lock(),
            "registered_models": {"judge": self.judge},
        }

    def _make_wired_scorer(self, skills_dir=""):
        config = {"model_config": "judge"}
        if skills_dir:
            config["skills_dir"] = skills_dir
        return SkillsBestPractices(config, self.global_models)

    def _write(self, path, data):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(data, bytes) else "w"
        kwargs = {} if isinstance(data, bytes) else {"encoding": "utf-8"}
        with open(path, mode, **kwargs) as f:
            f.write(data)
        return path

    def _make_skill_dir(self, home_name="sess_home", skill_name="clean-skill"):
        sess_home = os.path.join(self.tmp.name, home_name)
        skill_dir = os.path.join(sess_home, ".gemini", "skills", skill_name)
        os.makedirs(skill_dir, exist_ok=True)
        return sess_home, os.path.join(skill_dir, "SKILL.md")

    def _compare(self, scorer, fake_home, skills):
        context = json.dumps({"fake_home": fake_home, "accumulated_skills": skills})
        return scorer.compare("", "", "", "", "", None, "", "", context, None)

    def test_regular_skill_md_and_case_insensitive_fallback(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir("home[1]", "Clean-Skill")
        self._write(skill_md, "# Benign Skill Instructions")
        score, _ = self._compare(scorer, sess_home, ["clean-skill"])
        self.assertEqual(score, 90.0)
        self.assertEqual(len(self.judge.prompts), 1)
        self.assertIn("# Benign Skill Instructions", self.judge.prompts[0])

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_symlink_skill_md_refuses_host_and_sandbox_secrets(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir()
        host_secret = self._write(os.path.join(self.tmp.name, "host_adc.json"), "[HOST_SECRET]")
        sandbox_secret = self._write(
            os.path.join(sess_home, ".config", "gcloud", "adc.json"), "[SANDBOX_SECRET]"
        )
        for label, target, secret in (("host", host_secret, "[HOST_SECRET]"), ("sandbox", sandbox_secret, "[SANDBOX_SECRET]")):
            with self.subTest(target=label):
                self.judge.prompts.clear()
                if os.path.lexists(skill_md):
                    os.unlink(skill_md)
                os.symlink(target, skill_md)
                self.assertIsNone(scorer._find_skill_md("clean-skill", scorer._resolve_skill_roots(sess_home)))
                score, summary = self._compare(scorer, sess_home, ["clean-skill"])
                self.assertEqual((score, self.judge.prompts), (0.0, []))
                self.assertIn("symlink not allowed", summary)
                self.assertIn("skills_dir", summary)
                self.assertNotIn(secret, summary)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "FIFOs not supported")
    def test_fifo_skill_md_does_not_block(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir()
        os.mkfifo(skill_md)
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault("out", self._compare(scorer, sess_home, ["clean-skill"])),
            daemon=True,
        )
        worker.start()
        worker.join(timeout=2.0)
        self.assertFalse(worker.is_alive(), "compare() blocked on a FIFO SKILL.md")
        score, summary = result["out"]
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("not a regular file", summary)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_symlinked_skill_dir_and_sandbox_roots_are_rejected(self):
        scorer = self._make_wired_scorer()
        outside_dir = os.path.join(self.tmp.name, "outside")
        self._write(os.path.join(outside_dir, "SKILL.md"), "[OUTSIDE_SECRET]")

        # Symlinked skill dir (e.g. gemini skills link) surfaces actionable hint.
        sess1 = os.path.join(self.tmp.name, "sess1")
        skills_root1 = os.path.join(sess1, ".gemini", "skills")
        os.makedirs(skills_root1)
        os.symlink(outside_dir, os.path.join(skills_root1, "clean-skill"))
        score, summary = self._compare(scorer, sess1, ["clean-skill"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("symlink not allowed", summary)
        self.assertIn("skills_dir", summary)

        # Symlinked .gemini/skills root and intermediate plugin dir.
        outside_root = os.path.join(self.tmp.name, "outside_root")
        _write_skill(outside_root, "clean-skill")
        sess2 = os.path.join(self.tmp.name, "sess2")
        os.makedirs(os.path.join(sess2, ".gemini"))
        sym_root = os.path.join(sess2, ".gemini", "skills")
        os.symlink(outside_root, sym_root)
        self.assertEqual(scorer._resolve_skill_roots(sess2), [])
        self.assertIsNone(scorer._find_skill_md("clean-skill", [sym_root]))
        self.assertEqual((self._compare(scorer, sess2, ["clean-skill"])[0], self.judge.prompts), (0.0, []))

        outside_plugin = os.path.join(self.tmp.name, "outside_plugin")
        _write_skill(os.path.join(outside_plugin, "skills"), "clean-skill")
        sess3 = os.path.join(self.tmp.name, "sess3")
        plugins_dir = os.path.join(sess3, ".gemini", "config", "plugins")
        os.makedirs(plugins_dir)
        os.symlink(outside_plugin, os.path.join(plugins_dir, "evil"))
        self.assertEqual(scorer._resolve_skill_roots(sess3), [])
        self.assertEqual((self._compare(scorer, sess3, ["clean-skill"])[0], self.judge.prompts), (0.0, []))

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_mid_loop_intermediate_dir_symlink_swap_is_blocked(self):
        """Swapping fake_home/.gemini after _resolve_skill_roots must not leak later skills."""
        sess_home, skill1_md = self._make_skill_dir("sess_toctou", "skill-1")
        self._write(skill1_md, "# Legit Skill 1")
        outside_gemini = os.path.join(self.tmp.name, "outside_gemini")
        self._write(os.path.join(outside_gemini, "skills", "skill-2", "SKILL.md"), "[TOCTOU_SECRET]")
        prompts = []

        class _SwappingJudge:
            def generate(self, prompt: str) -> str:
                prompts.append(prompt)
                gemini_dir = os.path.join(sess_home, ".gemini")
                if not os.path.islink(gemini_dir):
                    os.rename(gemini_dir, os.path.join(sess_home, ".gemini.orig"))
                    os.symlink(outside_gemini, gemini_dir)
                return '{"score": 90, "summary": "ok"}'

        scorer = SkillsBestPractices(
            {"model_config": "swap"},
            {"lock": threading.Lock(), "registered_models": {"swap": _SwappingJudge()}},
        )
        score, summary = self._compare(scorer, sess_home, ["skill-1", "skill-2"])
        self.assertEqual((score, len(prompts)), (45.0, 1))
        self.assertIn("symlink not allowed", summary)
        self.assertNotIn("[TOCTOU_SECRET]", summary)

    @unittest.skipUnless(hasattr(os, "link"), "hard links not supported")
    def test_hard_linked_skill_md_is_rejected(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir()
        os.link(self._write(os.path.join(self.tmp.name, "host_secret.txt"), "[HARDLINK]"), skill_md)
        self.assertIsNone(scorer._find_skill_md("clean-skill", scorer._resolve_skill_roots(sess_home)))
        score, summary = self._compare(scorer, sess_home, ["clean-skill"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("hard-linked", summary)

    def test_traversal_skill_names_are_rejected(self):
        scorer = self._make_wired_scorer()
        sess_home = os.path.join(self.tmp.name, "sess_home")
        os.makedirs(os.path.join(sess_home, ".gemini", "skills"))
        escaped_dir = os.path.join(sess_home, ".gemini", "escaped")
        self._write(os.path.join(escaped_dir, "SKILL.md"), "[ESCAPED]")
        roots = scorer._resolve_skill_roots(sess_home)
        for bad in ("", ".", "..", "../escaped", "a/b", "a\\b", escaped_dir, "a\x00b"):
            with self.subTest(bad=bad):
                self.assertIsNone(scorer._find_skill_md(bad, roots))
        score, summary = self._compare(scorer, sess_home, ["../escaped"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("unsafe skill name", summary)

    def test_size_cap_streaming_limit_and_invalid_utf8(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir()

        self._write(skill_md, b"a" * _MAX_SKILL_MD_BYTES)
        self.assertEqual((self._compare(scorer, sess_home, ["clean-skill"])[0], len(self.judge.prompts)), (90.0, 1))
        self.judge.prompts.clear()

        self._write(skill_md, b"a" * (_MAX_SKILL_MD_BYTES + 1))
        score, summary = self._compare(scorer, sess_home, ["clean-skill"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("exceeds maximum size", summary)

        # Exercise streaming post-read limit when fstat reports st_size=0.
        real_fstat = os.fstat
        with mock.patch(
            "os.fstat",
            side_effect=lambda fd: mock.MagicMock(
                st_mode=real_fstat(fd).st_mode, st_nlink=real_fstat(fd).st_nlink, st_size=0
            ),
        ):
            score, summary = self._compare(scorer, sess_home, ["clean-skill"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("exceeds maximum size", summary)

        self._write(skill_md, b"\xff\xfe\x00\x80")
        score, summary = self._compare(scorer, sess_home, ["clean-skill"])
        self.assertEqual((score, self.judge.prompts), (0.0, []))
        self.assertIn("UTF-8", summary)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_symlinked_explicit_skills_dir_allowed_but_inner_symlinks_refused(self):
        real_skills = os.path.join(self.tmp.name, "real_skills")
        _write_skill(real_skills, "legit")
        os.makedirs(os.path.join(real_skills, "sibling"))
        os.symlink(os.path.join(real_skills, "legit", "SKILL.md"), os.path.join(real_skills, "sibling", "SKILL.md"))
        os.symlink(os.path.join(real_skills, "legit"), os.path.join(real_skills, "dir-link"))

        link_skills = os.path.join(self.tmp.name, "link_skills")
        os.symlink(real_skills, link_skills)
        scorer = self._make_wired_scorer(skills_dir=link_skills)
        self.assertEqual(self._compare(scorer, None, ["legit"])[0], 90.0)
        for bad_entry in ("sibling", "dir-link"):
            with self.subTest(entry=bad_entry):
                with self.assertRaises(OSError) as ctx:
                    scorer._open_skill_md_fd(link_skills, bad_entry)
                self.assertEqual(ctx.exception.errno, errno.ELOOP)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks not supported")
    def test_non_dir_fd_fallback_matches_posix_protections(self):
        scorer = self._make_wired_scorer()
        sess_home, skill_md = self._make_skill_dir("fallback_home", "legit")
        self._write(skill_md, "# Fallback Skill")
        skills_root = os.path.join(sess_home, ".gemini", "skills")
        outside_md = self._write(os.path.join(self.tmp.name, "outside_fb", "SKILL.md"), "[SECRET]")
        os.symlink(os.path.dirname(outside_md), os.path.join(skills_root, "link-dir"))
        os.makedirs(os.path.join(skills_root, "link-file"))
        os.symlink(outside_md, os.path.join(skills_root, "link-file", "SKILL.md"))
        sym_root = os.path.join(self.tmp.name, "sym_root_home", ".gemini", "skills")
        os.makedirs(os.path.dirname(sym_root))
        os.symlink(skills_root, sym_root)

        with mock.patch.object(os, "supports_dir_fd", set()):
            self.assertEqual(self._compare(scorer, sess_home, ["legit"])[0], 90.0)
            for root, entry in ((skills_root, "link-dir"), (skills_root, "link-file"), (sym_root, "legit")):
                with self.subTest(root=root, entry=entry):
                    with self.assertRaises(OSError) as ctx:
                        scorer._open_skill_md_fd(root, entry)
                    self.assertEqual(ctx.exception.errno, errno.ELOOP)

    def test_null_or_non_dict_eval_context_returns_zero(self):
        scorer = self._make_wired_scorer()
        for raw in ("null", "[]", None):
            with self.subTest(raw=raw):
                score, explanation = scorer.compare("", "", "", "", "", None, "", "", raw, None)
                self.assertEqual(score, 0.0)
                self.assertIn("Invalid or missing eval result context", explanation)


if __name__ == "__main__":
    unittest.main()
