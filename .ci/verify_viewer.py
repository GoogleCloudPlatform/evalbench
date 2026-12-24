#!/usr/bin/env python3
"""Loads the viewer app and renders every page it registers.

Rendering is driven in-process rather than over HTTP: Mesop serves the same
single-page shell for every URL and returns 200 even when the page function
raises, so an HTTP probe cannot tell a working page from a broken one.

Rendering alone is not enough either. With no results to show, every tab draws
its empty state without erroring, so a broken data path looks like a working
one. This script therefore precomputes a fixture and asserts the rendered page
carries it.

    python .ci/verify_viewer.py
"""
import csv
import logging
import os
import shutil
import sys
import tempfile
import traceback
from functools import partial
from pathlib import Path
from unittest.mock import patch

VIEWER_DIR = Path(__file__).resolve().parents[1] / "viewer"
# Holds no evals.csv, which is what keeps precompute offline: without one the
# summariser returns before it builds a prompt.
FIXTURE_RESULTS = Path(__file__).resolve().parent / "fixtures" / "viewer_results"

ROOT_PAGE = "/"
EXPECTED_PAGES = {ROOT_PAGE}

# main.py imports these under a try/except that logs a warning, which is below
# the level ErrorLogCapture collects, so a broken import needs its own check.
EXPECTED_MODULES = {"dashboard", "conversations"}

# Tabs are state, not routes, so rendering the page once only covers the default.
# Compare is the fifth: the toggle omits it until the user compares two evals.
EXPECTED_TABS = ["Status", "List", "Charts", "Dataset Quality", "Compare"]


def fixture_runs():
    """The run ids and product names a working data path puts on the page."""
    ids, products = [], []
    for run in sorted(p for p in FIXTURE_RESULTS.iterdir() if p.is_dir()):
        ids.append(run.name)
        with open(run / "configs.csv", newline="") as f:
            products += [row["value"] for row in csv.DictReader(f)
                         if row["config"] == "experiment_config.product_name"]
    return ids, products


FIXTURE_RUN_IDS, FIXTURE_PRODUCTS = fixture_runs()

# Both job link formats must open the same run without listing the results mount.
FIXTURE_JOB_ID = FIXTURE_RUN_IDS[0]

# Run ids and product names reach the page only through the precomputed cache,
# so drawing one proves the cache was read. Status does not need a directory
# listing until someone asks for the total.
TAB_DATA_MARKERS = {
    "Status": FIXTURE_PRODUCTS,
    "List": [f"Found {len(FIXTURE_RUN_IDS)} evaluation runs", *FIXTURE_RUN_IDS],
}

# A tab can draw a marker above and still fall back to an empty state below it.
# Charts has no data marker of its own, so this is all that covers it.
EMPTY_MARKERS = ("Found 0 evaluation runs", "No data found in any run directory")

# What Compare needs to draw a comparison: the tab itself, exactly two evals,
# and a finished summary. Short of that it draws a placeholder or an error.
TAB_STATE = {
    "Compare": {
        "compare_tab_visible": True,
        "compare_evals": '["eval_a", "eval_b"]',
        "ai_comparison": "comparison placeholder",
    },
}


class ErrorLogCapture(logging.Handler):
    """Collects ERROR records.

    The app catches its own render failures and logs them, so a broken page
    may never raise and exceptions alone are not enough to detect one.
    """

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def main():
    # A copy, because precomputing writes its caches into the results directory.
    with tempfile.TemporaryDirectory() as tmp:
        results_dir = Path(tmp) / "results"
        shutil.copytree(FIXTURE_RESULTS, results_dir)
        os.environ["RESULTS_DIR"] = str(results_dir)
        return verify(results_dir)


def verify(results_dir):
    # main.py imports its neighbours by bare name.
    sys.path.insert(0, str(VIEWER_DIR))

    try:
        import main as viewer_app
    except Exception as e:
        print(f"FAIL: the viewer entrypoint cannot be imported -- "
              f"{type(e).__name__}: {e}")
        traceback.print_exc()
        return 1

    import mesop as me
    import precompute_trends
    from flask import Flask
    from mesop.runtime import runtime

    failures = []
    # Precompute imports the summarizer, but a new web worker must not need it.
    eager_imports = {"ai_comparer", "summarizer"}.intersection(sys.modules)
    if eager_imports:
        failures.append(f"viewer startup imported AI modules: {sorted(eager_imports)}")

    rt = runtime()
    app = Flask(__name__)

    captured = ErrorLogCapture()
    logging.getLogger().addHandler(captured)

    def attempt(label, fn):
        captured.records.clear()
        try:
            # A fresh request context per attempt, so state does not leak.
            with app.test_request_context():
                fn(label)
        except Exception as e:
            failures.append(f"{label} raised {type(e).__name__}: {e}")
            traceback.print_exc()
        for record in captured.records:
            detail = record.getMessage()
            if record.exc_info:
                detail += "\n" + "".join(traceback.format_exception(*record.exc_info))
            failures.append(f"{label} logged an error: {detail}")

    def check_drawn(label, markers):
        """Assert the rendered page carries every marker and no empty state.

        Reads the serialised component tree, since the strings a component
        draws live in its payload.
        """
        drawn = rt.context().current_node().SerializeToString()
        for marker in markers:
            if marker.encode() not in drawn:
                failures.append(f"{label} drew no {marker!r}")
        for empty in EMPTY_MARKERS:
            if empty.encode() in drawn:
                failures.append(f"{label} drew the empty state {empty!r}")

    def check_data(label):
        tab = me.state(viewer_app.State).selected_main_tab
        check_drawn(label, TAB_DATA_MARKERS.get(tab, []))

    def render_button(text, path=ROOT_PAGE):
        """Render the page and return the handler attached to the named button."""
        rt.context().reset_current_node()
        with patch.object(me, "button", wraps=me.button) as buttons:
            rt.run_path(path)
        for call in buttons.call_args_list:
            if call.args and call.args[0] == text:
                return call.kwargs["on_click"]
        raise AssertionError(f"No button named {text!r}")

    def render_page(path, label):
        # Precompute warmed the listing in this process, unlike a new web worker.
        index = viewer_app.run_index
        index.invalidate()
        with (
            patch.object(index, "list_run_directories") as listing,
            patch.object(index, "refresh_run_count") as refresh,
        ):
            viewer_app.on_load(me.LoadEvent(path=path))
            count_jobs = render_button("Show total jobs", path)
        listing.assert_not_called()
        refresh.assert_not_called()
        check_data(label)

        # A click must show the count even if the worker does not cache it.
        with patch.object(index, "CACHE_TTL_SECONDS", 0):
            count_jobs(None)
            rt.context().reset_current_node()
            rt.run_path(path)
            check_drawn(label, [f"Total Evaluation Jobs: {len(FIXTURE_RUN_IDS)}"])

    def render_tab(tab, label):
        state = me.state(viewer_app.State)
        state.selected_main_tab = tab
        for field, value in TAB_STATE.get(tab, {}).items():
            setattr(state, field, value)
        rt.run_path(ROOT_PAGE)
        check_data(label)

    def check_chart_script(label):
        # Run data is untrusted. It must not end the script block of a chart.
        import pandas as pd
        import trends
        payload = "</script><script>alert(1)</script>"
        frame = pd.DataFrame([{
            "run_time": "2026-01-01", "latency": 1,
            "product_dataset": payload, "job_id": payload,
        }])
        page = trends.generate_d3_chart(
            frame, "run_time", "latency", "product_dataset", "Latency", "ms")
        if payload in page:
            failures.append(f"{label} holds run data as raw HTML")
        # The d3 script, the data block, and chart.js.
        if page.count("</script>") != 3:
            failures.append(
                f"{label} has {page.count('</script>')} script blocks, not 3")

    def change_tab(value):
        rt.context().reset_current_node()
        with patch.object(me, "button_toggle", wraps=me.button_toggle) as toggles:
            rt.run_path(ROOT_PAGE)
        for call in toggles.call_args_list:
            if any(button.value == value for button in call.kwargs["buttons"]):
                event = me.ButtonToggleChangeEvent(key="", values=[value])
                call.kwargs["on_change"](event)
                return
        raise AssertionError(f"No tab named {value!r}")

    def check_count_across_tabs(label):
        index = viewer_app.run_index
        refresh = render_button("Refresh")
        refresh(None)
        total = f"Total Evaluation Jobs: {len(FIXTURE_RUN_IDS)}"
        render_button(total)

        # An agent switch can land on a worker with an older listing. A main
        # tab switch can land on a worker that has not listed runs yet.
        with patch.object(index, "cached_run_count", return_value=1) as cached:
            change_tab("Claude")
            render_button(total)
            change_tab("List")
            cached.return_value = None
            change_tab("Status")
            render_button(total)

    def fire_on_load(param, label):
        # Mesop's order: query params, then on_load, then the render that sees it.
        rt.context().set_query_param(param, FIXTURE_JOB_ID)
        with patch.object(viewer_app.run_index, "list_run_directories") as listing:
            viewer_app.on_load(me.LoadEvent(path=ROOT_PAGE))
            rt.run_path(ROOT_PAGE)
        listing.assert_not_called()
        selected = me.state(viewer_app.State).selected_directory
        if selected != FIXTURE_JOB_ID:
            failures.append(f"{label} selected {selected!r}, not {FIXTURE_JOB_ID!r}")
        # A selected run swaps the tabs out for its detail view, so the tab
        # markers no longer apply and the run's own name is what proves it drew.
        check_drawn(label, [FIXTURE_JOB_ID])

    def fire_on_load_compare(label):
        # A compare link opens the tab. It must not start the AI comparison.
        with patch("ai_comparer.compare_evals", return_value="comparison") as compare:
            rt.context().set_query_param("tab", "compare")
            rt.context().set_query_param("eval1", FIXTURE_RUN_IDS[0])
            rt.context().set_query_param("eval2", FIXTURE_RUN_IDS[1])
            viewer_app.on_load(me.LoadEvent(path=ROOT_PAGE))
            tab = me.state(viewer_app.State).selected_main_tab
            if tab != "Compare":
                failures.append(f"{label} selected the tab {tab!r}, not 'Compare'")
            run_comparison = render_button("Run AI comparison")
            check_drawn(label, ["Run AI comparison"])
            compare.assert_not_called()

            # Consume the generator as Mesop does when the user clicks the button.
            list(run_comparison(None))
            compare.assert_called_once_with(*FIXTURE_RUN_IDS[:2])

    def check_list_job_ids(label):
        # Numeric-looking directory names must stay distinct even with a blank ID.
        from io import StringIO

        data = StringIO(
            "job_id,run_time,product,requester,latency,exact_match,llmrater,trajectory,"
            "turn_count,executable,tokens\n"
            + "".join(f"{job_id},2026-01-05,example,user,10,1,2,3,4,5,6\n"
                      for job_id in ("000723", "", "723"))
        )
        ids = [row["id"] for row in viewer_app._read_list_summaries(data)]
        if ids != ["000723", "723"]:
            failures.append(f"{label} changed the job IDs to {ids!r}")

    def check_list_ai_scores(label):
        # Tracked rows distinguish a real 0 from pending, while legacy 0 stays N/A.
        from io import StringIO

        base = "2026-01-05,example,user,10,1,2,3,4,5,6"
        mixed = StringIO(
            "job_id,run_time,product,requester,latency,exact_match,llmrater,trajectory,"
            "turn_count,executable,tokens,ai_score,ai_summary,ai_attempts\n"
            f"pending,{base},,,0\n"
            f"exhausted,{base},,,3\n"
            f"new-zero,{base},0,,1\n"
            f"new-scored,{base},84,,1\n"
            f"legacy-zero,{base},0,,\n"
            f"legacy-error,{base},0,Error: General Score: 50,\n"
            f"legacy-scored,{base},75,,\n"
            f"legacy-fallback,{base},0,General Score: 62,\n"
        )
        got = {row["id"]: row["ai_score"] for row in viewer_app._read_list_summaries(mixed)}
        expected = {
            "pending": "N/A",
            "exhausted": "N/A",
            "new-zero": "0%",
            "new-scored": "84%",
            "legacy-zero": "N/A",
            "legacy-error": "N/A",
            "legacy-scored": "75%",
            "legacy-fallback": "62%",
        }
        if got != expected:
            failures.append(f"{label} produced {got!r}, expected {expected!r}")

        legacy_only = StringIO(
            "job_id,run_time,product,requester,latency,exact_match,llmrater,trajectory,"
            "turn_count,executable,tokens,ai_score,ai_summary\n"
            f"old-zero,{base},0,\n"
            f"old-scored,{base},91,\n"
        )
        got_legacy = {
            row["id"]: row["ai_score"]
            for row in viewer_app._read_list_summaries(legacy_only)
        }
        if got_legacy != {"old-zero": "N/A", "old-scored": "91%"}:
            failures.append(f"{label} changed legacy CSV scores to {got_legacy!r}")

    def check_list_refresh(label):
        from unittest.mock import patch

        state = me.state(viewer_app.State)
        state.selected_main_tab = "List"
        ctx = rt.context()

        def render():
            ctx.reset_current_node()
            with patch.object(me, "button", wraps=me.button) as buttons:
                rt.run_path(ROOT_PAGE)
            ctx.set_previous_node_from_current_node()
            return next(call.kwargs["on_click"] for call in buttons.call_args_list
                        if call.args and call.args[0] == "Refresh")

        os.utime(trends_cache, None)
        with patch.object(viewer_app.pd, "read_csv", side_effect=OSError("offline")):
            refresh = render()
            check_drawn(label, ["Cache: Read failed", "No previous results are available."])

        refresh(None)
        refresh = render()
        check_data(label)
        original = state.eval_summaries
        with patch.object(viewer_app.pd, "read_csv", side_effect=OSError("offline")):
            refresh(None)
            refresh = render()
            check_drawn(label, ["Cache: Read failed", "Showing the previous results.",
                                *FIXTURE_RUN_IDS])
            if state.eval_summaries != original:
                failures.append(f"{label} replaced the previous list after a failed read")

        # Refresh must retry even if a rewrite preserved file size and timestamp.
        stat = trends_cache.stat()
        product = FIXTURE_PRODUCTS[0]
        updated = "X" + product[1:]
        data = trends_cache.read_bytes().replace(product.encode(), updated.encode())
        trends_cache.write_bytes(data)
        os.utime(trends_cache, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        refresh(None)
        render()
        check_drawn(label, [updated])
        if b"Read failed" in ctx.current_node().SerializeToString():
            failures.append(f"{label} kept the warning after a successful retry")

        # A badge aging past ten minutes does not invalidate the List data.
        with (
            patch("time.time", return_value=stat.st_mtime + 601),
            patch.object(viewer_app.pd, "read_csv") as read_csv,
        ):
            render()
            check_drawn(label, ["Cache: Stale", updated])
            read_csv.assert_not_called()

    def check_tab_change(label):
        from mesop.component_helpers import diff_component

        ctx = rt.context()
        state = me.state(viewer_app.State)
        state.selected_main_tab = "List"
        rt.run_path(ROOT_PAGE)
        product = FIXTURE_PRODUCTS[-1]
        updated = "Y" + product[1:]
        data = trends_cache.read_bytes().replace(product.encode(), updated.encode())
        trends_cache.write_bytes(data)
        os.utime(trends_cache, (946684800, 946684800))
        # Mesop traces the current page with the new file before the click.
        ctx.reset_current_node()
        rt.run_path(ROOT_PAGE)
        ctx.set_previous_node_from_current_node()
        ctx.reset_current_node()
        state.selected_main_tab = "Status"
        rt.run_path(ROOT_PAGE)
        response = ctx.current_node()
        if ctx.previous_node() is not None:
            response = diff_component(ctx.previous_node(), response)
        if b"2000-01-01 00:00 UTC" not in response.SerializeToString():
            failures.append(f"{label} omitted the changed cache timestamp")
        check_drawn(label, [updated])

        ctx.set_previous_node_from_current_node()
        ctx.reset_current_node()
        state.selected_main_tab = "List"
        rt.run_path(ROOT_PAGE)
        check_drawn(label, [updated])

    def report():
        print(f"\n{len(failures)} check(s) failed:")
        for failure in failures:
            print(f"  {failure}")
        return 1

    attempt("precomputing the fixture", lambda _: precompute_trends.precompute())

    trends_cache = results_dir / "trends_cache.csv"
    if not trends_cache.exists():
        failures.append(f"precomputing the fixture wrote no {trends_cache.name}, "
                        f"so there is nothing for the pages to render")

    if failures:
        # Rendering on top of a failed precompute would only cascade.
        return report()

    loading_errors = rt.get_loading_errors()
    if loading_errors:
        failures.append(f"app reported loading errors: {loading_errors}")

    missing = EXPECTED_MODULES - sys.modules.keys()
    if missing:
        failures.append(f"modules failed to import: {sorted(missing)}")

    registered = set(rt.get_path_to_page_configs())
    if registered != EXPECTED_PAGES:
        failures.append(f"registered pages {sorted(registered)} do not match "
                        f"expected {sorted(EXPECTED_PAGES)}")

    for path in sorted(registered):
        attempt(f"rendering {path}", partial(render_page, path))

    attempt("keeping the job count on tab changes", check_count_across_tabs)
    for param in ("job_id", "jobid"):
        attempt(f"on_load with {param}", partial(fire_on_load, param))
    attempt("on_load with a compare link", fire_on_load_compare)

    for tab in EXPECTED_TABS:
        attempt(f"rendering tab {tab!r}", partial(render_tab, tab))

    attempt("the chart page", check_chart_script)
    attempt("reading numeric List job IDs", check_list_job_ids)
    attempt("formatting List AI scores", check_list_ai_scores)
    # Last, since these checks modify the temporary fixture.
    attempt("switching tabs after a cache update", check_tab_change)
    attempt("refreshing the List tab", check_list_refresh)

    print(f"Checked {len(registered)} page(s) {sorted(registered)}, "
          f"on_load, and {len(EXPECTED_TABS)} tab(s) "
          f"against {len(FIXTURE_RUN_IDS)} precomputed run(s)")

    if failures:
        return report()

    print("Viewer loads, renders, and shows its data.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
