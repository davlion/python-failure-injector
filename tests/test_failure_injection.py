"""
TDD tests for failure_injection.py
Run: python3 -m pytest tests/ or python3 -m unittest discover -s tests
"""

import copy
import sys
import os
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
import failure_injection as fi


# ---------------------------------------------------------------------------
# InjectedException
# ---------------------------------------------------------------------------
class TestInjectedException(unittest.TestCase):
    def test_default_construction(self):
        e = fi.InjectedException()
        self.assertEqual(str(e), "")
        self.assertEqual(e.code, 0)

    def test_with_message(self):
        e = fi.InjectedException("boom")
        self.assertEqual(str(e), "boom")
        self.assertEqual(e.code, 0)

    def test_with_code(self):
        e = fi.InjectedException("fail", code=42)
        self.assertEqual(str(e), "fail")
        self.assertEqual(e.code, 42)

    def test_is_exception(self):
        self.assertTrue(issubclass(fi.InjectedException, Exception))

    def test_catchable_as_exception(self):
        with self.assertRaises(Exception):
            raise fi.InjectedException("test")


# ---------------------------------------------------------------------------
# TargetWrappedException
# ---------------------------------------------------------------------------
class TestTargetWrappedException(unittest.TestCase):
    def test_default_construction(self):
        inner = ValueError("inner")
        w = fi.TargetWrappedException(
            wrapped=inner, target_class={"Foo"}, target_method="bar"
        )
        self.assertIs(w.wrapped, inner)
        self.assertEqual(w.target_class, {"Foo"})
        self.assertEqual(w.target_method, "bar")
        self.assertEqual(w.retries, 0)
        self.assertFalse(w.repeat)

    def test_with_retries_and_repeat(self):
        inner = RuntimeError("x")
        w = fi.TargetWrappedException(
            wrapped=inner,
            target_class={"A", "B"},
            target_method="do_thing",
            retries=5,
            repeat=True,
        )
        self.assertEqual(w.retries, 5)
        self.assertTrue(w.repeat)

    def test_deepcopy(self):
        inner = ValueError("copy me")
        w = fi.TargetWrappedException(
            wrapped=inner, target_class={"X"}, target_method="m", retries=3, repeat=True
        )
        w2 = copy.deepcopy(w)
        self.assertIsNot(w, w2)
        self.assertIsNot(w.wrapped, w2.wrapped)
        self.assertEqual(str(w2.wrapped), "copy me")
        self.assertEqual(w2.retries, 3)
        self.assertTrue(w2.repeat)


# ---------------------------------------------------------------------------
# ExceptionInjectionQueue
# ---------------------------------------------------------------------------
class TestExceptionInjectionQueue(unittest.TestCase):
    def setUp(self):
        self.q = fi.ExceptionInjectionQueue()

    def test_empty_next_returns_none(self):
        self.assertIsNone(self.q.next())

    def test_size_empty(self):
        self.assertEqual(self.q.size, 0)

    def test_insert_and_next_fifo(self):
        w1 = fi.TargetWrappedException(ValueError("1"), {"A"}, "m1")
        w2 = fi.TargetWrappedException(ValueError("2"), {"B"}, "m2")
        self.q.insert(w1)
        self.q.insert(w2)
        self.assertEqual(self.q.size, 2)
        # FIFO: w1 was inserted first, should come out first
        out = self.q.next()
        self.assertIs(out, w1)
        out2 = self.q.next()
        self.assertIs(out2, w2)

    def test_requeue_goes_to_front(self):
        w1 = fi.TargetWrappedException(ValueError("1"), {"A"}, "m1")
        w2 = fi.TargetWrappedException(ValueError("2"), {"B"}, "m2")
        self.q.insert(w1)
        self.q.insert(w2)
        # pop w1
        popped = self.q.next()
        self.assertIs(popped, w1)
        # requeue w1 — should come out before w2
        self.q.requeue(w1)
        self.assertIs(self.q.next(), w1)
        self.assertIs(self.q.next(), w2)

    def test_clear(self):
        self.q.insert(fi.TargetWrappedException(ValueError("x"), {"A"}, "m"))
        self.q.insert(fi.TargetWrappedException(ValueError("y"), {"B"}, "n"))
        self.assertEqual(self.q.size, 2)
        self.q.clear()
        self.assertEqual(self.q.size, 0)
        self.assertIsNone(self.q.next())

    def test_dump_empty(self):
        self.assertEqual(self.q.dump(), [])

    def test_dump_non_empty(self):
        self.q.insert(
            fi.TargetWrappedException(ValueError("x"), {"Svc"}, "do", retries=3)
        )
        result = self.q.dump()
        self.assertEqual(len(result), 1)
        self.assertIn("Svc", result[0])
        self.assertIn("do", result[0])

    def test_enqueue_with_exception_instance(self):
        exc = ValueError("direct")
        self.q.enqueue(
            exception=exc,
            target_class="MyClass",
            target_method="my_method",
            message="ignored when instance",
        )
        self.assertEqual(self.q.size, 1)
        wrapper = self.q.next()
        self.assertIsInstance(wrapper, fi.TargetWrappedException)
        self.assertIsInstance(wrapper.wrapped, ValueError)
        self.assertEqual(wrapper.target_class, {"MyClass"})
        self.assertEqual(wrapper.target_method, "my_method")

    def test_enqueue_with_dotted_string(self):
        # ValueError is in builtins, but we need a module in sys.modules
        # Use a class we know is imported
        self.q.enqueue(
            exception="builtins.ValueError",
            target_class="Foo",
            target_method="bar",
            message="from string",
        )
        wrapper = self.q.next()
        self.assertIsInstance(wrapper.wrapped, ValueError)
        self.assertEqual(str(wrapper.wrapped), "from string")

    def test_enqueue_with_dotted_string_no_module_raises(self):
        with self.assertRaises(ModuleNotFoundError):
            self.q.enqueue(
                exception="nonexistent.module.SomeError",
                target_class="X",
                target_method="y",
                message="fail",
            )

    def test_enqueue_retries_and_repeat(self):
        self.q.enqueue(
            exception=RuntimeError("r"),
            target_class="C",
            target_method="m",
            message="",
            retries=10,
            repeat=True,
        )
        wrapper = self.q.next()
        self.assertEqual(wrapper.retries, 10)
        self.assertTrue(wrapper.repeat)

    def test_enqueue_normalizes_type_to_set(self):
        class MyService:
            pass

        self.q.enqueue(
            exception=ValueError("v"),
            target_class=MyService,
            target_method="handle",
            message="",
        )
        wrapper = self.q.next()
        self.assertEqual(wrapper.target_class, {"MyService"})

    def test_enqueue_normalizes_none_to_empty_set(self):
        self.q.enqueue(
            exception=ValueError("v"),
            target_class=None,
            target_method="handle",
            message="",
        )
        wrapper = self.q.next()
        self.assertEqual(wrapper.target_class, set())

    def test_enqueue_normalizes_empty_string_to_empty_set(self):
        self.q.enqueue(
            exception=ValueError("v"),
            target_class="",
            target_method="handle",
            message="",
        )
        wrapper = self.q.next()
        self.assertEqual(wrapper.target_class, set())

    def test_enqueue_normalizes_iterable_to_set(self):
        self.q.enqueue(
            exception=ValueError("v"),
            target_class=["A", "B", "C"],
            target_method="handle",
            message="",
        )
        wrapper = self.q.next()
        self.assertEqual(wrapper.target_class, {"A", "B", "C"})

    def test_thread_safety_insert_and_next(self):
        """Concurrent inserts and pops should not lose items or crash."""
        n = 100
        inserted = []
        popped = []

        def inserter():
            for i in range(n):
                w = fi.TargetWrappedException(ValueError(str(i)), {str(i)}, "m")
                self.q.insert(w)
                inserted.append(w)

        def popper():
            for _ in range(n):
                while True:
                    w = self.q.next()
                    if w is not None:
                        popped.append(w)
                        break

        t1 = threading.Thread(target=inserter)
        t2 = threading.Thread(target=popper)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)
        self.assertEqual(len(popped), n)


# ---------------------------------------------------------------------------
# RandomFailureRate
# ---------------------------------------------------------------------------
class TestRandomFailureRate(unittest.TestCase):
    def test_default_rate_zero(self):
        r = fi.RandomFailureRate()
        self.assertEqual(r.rate, 0)

    def test_explicit_rate(self):
        r = fi.RandomFailureRate(rate=50)
        self.assertEqual(r.rate, 50)

    def test_rate_zero_never_fires(self):
        r = fi.RandomFailureRate(rate=0)
        for _ in range(1000):
            self.assertFalse(r.did_failure_occur())

    def test_rate_100_always_fires(self):
        r = fi.RandomFailureRate(rate=100)
        for _ in range(100):
            self.assertTrue(r.did_failure_occur())

    def test_rate_clamped_above_100(self):
        r = fi.RandomFailureRate(rate=200)
        self.assertEqual(r.rate, 100)

    def test_rate_clamped_below_zero(self):
        r = fi.RandomFailureRate(rate=-10)
        self.assertEqual(r.rate, 0)

    def test_rate_settable(self):
        r = fi.RandomFailureRate(rate=0)
        r.rate = 50
        self.assertEqual(r.rate, 50)

    def test_rate_50_fires_sometimes(self):
        r = fi.RandomFailureRate(rate=50)
        results = [r.did_failure_occur() for _ in range(1000)]
        # With rate=50, we'd expect roughly 500 fires. Allow wide margin.
        fires = sum(results)
        self.assertGreater(fires, 100)
        self.assertLess(fires, 900)


# ---------------------------------------------------------------------------
# Restriction
# ---------------------------------------------------------------------------
class TestRestriction(unittest.TestCase):
    def test_construction_with_string(self):
        r = fi.Restriction(target_class="MyClass", target_method="do_it")
        self.assertEqual(r.target_class, {"MyClass"})
        self.assertEqual(r.target_method, "do_it")

    def test_construction_with_type(self):
        class SomeService:
            pass

        r = fi.Restriction(target_class=SomeService, target_method="handle")
        self.assertEqual(r.target_class, {"SomeService"})

    def test_construction_with_none(self):
        r = fi.Restriction(target_class=None, target_method="any")
        self.assertEqual(r.target_class, set())


# ---------------------------------------------------------------------------
# normalize_target_class (static utility)
# ---------------------------------------------------------------------------
class TestNormalizeTargetClass(unittest.TestCase):
    def test_type_input(self):
        class Foo:
            pass

        result = fi.normalize_target_class(Foo)
        self.assertEqual(result, {"Foo"})

    def test_str_input(self):
        result = fi.normalize_target_class("Bar")
        self.assertEqual(result, {"Bar"})

    def test_empty_str_input(self):
        result = fi.normalize_target_class("")
        self.assertEqual(result, set())

    def test_none_input(self):
        result = fi.normalize_target_class(None)
        self.assertEqual(result, set())

    def test_set_input(self):
        result = fi.normalize_target_class({"A", "B"})
        self.assertEqual(result, {"A", "B"})

    def test_list_input(self):
        result = fi.normalize_target_class(["X", "Y"])
        self.assertEqual(result, {"X", "Y"})
        self.assertIsInstance(result, set)

    def test_invalid_input_raises(self):
        with self.assertRaises((TypeError, ValueError)):
            fi.normalize_target_class(123)


# ---------------------------------------------------------------------------
# FailureInjection — disabled (no-op)
# ---------------------------------------------------------------------------
class TestFailureInjectionDisabled(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_disabled_does_not_inject(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("should not fire"),
            target_class="Svc",
            target_method="method",
            message="",
        )
        body_ran = False
        with fi.FailureInjection(cls="Svc", method="method", enabled=False):
            body_ran = True
        self.assertTrue(body_ran)
        # exception should still be in the queue (never popped)
        self.assertEqual(fi.global_exception_queue.size, 1)

    def test_disabled_does_not_suppress_real_exceptions(self):
        with self.assertRaises(ValueError):
            with fi.FailureInjection(cls="X", method="y", enabled=False):
                raise ValueError("real")


# ---------------------------------------------------------------------------
# FailureInjection — AT_ENTRY timing
# ---------------------------------------------------------------------------
class TestFailureInjectionAtEntry(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_matching_exception_raised_at_entry(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("injected"),
            target_class="Svc",
            target_method="do_it",
            message="",
        )
        body_ran = False
        with self.assertRaises(fi.InjectedException) as ctx:
            with fi.FailureInjection(cls="Svc", method="do_it"):
                body_ran = True
        self.assertFalse(body_ran)  # AT_ENTRY means body never runs
        self.assertEqual(str(ctx.exception), "injected")

    def test_no_exception_body_runs_normally(self):
        body_ran = False
        with fi.FailureInjection(cls="Svc", method="do_it"):
            body_ran = True
        self.assertTrue(body_ran)


# ---------------------------------------------------------------------------
# FailureInjection — AT_EXIT timing
# ---------------------------------------------------------------------------
class TestFailureInjectionAtExit(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_matching_exception_raised_at_exit(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("at exit"),
            target_class="Svc",
            target_method="do_it",
            message="",
        )
        body_ran = False
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(
                cls="Svc",
                method="do_it",
                injection_timing=fi.InjectionTiming.AT_EXIT,
            ):
                body_ran = True
        self.assertTrue(body_ran)  # AT_EXIT means body runs first

    def test_real_exception_propagates_not_suppressed(self):
        """__exit__ must not suppress real exceptions."""
        with self.assertRaises(ValueError):
            with fi.FailureInjection(
                cls="X",
                method="y",
                injection_timing=fi.InjectionTiming.AT_EXIT,
            ):
                raise ValueError("real error")


# ---------------------------------------------------------------------------
# FailureInjection — targeting / matching
# ---------------------------------------------------------------------------
class TestFailureInjectionMatching(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_class_mismatch_does_not_inject(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("wrong class"),
            target_class="WrongClass",
            target_method="do_it",
            message="",
        )
        body_ran = False
        with fi.FailureInjection(cls="RightClass", method="do_it"):
            body_ran = True
        self.assertTrue(body_ran)

    def test_method_mismatch_does_not_inject(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("wrong method"),
            target_class="Svc",
            target_method="wrong_method",
            message="",
        )
        body_ran = False
        with fi.FailureInjection(cls="Svc", method="right_method"):
            body_ran = True
        self.assertTrue(body_ran)

    def test_suffix_matching_on_method(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("suffix"),
            target_class="Svc",
            target_method="do_it",
            message="",
        )
        # method="do_it+1" should match target_method="do_it" via suffix
        # Actually: _matches checks self._method.endswith(target_method)
        # So self._method="do_it+1" does NOT endswith "do_it"
        # But target_method="do_it" and self._method="do_it" DOES match
        # Let's test the actual suffix semantics: target="do_it" matches injection point method="do_it"
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Svc", method="do_it"):
                pass

    def test_suffix_matching_with_plus_suffix(self):
        """Target 'process' should match injection point 'process' but NOT 'process+1'
        because 'process+1'.endswith('process') is False.
        To target 'process+1' specifically, use target_method='process+1'."""
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("specific"),
            target_class="Svc",
            target_method="process+1",
            message="",
        )
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Svc", method="process+1"):
                pass

    def test_class_set_intersection(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("set match"),
            target_class={"Alpha", "Beta"},
            target_method="go",
            message="",
        )
        # Injection point has cls={"Beta", "Gamma"} — intersection with {"Alpha","Beta"} is {"Beta"}
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls={"Beta", "Gamma"}, method="go"):
                pass

    def test_empty_target_class_matches_everything(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("wildcard"),
            target_class=None,  # normalizes to set() — no restriction
            target_method="handle",
            message="",
        )
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="AnyClass", method="handle"):
                pass

    def test_empty_target_method_matches_everything(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("wildcard method"),
            target_class="Svc",
            target_method="",
            message="",
        )
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Svc", method="any_method"):
                pass

    def test_cls_as_type_normalized(self):
        class MyService:
            pass

        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("type cls"),
            target_class="MyService",
            target_method="run",
            message="",
        )
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls=MyService, method="run"):
                pass


# ---------------------------------------------------------------------------
# FailureInjection — retries (non-match behavior)
# ---------------------------------------------------------------------------
class TestFailureInjectionRetries(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_retries_zero_drops_on_mismatch(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("drop me"),
            target_class="Target",
            target_method="target_method",
            message="",
            retries=0,
        )
        # This injection point doesn't match
        with fi.FailureInjection(cls="Other", method="other_method"):
            pass
        # Exception should have been dropped
        self.assertEqual(fi.global_exception_queue.size, 0)

    def test_retries_zero_logs_warning(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("warn me"),
            target_class="Target",
            target_method="target_method",
            message="",
            retries=0,
        )
        with self.assertLogs("failure_injection", level="WARNING") as cm:
            with fi.FailureInjection(cls="Other", method="other_method"):
                pass
        self.assertTrue(any("Dropping" in msg or "unmatched" in msg.lower() for msg in cm.output))

    def test_retries_n_decrements_and_requeues(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("retry me"),
            target_class="Target",
            target_method="target_method",
            message="",
            retries=3,
        )
        # Miss 1
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        self.assertEqual(fi.global_exception_queue.size, 1)
        # Check retries decremented
        wrapper = fi.global_exception_queue.next()
        self.assertEqual(wrapper.retries, 2)
        # Put it back for the next test step
        fi.global_exception_queue.requeue(wrapper)

    def test_retries_n_eventually_drops(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("will drop"),
            target_class="Target",
            target_method="target_method",
            message="",
            retries=2,
        )
        # Miss 1 (retries 2 -> 1)
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        # Miss 2 (retries 1 -> 0)
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        # Miss 3 (retries 0 -> drop)
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        self.assertEqual(fi.global_exception_queue.size, 0)

    def test_retries_minus_one_infinite_requeue(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("forever"),
            target_class="Target",
            target_method="target_method",
            message="",
            retries=-1,
        )
        # Miss 50 times
        for _ in range(50):
            with fi.FailureInjection(cls="Wrong", method="wrong"):
                pass
        # Still in queue
        self.assertEqual(fi.global_exception_queue.size, 1)
        # Now match it
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Target", method="target_method"):
                pass

    def test_retries_with_eventual_match(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("find me"),
            target_class="Target",
            target_method="do_it",
            message="",
            retries=5,
        )
        # Miss twice
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        with fi.FailureInjection(cls="Wrong", method="wrong"):
            pass
        # Now match
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Target", method="do_it"):
                pass
        self.assertEqual(fi.global_exception_queue.size, 0)


# ---------------------------------------------------------------------------
# FailureInjection — repeat (post-match behavior)
# ---------------------------------------------------------------------------
class TestFailureInjectionRepeat(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()

    def test_repeat_false_consumed_after_match(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("once"),
            target_class="Svc",
            target_method="go",
            message="",
            repeat=False,
        )
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Svc", method="go"):
                pass
        # Queue should be empty — consumed
        self.assertEqual(fi.global_exception_queue.size, 0)

    def test_repeat_true_requeued_after_match(self):
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("again"),
            target_class="Svc",
            target_method="go",
            message="",
            repeat=True,
        )
        # Fire it 3 times
        for _ in range(3):
            with self.assertRaises(fi.InjectedException):
                with fi.FailureInjection(cls="Svc", method="go"):
                    pass
        # Should still be in queue
        self.assertEqual(fi.global_exception_queue.size, 1)

    def test_repeat_deepcopies(self):
        """Each repeat should be a fresh copy, not the same object."""
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("copy"),
            target_class="Svc",
            target_method="go",
            message="",
            repeat=True,
        )
        caught = []
        for _ in range(3):
            try:
                with fi.FailureInjection(cls="Svc", method="go"):
                    pass
            except fi.InjectedException as e:
                caught.append(e)
        # All should be different objects
        self.assertEqual(len(caught), 3)
        for i in range(len(caught)):
            for j in range(i + 1, len(caught)):
                self.assertIsNot(caught[i], caught[j])

    def test_repeat_with_retries_combined(self):
        """repeat=True + retries=2: fires on match, re-enqueued copy also has retries."""
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("combo"),
            target_class="Svc",
            target_method="go",
            message="",
            retries=2,
            repeat=True,
        )
        # Match and fire
        with self.assertRaises(fi.InjectedException):
            with fi.FailureInjection(cls="Svc", method="go"):
                pass
        # Re-enqueued copy should exist
        self.assertEqual(fi.global_exception_queue.size, 1)
        # The copy should still have retries
        wrapper = fi.global_exception_queue.next()
        self.assertEqual(wrapper.retries, 2)


# ---------------------------------------------------------------------------
# FailureInjection — random failures
# ---------------------------------------------------------------------------
class TestFailureInjectionRandomFailure(unittest.TestCase):
    def setUp(self):
        fi.global_exception_queue.clear()
        self._orig_rate = fi.global_failure_rate.rate
        fi.global_failure_rate.rate = 0

    def tearDown(self):
        fi.global_failure_rate.rate = self._orig_rate
        fi.global_failure_restrictions = ()

    def test_random_failure_at_rate_100(self):
        fi.global_failure_rate.rate = 100
        with self.assertRaises(RuntimeError) as ctx:
            with fi.FailureInjection(cls="Svc", method="go"):
                pass
        self.assertIn("Random failure", str(ctx.exception))

    def test_random_failure_at_rate_0(self):
        fi.global_failure_rate.rate = 0
        # Should not raise
        with fi.FailureInjection(cls="Svc", method="go"):
            pass

    def test_queued_exception_takes_priority_over_random(self):
        fi.global_failure_rate.rate = 100
        fi.global_exception_queue.enqueue(
            exception=fi.InjectedException("queued wins"),
            target_class="Svc",
            target_method="go",
            message="",
        )
        with self.assertRaises(fi.InjectedException) as ctx:
            with fi.FailureInjection(cls="Svc", method="go"):
                pass
        self.assertEqual(str(ctx.exception), "queued wins")

    def test_random_failure_with_override_rate(self):
        fi.global_failure_rate.rate = 0  # global is off
        local_rate = fi.RandomFailureRate(rate=100)
        with self.assertRaises(RuntimeError):
            with fi.FailureInjection(cls="Svc", method="go", failure_rate=local_rate):
                pass

    def test_random_failure_blocked_by_restrictions(self):
        fi.global_failure_rate.rate = 100
        fi.global_failure_restrictions = (
            fi.Restriction(target_class="Other", target_method="other"),
        )
        # "Svc.go" does not match the restriction, so random failure should not fire
        with fi.FailureInjection(cls="Svc", method="go"):
            pass

    def test_random_failure_allowed_by_matching_restriction(self):
        fi.global_failure_rate.rate = 100
        fi.global_failure_restrictions = (
            fi.Restriction(target_class="Svc", target_method="go"),
        )
        with self.assertRaises(RuntimeError):
            with fi.FailureInjection(cls="Svc", method="go"):
                pass

    def test_no_restrictions_means_random_failure_unrestricted(self):
        fi.global_failure_rate.rate = 100
        fi.global_failure_restrictions = ()
        with self.assertRaises(RuntimeError):
            with fi.FailureInjection(cls="Svc", method="go"):
                pass


# ---------------------------------------------------------------------------
# FailureInjection — __exit__ does not suppress real exceptions
# ---------------------------------------------------------------------------
class TestFailureInjectionExitBehavior(unittest.TestCase):
    def test_real_exception_propagates_at_entry(self):
        with self.assertRaises(TypeError):
            with fi.FailureInjection(cls="X", method="y"):
                raise TypeError("real")

    def test_real_exception_propagates_at_exit(self):
        with self.assertRaises(TypeError):
            with fi.FailureInjection(
                cls="X", method="y", injection_timing=fi.InjectionTiming.AT_EXIT
            ):
                raise TypeError("real")


# ---------------------------------------------------------------------------
# FailureInjection — constructor validation
# ---------------------------------------------------------------------------
class TestFailureInjectionConstructorValidation(unittest.TestCase):
    def test_cls_required(self):
        with self.assertRaises((TypeError, ValueError)):
            fi.FailureInjection(cls=None, method="m")

    def test_method_required(self):
        with self.assertRaises((TypeError, ValueError)):
            fi.FailureInjection(cls="C", method=None)

    def test_method_must_be_string(self):
        with self.assertRaises((TypeError, ValueError)):
            fi.FailureInjection(cls="C", method=123)


# ---------------------------------------------------------------------------
# FailureInjection — caller validation (validate=True)
# ---------------------------------------------------------------------------
class TestCallerValidation(unittest.TestCase):
    def test_validate_correct_caller_no_warning(self):
        """When cls and method match the actual caller, no warning."""

        class FakeService:
            def do_work(self):
                with fi.FailureInjection(
                    cls=type(self), method="do_work", validate=True
                ):
                    pass

        svc = FakeService()
        with self.assertNoLogs("failure_injection", level="WARNING"):
            svc.do_work()

    def test_validate_wrong_method_logs_warning(self):
        """When method doesn't match caller, should log warning."""

        class FakeService:
            def actual_method(self):
                with fi.FailureInjection(
                    cls=type(self), method="wrong_name", validate=True
                ):
                    pass

        svc = FakeService()
        with self.assertLogs("failure_injection", level="WARNING") as cm:
            svc.actual_method()
        self.assertTrue(any("wrong_name" in msg for msg in cm.output))

    def test_validate_wrong_class_logs_warning(self):
        """When cls doesn't match caller's class, should log warning."""

        class RealService:
            def do_work(self):  # must be 'self' for _getframe to find it
                with fi.FailureInjection(
                    cls="WrongClassName", method="do_work", validate=True
                ):
                    pass

        svc = RealService()
        with self.assertLogs("failure_injection", level="WARNING") as cm:
            svc.do_work()
        self.assertTrue(any("WrongClassName" in msg for msg in cm.output))

    def test_validate_plus_suffix_stripped(self):
        """method='do_work+1' should validate against caller 'do_work'."""

        class FakeService:
            def do_work(self):
                with fi.FailureInjection(
                    cls=type(self), method="do_work+1", validate=True
                ):
                    pass

        svc = FakeService()
        with self.assertNoLogs("failure_injection", level="WARNING"):
            svc.do_work()


# ---------------------------------------------------------------------------
# InjectionTiming enum
# ---------------------------------------------------------------------------
class TestInjectionTiming(unittest.TestCase):
    def test_values(self):
        self.assertEqual(fi.InjectionTiming.AT_ENTRY.value, 0)
        self.assertEqual(fi.InjectionTiming.AT_EXIT.value, 1)

    def test_enum_members(self):
        self.assertIn("AT_ENTRY", fi.InjectionTiming.__members__)
        self.assertIn("AT_EXIT", fi.InjectionTiming.__members__)


# ---------------------------------------------------------------------------
# Module-level globals exist
# ---------------------------------------------------------------------------
class TestModuleGlobals(unittest.TestCase):
    def test_global_exception_queue_exists(self):
        self.assertIsInstance(fi.global_exception_queue, fi.ExceptionInjectionQueue)

    def test_global_failure_rate_exists(self):
        self.assertIsInstance(fi.global_failure_rate, fi.RandomFailureRate)

    def test_global_failure_restrictions_exists(self):
        self.assertIsInstance(fi.global_failure_restrictions, tuple)


if __name__ == "__main__":
    unittest.main()
