import contextvars
import threading
import unittest

from container.cancellation import (
    cancel_session,
    cancellation_scope,
    new_rpc_token,
)


class TestCancellation(unittest.TestCase):

    def test_cancelling_a_session_sets_its_tokens(self):
        with cancellation_scope("s1") as a, cancellation_scope("s1") as b:
            self.assertEqual(cancel_session("s1"), 2)
            self.assertTrue(a.is_set() and b.is_set())

    def test_other_sessions_are_untouched(self):
        with cancellation_scope("s1") as a, cancellation_scope("s2") as b:
            cancel_session("s1")
            self.assertTrue(a.is_set())
            self.assertFalse(b.is_set())

    def test_cancelling_after_the_scope_ends_is_a_noop(self):
        with cancellation_scope("s1") as token:
            pass
        self.assertEqual(cancel_session("s1"), 0)
        self.assertFalse(token.is_set())

    def test_unknown_or_empty_session_is_a_noop(self):
        self.assertEqual(cancel_session("nope"), 0)
        self.assertEqual(cancel_session(None), 0)


class TestRpcToken(unittest.TestCase):
    """Each test plays an RPC handler in a context of its own.

    grpc.aio runs every RPC that way. Here it also keeps the token of one
    test out of the next.
    """

    def test_scope_yields_the_token_of_the_rpc(self):
        def handler():
            token = new_rpc_token()
            with cancellation_scope("s1") as scoped:
                return token, scoped

        token, scoped = contextvars.copy_context().run(handler)
        self.assertIs(scoped, token)

    def test_a_cancel_before_the_scope_opens_is_not_lost(self):
        # The caller can leave between the moment the handler hands the
        # evaluation to its executor and the moment the evaluation starts.
        def handler():
            new_rpc_token().set()
            with cancellation_scope("s1") as scoped:
                return scoped.is_set()

        self.assertTrue(contextvars.copy_context().run(handler))

    def test_the_token_follows_a_copied_context_onto_a_thread(self):
        # How eval_service hands the evaluation to its executor.
        def handler():
            token = new_rpc_token()
            scoped = []

            def evaluation():
                with cancellation_scope("s1") as cancelled:
                    scoped.append(cancelled)

            thread = threading.Thread(
                target=contextvars.copy_context().run, args=(evaluation,))
            thread.start()
            thread.join()
            return token, scoped

        token, scoped = contextvars.copy_context().run(handler)
        self.assertEqual(len(scoped), 1)
        self.assertIs(scoped[0], token)

    def test_rpcs_do_not_share_a_token(self):
        first = contextvars.copy_context().run(new_rpc_token)
        second = contextvars.copy_context().run(new_rpc_token)
        self.assertIsNot(first, second)

    def test_without_an_rpc_every_scope_gets_a_token_of_its_own(self):
        # A run from the command line.
        with cancellation_scope("s1") as a, cancellation_scope("s1") as b:
            self.assertIsNot(a, b)
            self.assertFalse(a.is_set() or b.is_set())

    def test_cancelling_a_session_reaches_the_token_of_its_rpc(self):
        def handler():
            token = new_rpc_token()
            with cancellation_scope("s1"):
                return token, cancel_session("s1")

        token, signalled = contextvars.copy_context().run(handler)
        self.assertEqual(signalled, 1)
        self.assertTrue(token.is_set())


if __name__ == "__main__":
    unittest.main()
