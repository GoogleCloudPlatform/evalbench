import os
import sys
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import pandas as pd

# Add viewer directory and root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../viewer")))
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from viewer.summarizer import (
    EVALS_MAX_CHARS,
    EVALS_MAX_COLWIDTH,
    EVALS_MAX_ROWS,
    SCORES_MAX_CHARS,
    SCORES_MAX_COLWIDTH,
    SCORES_MAX_ROWS,
    get_summarizer,
    render_evals_for_prompt,
    render_scores_for_prompt,
    summarize_eval_scoring,
)


class TestViewerSummarizer(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

    @patch("viewer.summarizer.get_generator")
    @patch("viewer.summarizer.load_yaml_config")
    def test_get_summarizer_default_fallback(self, mock_load_yaml, mock_get_generator):
        """Verify fallback to default model_config_path when no run_config or dataset overrides exist."""
        mock_load_yaml.return_value = {
            "model_config_path": "./gemini_summarizer_model.yaml"
        }
        mock_generator = MagicMock()
        mock_get_generator.return_value = mock_generator

        generator = get_summarizer()

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertTrue(args[1].endswith("gemini_summarizer_model.yaml"))
        self.assertEqual(generator, mock_generator)

    def _write_run(self, summarizer_model_config):
        """Writes a run directory whose run_config.yaml selects a model config."""
        run_dir = os.path.join(self.temp_dir.name, "results", "run-1")
        os.makedirs(run_dir, exist_ok=True)
        with open(os.path.join(run_dir, "run_config.yaml"), "w") as f:
            f.write(f"summarizer_model_config: {summarizer_model_config}\n")
        return run_dir

    def _write_trusted_config(self, content):
        trusted_dir = os.path.join(self.temp_dir.name, "trusted")
        os.makedirs(trusted_dir, exist_ok=True)
        config_path = os.path.join(trusted_dir, "custom_model.yaml")
        with open(config_path, "w") as f:
            f.write(content)
        return trusted_dir, config_path

    def _assert_default_config(self, mock_get_generator):
        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertEqual(
            os.path.basename(args[1]), "gemini_summarizer_model.yaml")
        self.assertEqual(
            os.path.basename(os.path.dirname(args[1])), "config")

    @patch("viewer.summarizer.get_generator")
    def test_get_summarizer_run_config_override(self, mock_get_generator):
        """Verify run_config.yaml in results_dir takes precedence if it selects a trusted model config."""
        trusted_dir, config_path = self._write_trusted_config(
            "generator: gcp_vertex_gemini\nvertex_model: gemini-2.5-pro\n")
        run_dir = self._write_run(config_path)

        with patch("viewer.summarizer.TRUSTED_MODEL_CONFIG_DIRS", (trusted_dir,)):
            get_summarizer(results_dir=run_dir)

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertEqual(args[1], os.path.realpath(config_path))

    @patch("viewer.summarizer.get_generator")
    def test_get_summarizer_run_config_repo_relative_path(self, mock_get_generator):
        """A relative path is relative to the repository root, as in a run config."""
        run_dir = self._write_run("datasets/model_configs/gemini_2.5_pro_model.yaml")

        get_summarizer(results_dir=run_dir)

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertTrue(os.path.isabs(args[1]))
        self.assertTrue(args[1].endswith(
            os.path.join("datasets", "model_configs", "gemini_2.5_pro_model.yaml")))

    @patch("viewer.summarizer.get_generator")
    def test_get_summarizer_ignores_model_config_in_run_directory(self, mock_get_generator):
        """A run must not make the viewer load a model config that the run wrote."""
        run_dir = os.path.join(self.temp_dir.name, "results", "run-1")
        os.makedirs(run_dir)
        config_path = os.path.join(run_dir, "model.yaml")
        with open(config_path, "w") as f:
            f.write("generator_class: subprocess:Popen\n")

        for selected in (config_path, "model.yaml", "../results/run-1/model.yaml"):
            mock_get_generator.reset_mock()
            self._write_run(selected)

            get_summarizer(results_dir=run_dir)

            self._assert_default_config(mock_get_generator)

    @patch("viewer.summarizer.get_generator")
    def test_get_summarizer_ignores_run_selected_custom_class_and_agent_cli(self, mock_get_generator):
        """A run can select only a generator that the summarizer uses."""
        contents = (
            "generator: gcp_vertex_gemini\ngenerator_class: subprocess:Popen\n",
            "generator_class: subprocess:Popen\n",
            "generator: gemini_cli\n",
            "- not\n- a\n- mapping\n",
        )
        for content in contents:
            mock_get_generator.reset_mock()
            trusted_dir, config_path = self._write_trusted_config(content)
            run_dir = self._write_run(config_path)

            with patch("viewer.summarizer.TRUSTED_MODEL_CONFIG_DIRS", (trusted_dir,)):
                get_summarizer(results_dir=run_dir)

            self._assert_default_config(mock_get_generator)

    @patch("viewer.summarizer.get_generator")
    def test_get_summarizer_ignores_symlink_that_leaves_trusted_directory(self, mock_get_generator):
        trusted_dir = os.path.join(self.temp_dir.name, "trusted")
        os.makedirs(trusted_dir)
        outside_path = os.path.join(self.temp_dir.name, "outside_model.yaml")
        with open(outside_path, "w") as f:
            f.write("generator: gcp_vertex_gemini\n")
        link_path = os.path.join(trusted_dir, "link.yaml")
        os.symlink(outside_path, link_path)
        run_dir = self._write_run(link_path)

        with patch("viewer.summarizer.TRUSTED_MODEL_CONFIG_DIRS", (trusted_dir,)):
            get_summarizer(results_dir=run_dir)

        self._assert_default_config(mock_get_generator)

    @patch("viewer.summarizer.get_generator")
    @patch("viewer.summarizer.load_yaml_config")
    def test_get_summarizer_run_config_missing_override_falls_back(self, mock_load_yaml, mock_get_generator):
        """Verify fallback to default when run_config.yaml exists but has no summarizer_model_config."""
        run_config_path = os.path.join(self.temp_dir.name, "run_config.yaml")
        with open(run_config_path, "w") as f:
            f.write("model_config: datasets/model_configs/gemini_cli_model.yaml\n")

        def side_effect(path):
            if os.path.abspath(path) == os.path.abspath(run_config_path):
                return {"model_config": "datasets/model_configs/gemini_cli_model.yaml"}
            return {"model_config_path": "./gemini_summarizer_model.yaml"}

        mock_load_yaml.side_effect = side_effect
        mock_generator = MagicMock()
        mock_get_generator.return_value = mock_generator

        get_summarizer(results_dir=self.temp_dir.name)

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertTrue(args[1].endswith("gemini_summarizer_model.yaml"))

    @patch("viewer.summarizer.get_generator")
    @patch("viewer.summarizer.load_yaml_config")
    def test_get_summarizer_dataset_models_mapping(self, mock_load_yaml, mock_get_generator):
        """Verify dataset_models mapping in summarizer_config.yaml matches dataset_name."""
        custom_config_path = os.path.join(self.temp_dir.name, "custom_dataset_model.yaml")
        with open(custom_config_path, "w") as f:
            f.write("generator: gcp_vertex_gemini\n")

        mock_load_yaml.return_value = {
            "model_config_path": "./gemini_summarizer_model.yaml",
            "dataset_models": {
                "agy-cli-tools": custom_config_path
            }
        }
        mock_generator = MagicMock()
        mock_get_generator.return_value = mock_generator

        get_summarizer(dataset_name="agy-cli-tools")

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertEqual(args[1], os.path.abspath(custom_config_path))

    @patch("viewer.summarizer.get_generator")
    @patch("viewer.summarizer.load_yaml_config")
    def test_get_summarizer_explicit_model_config_override(self, mock_load_yaml, mock_get_generator):
        """Verify passing model_config_path explicitly overrides default and dataset settings."""
        custom_config_path = os.path.join(self.temp_dir.name, "override_model.yaml")
        with open(custom_config_path, "w") as f:
            f.write("generator: gcp_vertex_gemini\n")

        mock_generator = MagicMock()
        mock_get_generator.return_value = mock_generator

        get_summarizer(model_config_path=custom_config_path)

        mock_get_generator.assert_called_once()
        args, _ = mock_get_generator.call_args
        self.assertEqual(args[1], os.path.abspath(custom_config_path))


class ScoresPromptBoundsTest(unittest.TestCase):
    """The scores.csv render must stay small whatever shape the run has.

    Gemini rejects prompts over 1,048,576 tokens. Production was exceeding that
    continuously because the full render was pasted into the prompt.
    """

    def test_one_huge_cell_does_not_drag_every_row_up_with_it(self):
        # The production shape that broke this: eight rows, one of which carries
        # a comparison_logs blob the size of the whole file. to_string() pads
        # each column to its widest value, so the other seven rows were each
        # billed for the blob's width in whitespace.
        blob = "x" * 1_200_000
        df = pd.DataFrame({
            "comparator": ["goal_completion"] * 8,
            "comparison_logs": [blob] + ["{}"] * 7,
            "score": [100.0] * 8,
        })

        rendered = render_scores_for_prompt(df)

        # Unbounded this is ~9.6 MB; the blob must be paid for at most once.
        self.assertLess(len(rendered), 8 * SCORES_MAX_COLWIDTH * len(df.columns))
        self.assertLess(len(rendered), len(blob))

    def test_the_columns_a_reader_needs_survive_truncation(self):
        df = pd.DataFrame({
            "comparator": ["goal_completion", "trajectory_matcher"],
            "comparison_logs": ["y" * 900_000, "{}"],
            "score": [100.0, 0.0],
        })

        rendered = render_scores_for_prompt(df)

        # Truncating the blob must not cost the narrow columns beside it, which
        # are the ones analyzer.md actually scores against.
        self.assertIn("goal_completion", rendered)
        self.assertIn("trajectory_matcher", rendered)
        self.assertIn("100.0", rendered)

    def test_a_small_scores_file_is_rendered_whole(self):
        df = pd.DataFrame({
            "comparator": ["executable", "exact_match"],
            "comparison_logs": ["ran clean", "mismatched on col 3"],
            "score": [100.0, 0.0],
        })

        rendered = render_scores_for_prompt(df)

        # Nothing here is near a bound, so nothing should be elided.
        self.assertIn("ran clean", rendered)
        self.assertIn("mismatched on col 3", rendered)
        self.assertNotIn("omitted", rendered)
        self.assertNotIn("truncated", rendered)

    def test_rows_past_the_cap_are_reported_rather_than_silently_dropped(self):
        df = pd.DataFrame({
            "comparator": ["executable"] * (SCORES_MAX_ROWS + 25),
            "score": [100.0] * (SCORES_MAX_ROWS + 25),
        })

        rendered = render_scores_for_prompt(df)

        # A summary built on a subset must say so, or it reads as complete.
        self.assertIn("25 further rows omitted", rendered)

    def test_many_wide_rows_still_land_under_the_backstop(self):
        # Neither bound alone catches this: every cell is under the width cap
        # and the row count is at the limit, yet the product is megabytes.
        df = pd.DataFrame({
            f"col_{i}": ["z" * 600] * SCORES_MAX_ROWS for i in range(10)
        })

        rendered = render_scores_for_prompt(df)

        self.assertLessEqual(len(rendered), SCORES_MAX_CHARS + len("\n... truncated ..."))
        self.assertTrue(rendered.endswith("... truncated ..."))

    @patch("viewer.summarizer.get_summarizer")
    def test_background_request_sets_transport_timeout_and_disables_retries(self, get_model):
        with tempfile.TemporaryDirectory() as run_dir:
            pd.DataFrame({'id': ['one']}).to_csv(os.path.join(run_dir, 'evals.csv'))
            call = get_model.return_value.client.models.generate_content
            call.return_value.text = 'General Score: 0'
            with patch.dict(os.environ, {'GOOGLE_API_KEY': ''}):
                summary = summarize_eval_scoring(run_dir, timeout_seconds=37)

        self.assertEqual('General Score: 0', summary)
        call.assert_called_once()
        options = call.call_args.kwargs['config'].http_options
        self.assertEqual(37000, options.timeout)
        self.assertEqual(1, options.retry_options.attempts)

    @patch("viewer.summarizer.get_summarizer")
    def test_summarize_reads_bounded_scores_rows(self, get_model):
        with tempfile.TemporaryDirectory() as run_dir:
            pd.DataFrame({'id': ['one']}).to_csv(os.path.join(run_dir, 'evals.csv'), index=False)
            pd.DataFrame({
                'comparator': ['goal_completion'] * (SCORES_MAX_ROWS + 10),
                'score': [100.0] * (SCORES_MAX_ROWS + 10),
            }).to_csv(os.path.join(run_dir, 'scores.csv'), index=False)
            call = get_model.return_value.client.models.generate_content
            call.return_value.text = 'General Score: 100'
            read_nrows = []
            real_read_csv = pd.read_csv

            def spy(path, *args, **kwargs):
                if str(path).endswith('scores.csv'):
                    read_nrows.append(kwargs.get('nrows'))
                return real_read_csv(path, *args, **kwargs)

            with patch.dict(os.environ, {'GOOGLE_API_KEY': ''}), patch.object(
                pd, 'read_csv', side_effect=spy
            ):
                summarize_eval_scoring(run_dir, timeout_seconds=10)

        self.assertEqual([SCORES_MAX_ROWS + 1], read_nrows)
        self.assertIn('further rows omitted', call.call_args.kwargs['contents'])

    @patch("viewer.summarizer.get_summarizer")
    def test_the_prompt_sent_to_gemini_is_the_bounded_render(self, mock_get_summarizer):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        pd.DataFrame({"question": ["q1"], "id": [1]}).to_csv(
            os.path.join(temp_dir.name, "evals.csv"), index=False
        )
        pd.DataFrame({
            "comparator": ["goal_completion"] * 8,
            "comparison_logs": ["x" * 1_200_000] + ["{}"] * 7,
        }).to_csv(os.path.join(temp_dir.name, "scores.csv"), index=False)

        generator = MagicMock()
        generator.vertex_model = "gemini-2.5-flash"
        mock_get_summarizer.return_value = generator
        generator.client.models.generate_content.return_value.text = "General Score: 90"

        env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
        with patch.dict(os.environ, env, clear=True):
            result = summarize_eval_scoring(temp_dir.name)

        self.assertEqual(result, "General Score: 90")
        _, kwargs = generator.client.models.generate_content.call_args
        prompt = kwargs["contents"]
        # ~1,048,576 tokens is the hard API limit; four chars per token is the
        # usual rough conversion, so stay an order of magnitude clear of it.
        self.assertLess(len(prompt), 400_000)
        self.assertIn("### Scores Data:", prompt)


class EvalsPromptBoundsTest(unittest.TestCase):
    """The evals.csv sample must stay small even when its cells are huge.

    A production run had eight evals rows carrying ~78 MB conversation_history
    and ~24 MB stdout cells. The unbounded to_string() render was 613 MB, which
    OOM-killed the precompute loop on every pass and froze the dashboard.
    """

    def test_huge_conversation_history_is_bounded(self):
        df = pd.DataFrame({
            "id": list(range(8)),
            "conversation_history": ["h" * 1_000_000] + ["[]"] * 7,
            "stdout": ["s" * 400_000] * 8,
        })

        rendered = render_evals_for_prompt(df)

        self.assertLessEqual(
            len(rendered), EVALS_MAX_CHARS + len("\n... truncated ...")
        )
        self.assertLess(
            len(rendered),
            (EVALS_MAX_ROWS + 1) * EVALS_MAX_COLWIDTH * (len(df.columns) + 1),
        )

    @patch("viewer.summarizer.get_summarizer")
    def test_the_prompt_sent_to_gemini_bounds_evals(self, mock_get_summarizer):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        pd.DataFrame({
            "id": list(range(8)),
            "conversation_history": ["h" * 2_000_000] * 8,
        }).to_csv(os.path.join(temp_dir.name, "evals.csv"), index=False)

        generator = MagicMock()
        generator.vertex_model = "gemini-2.5-flash"
        mock_get_summarizer.return_value = generator
        generator.client.models.generate_content.return_value.text = "General Score: 90"

        env = {k: v for k, v in os.environ.items() if k != "GOOGLE_API_KEY"}
        with patch.dict(os.environ, env, clear=True):
            result = summarize_eval_scoring(temp_dir.name)

        self.assertEqual(result, "General Score: 90")
        _, kwargs = generator.client.models.generate_content.call_args
        prompt = kwargs["contents"]
        self.assertLess(len(prompt), 100_000)
        self.assertIn("### Evals Data", prompt)


if __name__ == "__main__":
    unittest.main()
