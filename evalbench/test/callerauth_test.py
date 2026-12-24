"""Tests for the caller policy and for the ALTS identity of a caller."""

import unittest

from util import callerauth
from util.callerauth import CallerPolicy

_CALLER = "caller-a@example.iam.gserviceaccount.com"
_OTHER = "caller-b@example.iam.gserviceaccount.com"
_STRANGER = "stranger@example.iam.gserviceaccount.com"


def _alts(*accounts: bytes) -> dict:
    return {
        "transport_security_type": [b"alts"],
        "service_account": list(accounts),
    }


class TestAltsIdentity(unittest.TestCase):

    def test_returns_the_service_account_of_an_alts_connection(self):
        self.assertEqual(
            callerauth.alts_identity(_alts(_CALLER.encode())), _CALLER)

    def test_returns_none_for_a_connection_without_alts(self):
        # A server without ALTS reports this context for each caller.
        self.assertIsNone(callerauth.alts_identity({
            "transport_security_type": [b"insecure"],
            "security_level": [b"TSI_SECURITY_NONE"],
        }))
        self.assertIsNone(callerauth.alts_identity({}))
        # A different transport cannot give an ALTS identity.
        self.assertIsNone(callerauth.alts_identity({
            "transport_security_type": [b"ssl"],
            "service_account": [_CALLER.encode()],
        }))

    def test_returns_none_without_exactly_one_readable_account(self):
        for accounts in (
            (),
            (b"",),
            (_CALLER.encode(), _OTHER.encode()),
            (b"\xff",),
        ):
            with self.subTest(accounts=accounts):
                self.assertIsNone(callerauth.alts_identity(_alts(*accounts)))


class TestCallerPolicy(unittest.TestCase):

    def test_default_logs_and_permits_no_caller(self):
        policy = CallerPolicy.from_env({})
        self.assertFalse(policy.enforce)
        self.assertEqual(policy.allowed_callers, frozenset())
        self.assertEqual(policy.script_allowed_callers, frozenset())
        self.assertEqual(policy.allowed_host_scorers, frozenset())
        self.assertEqual(policy.host_scorer_allowed_callers, frozenset())
        self.assertFalse(policy.permits(_CALLER))
        self.assertFalse(policy.permits_scripts(_CALLER))
        self.assertFalse(policy.permits_host_scorer(_CALLER, "python_scorer"))

    def test_reads_the_mode_and_the_callers(self):
        policy = CallerPolicy.from_env({
            callerauth.CALLER_CHECK_SETTING: " Enforce ",
            callerauth.ALLOWED_CALLERS_SETTING: f" {_CALLER} ,, {_OTHER},",
            callerauth.SCRIPT_ALLOWED_CALLERS_SETTING: (
                f" , {_CALLER} ,, {_OTHER} , "
            ),
        })
        self.assertTrue(policy.enforce)
        self.assertEqual(policy.allowed_callers, {_CALLER, _OTHER})
        self.assertEqual(policy.script_allowed_callers, {_CALLER, _OTHER})

    def test_permits_only_the_listed_callers(self):
        policy = CallerPolicy(
            enforce=True,
            allowed_callers=frozenset({_CALLER, _OTHER}),
            script_allowed_callers=frozenset({_CALLER}),
        )
        self.assertTrue(policy.permits(_CALLER))
        self.assertTrue(policy.permits(_OTHER))
        self.assertFalse(policy.permits(_STRANGER))
        self.assertFalse(policy.permits(_CALLER.upper()))
        self.assertFalse(policy.permits(None))
        self.assertTrue(policy.permits_scripts(_CALLER))
        self.assertFalse(policy.permits_scripts(_OTHER))
        self.assertFalse(policy.permits_scripts(_STRANGER))
        self.assertFalse(policy.permits_scripts(_CALLER.upper()))
        self.assertFalse(policy.permits_scripts(None))

    def test_permits_scripts_requires_allowed_callers_membership(self):
        for enforce in (True, False):
            for allowed in (frozenset({_CALLER}), frozenset()):
                with self.subTest(enforce=enforce, allowed=allowed):
                    policy = CallerPolicy(
                        enforce=enforce,
                        allowed_callers=allowed,
                        script_allowed_callers=frozenset({_OTHER}),
                    )
                    self.assertFalse(policy.permits(_OTHER))
                    self.assertFalse(policy.permits_scripts(_OTHER))

    def test_enforce_allows_empty_script_allowed_callers(self):
        policy = CallerPolicy.from_env({
            callerauth.CALLER_CHECK_SETTING: "enforce",
            callerauth.ALLOWED_CALLERS_SETTING: _CALLER,
            callerauth.SCRIPT_ALLOWED_CALLERS_SETTING: " , ",
        })
        self.assertTrue(policy.enforce)
        self.assertEqual(policy.script_allowed_callers, frozenset())
        self.assertTrue(policy.permits(_CALLER))
        self.assertFalse(policy.permits_scripts(_CALLER))

    def test_rejects_a_mode_that_is_not_log_or_enforce(self):
        for mode in ("enforced", "on", "true"):
            with self.subTest(mode=mode):
                with self.assertRaisesRegex(ValueError, repr(mode)):
                    CallerPolicy.from_env({
                        callerauth.CALLER_CHECK_SETTING: mode,
                        callerauth.ALLOWED_CALLERS_SETTING: _CALLER,
                    })

    def test_rejects_enforce_without_a_permitted_caller(self):
        for callers in ("", " , "):
            for script_callers in ("", _CALLER):
                with self.subTest(
                    callers=callers, script_callers=script_callers
                ):
                    with self.assertRaisesRegex(
                            ValueError, callerauth.ALLOWED_CALLERS_SETTING):
                        CallerPolicy.from_env({
                            callerauth.CALLER_CHECK_SETTING: "enforce",
                            callerauth.ALLOWED_CALLERS_SETTING: callers,
                            callerauth.SCRIPT_ALLOWED_CALLERS_SETTING: (
                                script_callers
                            ),
                        })

    def test_log_without_a_permitted_caller_is_valid(self):
        policy = CallerPolicy.from_env(
            {callerauth.CALLER_CHECK_SETTING: "log"})
        self.assertFalse(policy.enforce)

    def test_host_scorer_policy_parsing_and_permits(self):
        policy = CallerPolicy.from_env({
            callerauth.CALLER_CHECK_SETTING: "enforce",
            callerauth.ALLOWED_CALLERS_SETTING: f"{_CALLER}, {_OTHER}",
            callerauth.ALLOWED_HOST_SCORERS_SETTING: (
                " python_scorer ,, dataform_compile "
            ),
            callerauth.HOST_SCORER_ALLOWED_CALLERS_SETTING: (
                f" {_CALLER} , {_STRANGER} "
            ),
        })
        self.assertEqual(
            policy.allowed_host_scorers,
            frozenset({"python_scorer", "dataform_compile"}),
        )
        self.assertTrue(policy.permits_host_scorer(_CALLER, "python_scorer"))
        self.assertTrue(
            policy.permits_host_scorer(_CALLER, "dataform_compile")
        )
        self.assertFalse(policy.permits_host_scorer(_CALLER, "dbt_run"))
        self.assertFalse(policy.permits_host_scorer(_OTHER, "python_scorer"))
        self.assertFalse(policy.permits_host_scorer(_STRANGER, "python_scorer"))
        self.assertFalse(policy.permits_host_scorer(None, "python_scorer"))

    def test_rejects_unknown_host_scorer_names(self):
        with self.assertRaisesRegex(
            ValueError, callerauth.ALLOWED_HOST_SCORERS_SETTING
        ):
            CallerPolicy.from_env({
                callerauth.ALLOWED_HOST_SCORERS_SETTING: (
                    "python_scorer, exact_match"
                ),
            })


if __name__ == "__main__":
    unittest.main()
