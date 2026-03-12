# Failure Injection — Usage Guide

A test-only fault injection framework for validating exception-handling code without modifying production logic.

---

## Introduction

`failure_injection.py` is a single-file, zero-dependency module. You place `FailureInjection` context managers inside `try` blocks in production code; they are complete no-ops unless a test has enqueued an exception or enabled a random failure rate.

Two injection modes:

- **Deterministic** — enqueue a specific exception targeting a class/method; it fires exactly once at the matching injection point.
- **Stochastic** — set a global failure rate (0–100%) that randomly fires `RuntimeError` at any injection point.

---

## Quickstart

**1. Add an injection point in production code:**

```python
from failure_injection import FailureInjection, InjectedException

class OrderService:
    def process_order(self, order):
        try:
            with FailureInjection(cls=type(self), method="process_order"):
                result = self.db.save(order)
        except InjectedException:
            return InjectedErrorResponse("simulated failure")
        except Exception as e:
            return ErrorResponse(str(e))
        return SuccessResponse(result)
```

**2. Write the test:**

```python
import unittest
from failure_injection import global_exception_queue, InjectedException

class TestOrderService(unittest.TestCase):
    def setUp(self):
        global_exception_queue.clear()

    def tearDown(self):
        global_exception_queue.clear()

    def test_handles_db_failure(self):
        global_exception_queue.enqueue(
            exception=InjectedException("simulated"),
            target_class="OrderService",
            target_method="process_order",
            message="",
        )
        response = OrderService().process_order(some_order)
        self.assertIsInstance(response, InjectedErrorResponse)
```

---

## Detailed Examples

### Targeting by class and method

`cls` accepts a `type`, `str`, or `set[str]`. Matching uses suffix logic on method names and set intersection on class names, so you can target multiple classes or use `None`/`""` as a wildcard.

```python
# Exact string
global_exception_queue.enqueue(exception=ValueError("x"), target_class="OrderService",
                                target_method="process_order", message="")

# Type object (uses __name__)
global_exception_queue.enqueue(exception=ValueError("x"), target_class=OrderService,
                                target_method="process_order", message="")

# Wildcard class — matches any injection point with this method
global_exception_queue.enqueue(exception=ValueError("x"), target_class=None,
                                target_method="process_order", message="")
```

See: `TestFailureInjectionMatching` in [`tests/test_failure_injection.py`](../tests/test_failure_injection.py)

### Multiple try-blocks in one method

Use the `+N` suffix convention to distinguish injection points in the same method:

```python
def do_work(self):
    try:
        with FailureInjection(cls=type(self), method="do_work+1"):
            self.step_one()
    except InjectedException:
        self.metrics.record_injected("step_one")
    except Exception as e:
        self.metrics.record_error("step_one", e)

    try:
        with FailureInjection(cls=type(self), method="do_work+2"):
            self.step_two()
    except InjectedException:
        self.metrics.record_injected("step_two")
    except Exception as e:
        self.metrics.record_error("step_two", e)
```

Target `"do_work+2"` specifically, or target `"do_work"` to match any injection point whose method string ends with `"do_work"` — which will only match `"do_work"` itself, not `"do_work+1"` or `"do_work+2"`.

### Injection timing: AT_ENTRY vs AT_EXIT

- `AT_ENTRY` (default) — raises before the body executes. Tests the `except` block only.
- `AT_EXIT` — raises after the body executes. Body side-effects occur; use for coverage of cleanup paths.

```python
with FailureInjection(cls=type(self), method="save",
                      injection_timing=InjectionTiming.AT_EXIT):
    result = self.db.save(record)   # runs; exception fires after
```

See: `TestFailureInjectionAtEntry`, `TestFailureInjectionAtExit`

### Retries — waiting for the right injection point

`retries` controls what happens when a queued exception is popped at a non-matching injection point:

| `retries` | Behavior |
|-----------|----------|
| `0` (default) | Drop and log `WARNING` — almost always a test setup error. |
| `N > 0` | Decrement and re-queue; drop after N misses. |
| `-1` | Re-queue indefinitely — for non-deterministic dispatch. |

```python
global_exception_queue.enqueue(
    exception=InjectedException("retry"),
    target_class="Svc", target_method="do_it",
    message="", retries=5,
)
```

See: `TestFailureInjectionRetries`

### Repeat — persistent failures across retries

`repeat=True` deep-copies and re-enqueues the exception after each successful match, so it fires on every subsequent call:

```python
global_exception_queue.enqueue(
    exception=InjectedException("always fails"),
    target_class="Svc", target_method="fetch",
    message="", repeat=True,
)
```

See: `TestFailureInjectionRepeat`

### Random failures

Set a global rate (0–100%) to stress-test resilience. Optionally restrict which injection points are eligible:

```python
import unittest
from failure_injection import global_failure_rate, global_failure_restrictions, Restriction

class TestStorageResilience(unittest.TestCase):
    def setUp(self):
        global_failure_rate.rate = 20  # 20% chance at matching injection points
        global_failure_restrictions = (
            Restriction(target_class="StorageService", target_method=""),
        )

    def tearDown(self):
        global_failure_rate.rate = 0
        global_failure_restrictions = ()

    def test_survives_random_storage_failures(self):
        ...
```

See: `TestFailureInjectionRandomFailure`

### Per-instance rate override

Pass a `RandomFailureRate` directly to override the global rate for one injection point:

```python
local_rate = RandomFailureRate(rate=100)
with FailureInjection(cls=type(self), method="send", failure_rate=local_rate):
    self._send(payload)
```

### Using `InjectedException.code` for branching

Enqueue an `InjectedException` with a `code` to drive fine-grained error selection:

```python
# test
global_exception_queue.enqueue(
    exception=InjectedException("not found", code=404),
    target_class="ResourceService", target_method="get", message="",
)

# production
try:
    with FailureInjection(cls=type(self), method="get"):
        return self._fetch(key)
except InjectedException as e:
    return ErrorResponse(error_mapping.get(e.code, DEFAULT_ERROR))
```

### Caller validation (optional)

Pass `validate=True` to log a `WARNING` if the declared `cls`/`method` don't match the actual calling frame — catches copy-paste errors where an injection point names the wrong class or method.

```python
class PaymentService:
    def charge(self, amount):
        try:
            with FailureInjection(cls=type(self), method="charge", validate=True):
                return self._gateway.charge(amount)
        except InjectedException:
            return InjectedChargeResponse(amount)
        except Exception as e:
            return ChargeErrorResponse(str(e))
```

If `validate=True` is set and the method name or class name don't match the actual caller, a warning is logged at construction time:

```
WARNING failure_injection: FailureInjection declares method='charge' but caller is 'process_payment'
```

No exception is raised — validation is advisory only.

---

For full API details and design rationale, see [`docs/failure-injection-design.md`](failure-injection-design.md).
For executable examples of every feature, see [`tests/test_failure_injection.py`](../tests/test_failure_injection.py).
