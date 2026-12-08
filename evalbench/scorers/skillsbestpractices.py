"""
SkillsBestPractices

LLM-based scorer that evaluates SKILL.md quality against best practices:
name compliance, description quality, body completeness, no TODOs,
and progressive disclosure design.
"""
from typing import Tuple, Any
import errno
import glob
import json
import logging
import os
import re
import stat
from scorers import comparator
from generators.models import get_generator
from .prompt.skillsbestpractices import SKILLS_BEST_PRACTICES_PROMPT

# Skill roots relative to a generator's fake_home, one entry per layout a
# generator installs into. The globs cover the harnesses that keep one
# directory per plugin or marketplace.
_SKILL_ROOT_PATTERNS = (
    os.path.join(".codex", "skills"),
    os.path.join(".gemini", "skills"),
    os.path.join(".gemini", "config", "plugins", "*", "skills"),
    os.path.join(".claude", "plugins", "marketplaces", "*", "skills"),
)

# Cap SKILL.md reads so a prompt-injected agent cannot force oversized files
# into memory or the LLM judge prompt. Normal SKILL.md files are a few KiB.
_MAX_SKILL_MD_BYTES = 256 * 1024

_SYMLINK_SANDBOX_HINT = (
    "symlink not allowed inside sandbox (set "
    "scorers.skills_best_practices.skills_dir or copy/install the skill instead)"
)


class SkillsBestPractices(comparator.Comparator):
    """
    Evaluates the SKILL.md file for each activated skill against best practices.

    Configuration (under scorers.skills_best_practices in run YAML):
      model_config: path/to/model.yaml   (required)
      skills_dir: /path/to/skills/dir    (optional; falls back to sandbox paths)

    The scorer iterates over all activated skills (from accumulated_skills),
    reads each skill's SKILL.md from skills_dir/<skill_name>/SKILL.md,
    and scores it. The final score is the mean across all evaluated skills.
    """

    def __init__(self, config: dict, global_models):
        self.name = "skills_best_practices"
        model_config = config.get("model_config") or ""
        if not model_config:
            raise ValueError("model_config is required for SkillsBestPractices")
        self.model = get_generator(global_models, model_config)

        # Resolve where skill SKILL.md files live. Prefer an explicit
        # `skills_dir` in the scorer config; otherwise fall back to the
        # sandbox paths used by the agent generators dynamically during comparison.
        self.skills_dir = config.get("skills_dir") or ""

    @staticmethod
    def _is_safe_skill_name(skill_name: Any) -> bool:
        """Returns True if skill_name is a single path component without traversal."""
        if not isinstance(skill_name, str) or not skill_name or skill_name in (".", ".."):
            return False
        bad = {"\x00", "/", "\\", os.sep} | ({os.altsep} if os.altsep else set())
        return not any(ch in skill_name for ch in bad)

    @staticmethod
    def _is_contained(real_base: str, real_target: str) -> bool:
        if real_target == real_base:
            return False
        try:
            return os.path.commonpath([real_base, real_target]) == real_base
        except ValueError:
            return False

    @staticmethod
    def _split_sandbox_root(root: str) -> Tuple[str, list[str]]:
        """Splits a sandbox skill root into (anchor, rel_dirs) anchored at
        fake_home so every directory beneath fake_home is walked with O_NOFOLLOW."""
        abs_root = os.path.abspath(root)
        parts, cur = [], abs_root
        for _ in range(5):
            parent, name = os.path.split(cur)
            if not name or parent == cur:
                break
            parts.append(name)
            cur = parent
            rev = tuple(reversed(parts))
            if rev in ((".codex", "skills"), (".gemini", "skills")) or (
                len(rev) == 5
                and rev[4] == "skills"
                and rev[:3] in ((".gemini", "config", "plugins"), (".claude", "plugins", "marketplaces"))
            ):
                return cur, list(rev)
        parent, name = os.path.split(abs_root)
        return (parent, [name]) if (name and parent != abs_root) else (abs_root, [])

    @classmethod
    def _lstat_walk_dirs(cls, anchor: str, rel_dirs: list[str]) -> str:
        """Walks rel_dirs beneath anchor via lstat, raising ELOOP/ENOTDIR on unsafe entries."""
        cur = os.path.abspath(anchor)
        for part in rel_dirs:
            cur = os.path.join(cur, part)
            st = os.lstat(cur)
            if stat.S_ISLNK(st.st_mode):
                raise OSError(errno.ELOOP, "symlink not allowed", cur)
            if not stat.S_ISDIR(st.st_mode):
                raise OSError(errno.ENOTDIR, "not a directory", cur)
        return cur

    def _resolve_skill_roots(self, fake_home: str) -> list:
        """Lists skill roots inside `fake_home`, rejecting roots that traverse
        symlinks or escape `fake_home`."""
        if self.skills_dir:
            return [self.skills_dir]
        if not fake_home or not isinstance(fake_home, str) or not os.path.isdir(fake_home):
            return []
        real_home = os.path.realpath(fake_home)
        roots = []
        for pattern in _SKILL_ROOT_PATTERNS:
            for rel_match in sorted(glob.glob(pattern, root_dir=fake_home)):
                candidate = os.path.join(fake_home, rel_match)
                try:
                    leaf = self._lstat_walk_dirs(fake_home, rel_match.split(os.sep))
                    if self._is_contained(real_home, os.path.realpath(leaf)):
                        roots.append(candidate)
                        continue
                except OSError as exc:
                    logging.warning(
                        "Skipping unsafe skill root %r under %r: %s",
                        candidate,
                        fake_home,
                        exc,
                    )
                    continue
                logging.warning("Skipping unsafe skill root %r under %r.", candidate, fake_home)
        return roots

    def _open_skill_md_fd(self, skills_dir: str, entry_name: str) -> int:
        """Opens skills_dir/<entry_name>/SKILL.md without following symlinks or
        blocking on FIFOs, walking directory descriptors from the trust anchor."""
        # Allow an operator-configured skills_dir itself to be a symlink, while
        # walking every component beneath fake_home with O_NOFOLLOW in sandbox mode.
        if self.skills_dir:
            anchor, rel_dirs = skills_dir, [entry_name]
        else:
            anchor, root_dirs = self._split_sandbox_root(skills_dir)
            rel_dirs = root_dirs + [entry_name]

        no_follow = getattr(os, "O_NOFOLLOW", 0)
        non_block = getattr(os, "O_NONBLOCK", 0)
        cloexec = getattr(os, "O_CLOEXEC", 0)
        dir_flag = getattr(os, "O_DIRECTORY", 0)
        binary_flag = getattr(os, "O_BINARY", 0)

        if os.open in os.supports_dir_fd:
            cur_fd = os.open(anchor, os.O_RDONLY | dir_flag | non_block | cloexec)
            try:
                for part in rel_dirs:
                    try:
                        next_fd = os.open(
                            part, os.O_RDONLY | dir_flag | no_follow | non_block | cloexec, dir_fd=cur_fd,
                        )
                    except OSError as e:
                        # Linux returns ENOTDIR (not ELOOP) for O_DIRECTORY|O_NOFOLLOW on symlinks.
                        if (
                            e.errno == errno.ENOTDIR
                            and os.stat in os.supports_dir_fd
                            and stat.S_ISLNK(os.stat(part, dir_fd=cur_fd, follow_symlinks=False).st_mode)
                        ):
                            raise OSError(errno.ELOOP, "symlink not allowed", part) from e
                        raise
                    old_fd, cur_fd = cur_fd, next_fd
                    os.close(old_fd)
                fd = os.open(
                    "SKILL.md", os.O_RDONLY | no_follow | non_block | cloexec | binary_flag, dir_fd=cur_fd,
                )
            finally:
                os.close(cur_fd)
        else:
            # Fallback for platforms without dir_fd support (e.g. Windows).
            target = os.path.join(self._lstat_walk_dirs(anchor, rel_dirs), "SKILL.md")
            st = os.lstat(target)
            if stat.S_ISLNK(st.st_mode):
                raise OSError(errno.ELOOP, "symlink not allowed", target)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"not a regular file (mode={st.st_mode:o})")
            fd = os.open(target, os.O_RDONLY | no_follow | non_block | cloexec | binary_flag)

        candidate = os.path.join(anchor, *rel_dirs, "SKILL.md")
        if not self._is_contained(os.path.realpath(anchor), os.path.realpath(candidate)):
            os.close(fd)
            raise OSError("path escapes allowed root")
        return fd

    @staticmethod
    def _validate_and_read_fd(fd: int, read: bool) -> str | None:
        """Validates an opened SKILL.md fd via fstat and optionally reads bounded UTF-8."""
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"not a regular file (mode={st.st_mode:o})")
            if st.st_nlink != 1:
                raise OSError(f"hard-linked file not allowed (nlink={st.st_nlink})")
            if not read:
                return None
            if st.st_size > _MAX_SKILL_MD_BYTES:
                raise OSError(
                    f"exceeds maximum size of {_MAX_SKILL_MD_BYTES} bytes ({st.st_size} bytes)"
                )
            chunks, total, limit = [], 0, _MAX_SKILL_MD_BYTES + 1
            while total < limit:
                chunk = os.read(fd, min(65536, limit - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        finally:
            os.close(fd)

        if total > _MAX_SKILL_MD_BYTES:
            raise OSError(f"exceeds maximum size of {_MAX_SKILL_MD_BYTES} bytes")
        try:
            return b"".join(chunks).decode("utf-8")
        except UnicodeDecodeError as e:
            raise OSError(f"not valid UTF-8: {e}") from e

    def _load_skill_md(
        self, skill_name: str, skills_roots: list, read: bool
    ) -> Tuple[str | None, str | None, str | None]:
        """Locates, validates, and optionally reads SKILL.md across skills_roots.

        Returns (path, content, refusal_reason). Missing files leave
        refusal_reason as None; refused files return a concise explanation.
        """
        if not self._is_safe_skill_name(skill_name):
            reason = f"unsafe skill name {skill_name!r}"
            logging.warning("Refusing SKILL.md for %r: %s", skill_name, reason)
            return None, None, reason

        def _try_open(skills_dir: str, entry: str):
            fd = self._open_skill_md_fd(skills_dir, entry)
            return os.path.join(skills_dir, entry, "SKILL.md"), self._validate_and_read_fd(fd, read=read)

        def _reason(err: OSError) -> str:
            if err.errno == errno.ELOOP:
                return _SYMLINK_SANDBOX_HINT if not self.skills_dir else "symlink not allowed"
            return str(err)

        first_refusal = None
        for skills_dir in skills_roots:
            if not isinstance(skills_dir, str) or not skills_dir:
                continue
            try:
                path, content = _try_open(skills_dir, skill_name)
                return path, content, None
            except FileNotFoundError:
                pass
            except OSError as e:
                reason = _reason(e)
                logging.warning("Refusing SKILL.md for %r in %r: %s", skill_name, skills_dir, reason)
                first_refusal = first_refusal or reason
                continue

            if not os.path.isdir(skills_dir) or (not self.skills_dir and os.path.islink(skills_dir)):
                continue
            try:
                entries = sorted(os.listdir(skills_dir))
            except OSError:
                continue
            for entry in entries:
                if entry == skill_name or entry.lower() != skill_name.lower() or not self._is_safe_skill_name(entry):
                    continue
                try:
                    path, content = _try_open(skills_dir, entry)
                    return path, content, None
                except FileNotFoundError:
                    continue
                except OSError as e:
                    reason = _reason(e)
                    logging.warning("Refusing SKILL.md for %r (%r) in %r: %s", skill_name, entry, skills_dir, reason)
                    first_refusal = first_refusal or reason
        return None, None, first_refusal

    def _find_skill_md(self, skill_name: str, skills_roots: list) -> str | None:
        """Resolves a validated SKILL.md path for skill_name, or None if missing/refused."""
        path, _, _ = self._load_skill_md(skill_name, skills_roots, read=False)
        return path

    _CATEGORIES = (
        "metadata_quality",
        "conciseness",
        "progressive_disclosure",
        "clarity",
        "content_quality",
    )

    @staticmethod
    def _extract_json(response_text: str) -> dict | None:
        """Parses a JSON object from an LLM response, tolerating Markdown fences
        and surrounding prose. Returns None if no valid JSON object is found."""
        text = response_text.strip()
        fence = re.match(r"^```(?:json)?\s*(.*?)\s*```\s*$", text, re.DOTALL)
        if fence:
            text = fence.group(1).strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError:
                return None
        return None

    def _score_skill(self, skill_name: str, skills_roots: list) -> Tuple[float, str]:
        skill_md_path, skill_md_content, refusal = self._load_skill_md(
            skill_name, skills_roots, read=True
        )
        if not skill_md_path or skill_md_content is None:
            if refusal:
                return 0.0, f"Refused SKILL.md for '{skill_name}': {refusal}"
            return 0.0, f"SKILL.md not found for skill '{skill_name}' in {skills_roots}"

        prompt = SKILLS_BEST_PRACTICES_PROMPT.format(
            skill_md_content=skill_md_content,
            skill_dir_name=skill_name,
        )

        try:
            response = self.model.generate(prompt)
            response_text = getattr(response, "stdout", response) if response else ""
            if not isinstance(response_text, str):
                return 0.0, "LLM response was not a string."

            logging.debug(f"Full LLM response for '{skill_name}': {response_text[:500]}")

            data = self._extract_json(response_text)
            if not isinstance(data, dict) or "score" not in data:
                logging.error(
                    f"Could not parse JSON score from response for '{skill_name}': "
                    f"{response_text[:200]}")
                return 0.0, f"Invalid JSON in response: {response_text[:200]}"

            try:
                score = float(min(100, max(0, int(data["score"]))))
            except (TypeError, ValueError):
                return 0.0, f"score field is not an integer: {data.get('score')!r}"

            breakdown_lines = []
            for cat in self._CATEGORIES:
                cat_data = data.get(cat) or {}
                cat_score = cat_data.get("score") if isinstance(cat_data, dict) else None
                cat_comment = cat_data.get("comment", "") if isinstance(cat_data, dict) else ""
                if cat_score is not None:
                    breakdown_lines.append(f"{cat}: {cat_score}/20 — {cat_comment}")
            summary = data.get("summary", "")
            if summary:
                breakdown_lines.append(f"summary: {summary}")
            detail_text = "\n".join(breakdown_lines) or response_text[:500]
            logging.info(
                f"Score for '{skill_name}': {score:.0f}\nDetails: {detail_text[:200]}")
            return score, detail_text
        except Exception as e:
            logging.error(f"SkillsBestPractices LLM call failed for '{skill_name}': {e}")
            return 0.0, f"Error calling model: {e}"

    def compare(
        self,
        nl_prompt: Any,
        golden_query: Any,
        query_type: Any,
        golden_execution_result: Any,
        golden_eval_result: Any,
        golden_error: Any,
        generated_query: Any,
        generated_execution_result: Any,
        generated_eval_result: Any,
        generated_error: Any,
    ) -> Tuple[float, str]:
        if generated_error:
            return 0.0, f"Generation error: {generated_error}"

        try:
            context = (
                json.loads(generated_eval_result)
                if isinstance(generated_eval_result, str)
                else generated_eval_result
            )
        except (json.JSONDecodeError, TypeError):
            return 0.0, "Invalid or missing eval result context."

        if not isinstance(context, dict):
            return 0.0, "Invalid or missing eval result context."

        # A skill appears in accumulated_skills once per turn it was used in.
        # Every entry names the same SKILL.md, so grade it once.
        accumulated_skills = list(
            dict.fromkeys(context.get("accumulated_skills", []) or []))

        if not accumulated_skills:
            return 100.0, "No skills were activated; best practices check skipped."

        skills_roots = self._resolve_skill_roots(context.get("fake_home"))

        scores = []
        explanations = []
        logging.info(
            f"Evaluating {len(accumulated_skills)} skill(s) "
            f"for best practices: {accumulated_skills} using roots: {skills_roots}")
        for skill_name in accumulated_skills:
            score, explanation = self._score_skill(skill_name, skills_roots)
            scores.append(score)
            explanations.append(f"[{skill_name}] Score={score:.0f}: {explanation[:300]}")
            logging.info(f"  {skill_name}: {score:.0f} - {explanation[:100]}")

        final_score = sum(scores) / len(scores) if scores else 0.0
        summary = f"Mean best practices score across {len(scores)} skill(s): {final_score:.2f}\n"
        summary += "\n".join(explanations)
        logging.info(f"Final best practices score: {final_score:.2f}")
        logging.info(f"Summary: {summary}")
        return final_score, summary
