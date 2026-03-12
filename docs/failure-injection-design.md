# Failure Injection System — Design & Specification

## Purpose

A **test-only fault injection framework** that allows deterministic and stochastic failure injection into production code paths, without modifying the production logic itself. The system enables:

1. **Validating exception-handling code** that would otherwise never execute during normal testing
2. **Finding latent bugs** in `except` blocks (e.g., undefined variables in f-strings that are syntactically valid but fail at runtime)
3. **Stress-testing** services with configurable random failure rates to verify resilience
4. **Driving alternative runtime code paths** from tests — the injection machinery doubles as a behavior-switch mechanism, where catching `InjectedException` triggers entirely different logic branches in production code

## Architecture Overview

The system is a **single standalone file** (`src/failure_injection.py`) with four internal classes and no external dependencies:

```
┌─────────────────────────────────────┐
│        FailureInjection             │  Context manager placed in production
│                                     │  code inside try-blocks
├─────────────────────────────────────┤
│  ExceptionInjectionQueue            │  Thread-safe FIFO queue of targeted
│                                     │  exceptions to inject
├─────────────────────────────────────┤
│  RandomFailureRate                  │  Probabilistic failure generator
│                                     │  with a single configurable rate
├─────────────────────────────────────┤
│  Restriction                        │  Targeting filter: limits which
│                                     │  class/method combos receive faults
└─────────────────────────────────────┘
```

All four are tied together through **three module-level globals**:

- `global_exception_queue` — singleton `ExceptionInjectionQueue`
- `global_failure_rate` — singleton `RandomFailureRate`
- `global_failure_restrictions` — `tuple[Restriction, ...]`, replaced atomically (no lock needed)

### Enums (self-contained in this module)

#### `InjectionTiming`

```python
class InjectionTiming(enum.Enum):
    AT_ENTRY = 0  # inject before the with-block body executes
    AT_EXIT = 1   # inject after the with-block body executes
```

### Exceptions (self-contained in this module)

#### `InjectedException`

A dedicated exception class raised by the injection system. Carries an optional `code` attribute that consuming code can use for fine-grained branching (follows the convention of `http.HTTPError.code`, `grpc.RpcError.code()`).

```python
class InjectedException(Exception):
    def __init__(self, message: str = "", code: int = 0):
        super().__init__(message)
        self.code = code
```

#### `TargetWrappedException`

Wraps an exception instance with targeting metadata (class, method) and lifecycle controls.

```python
class TargetWrappedException:
    def __init__(self, wrapped: Exception, target_class: set[str],
                 target_method: str, retries: int = 0, repeat: bool = False):
        self.wrapped = wrapped
        self.target_class = target_class
        self.target_method = target_method
        self.retries = retries   # how many times to re-queue on non-match before dropping
        self.repeat = repeat     # re-queue (via deepcopy) after a successful match+raise
```

**`retries`** controls what happens when a queued exception is popped but does **not** match the current injection point:

| `retries` value | Behavior on non-match |
|-----------------|----------------------|
| `0` (default) | **Drop immediately.** Log a warning — this is almost certainly a test setup error (wrong `target_class` or `target_method`). |
| `N > 0` | Decrement `retries` and re-queue. After `N` non-matches, drop and log a warning. |
| `-1` (infinite) | Always re-queue on non-match. Use with caution — can mask test bugs. Intended for scenarios where the injection point fires in non-deterministic order across concurrent requests. |

**`repeat`** is orthogonal — it controls what happens **after** a successful match and raise. When `True`, a `deepcopy` of the wrapper is re-inserted at the back of the queue so the same exception fires again on the next matching injection point.

## Component 1: `FailureInjection` (Context Manager)

### Role

The **injection point**. Placed inside `try` blocks in production code. Acts as a no-op when testing mode is disabled.

### Constructor

```python
FailureInjection(
    cls: type | str | set[str],       # owning class — required
    method: str,                       # method name — required
    injection_timing: InjectionTiming = InjectionTiming.AT_ENTRY,
    enabled: bool = True,              # master enable; allows caller or global config to disable
    validate: bool = False,            # verify cls/method match actual caller via sys._getframe
    suppress_logging: bool = False,
    failure_rate: RandomFailureRate | None = None,  # override global rate
)
```

### Behavior

```python
with FailureInjection(cls=type(self), method="do_thing"):
    # production code
```

- **AT_ENTRY** (default): Raises the injected exception in `__enter__`, *before* the body executes. Use when you only want to test the `except` block.
- **AT_EXIT**: Raises the injected exception in `__exit__`, *after* the body executes. Use when you want side-effects from the body to occur, or for enhanced coverage.

### Injection Priority

1. **Queued exceptions** (deterministic) — checked first. Popped from the global queue. If the target class/method matches this injection point, the wrapped exception is raised. If it does **not** match, the wrapper's `retries` counter governs what happens next:
   - `retries > 0`: decrement and re-queue for another injection point to try.
   - `retries == 0`: **drop** the exception and log a `WARNING` — this indicates the test enqueued an exception targeting a class/method that no injection point matched, which is almost certainly a test setup error.
   - `retries == -1`: always re-queue (infinite retries).
2. **Random failures** (stochastic) — checked second, only if no queued exception matched. Generates a `RuntimeError("Random Failure injected by FailureInjector")`.

### Targeting / Matching

Each `FailureInjection` instance is scoped to a `(class, method)` pair:

- `cls`: A `type`, `str`, or `set[str]` identifying the owning class(es). Internally normalized to `set[str]`.
- `method`: A `str` naming the method. If a method has multiple `try` blocks, the convention is `"method_name+1"`, `"method_name+2"`, etc.

Matching uses **suffix matching** on the method name and **set intersection** on the class name(s). This allows partial/short names to work across inheritance hierarchies.

### Guard Rails

- Only active when `enabled` is `True`. When disabled, `__enter__` and `__exit__` are complete no-ops with zero overhead.
- The `enabled` parameter allows the caller to wire this to any external config system (environment variable, feature flag, CLI arg, etc.) without the injection module depending on that config system.

### Optional: Caller Validation

When enabled (e.g., via a `validate=True` constructor parameter), `FailureInjection.__init__` can verify that the declared `cls`/`method` actually match the caller. This catches copy-paste errors where an injection point names the wrong method.

Use `sys._getframe(N)` — not `inspect.stack()` or `inspect.trace()`:

```python
def _validate_caller(self, expected_method: str, expected_classes: set[str]):
    frame = sys._getframe(2)  # skip __init__ → caller
    actual_method = frame.f_code.co_name
    actual_self = frame.f_locals.get("self")
    actual_class = type(actual_self).__name__ if actual_self else None

    # strip "+N" suffix for multi-try-block convention
    root_method = expected_method.split("+")[0]

    if root_method != actual_method:
        logger.warning(
            f"FailureInjection declares method={expected_method!r} "
            f"but caller is {actual_method!r}"
        )
    if expected_classes and actual_class and actual_class not in expected_classes:
        logger.warning(
            f"FailureInjection declares cls={expected_classes} "
            f"but caller is {actual_class!r}"
        )
```

**Why `sys._getframe`**: Despite the underscore, `_getframe` is a de facto public CPython API used by every major framework. It walks the C frame chain directly — ~100x faster than `inspect.stack()`, which constructs full `FrameInfo` objects and reads source files from disk.

**Why not `inspect.trace()`**: The original used `inspect.trace()`, which returns frames from the *current exception's traceback*. During `__init__` there is no active exception, so `trace()` returns `[]` and `[-1]` raises `IndexError`. This validation was effectively broken.

**Alternative**: A static linter/CI check that verifies injection point arguments match their enclosing class/method would achieve the same goal with zero runtime cost. This is the preferred approach if the project has CI infrastructure.

### Lifecycle: `retries` and `repeat`

These two `TargetWrappedException` attributes are orthogonal and control different phases:

**`retries`** (default `0`) — what happens when a popped exception does **not** match:
- `0`: Drop it and log `WARNING` (e.g., `"Dropping unmatched injection targeting OrderService.save — probable test setup error"`). This is the default because an unmatched exception almost always means the test specified the wrong target.
- `N > 0`: Decrement and re-queue. After N failed match attempts, drop and warn.
- `-1`: Infinite re-queue. Use for non-deterministic dispatch where the right injection point will eventually be reached.

**`repeat`** (default `False`) — what happens **after** a successful match and raise:
- `False`: The exception is consumed. One-shot.
- `True`: A `deepcopy` is re-inserted at the back of the queue so it fires again on the next matching injection point. Enables testing persistent failures across retries.

### Logging

- Controlled by a class-level `_log_level` (default: `logging.DEBUG`).
- Can be toggled via `FailureInjection.set_verbose(True/False)` for debugging.
- Individual instances can suppress logging with `suppress_logging=True`.
- Uses standard `logging` module — no custom log levels required.

### Pseudocode: Core Injection Logic

```python
def __enter__(self):
    if not self._enabled:
        return self
    if self._timing == InjectionTiming.AT_ENTRY:
        self._possibly_inject_failure()
    return self

def __exit__(self, exc_type, exc_value, exc_tb):
    if exc_type is not None:
        return False  # never suppress real exceptions
    if not self._enabled:
        return False
    if self._timing == InjectionTiming.AT_EXIT:
        self._possibly_inject_failure()
    return False  # never suppress real exceptions

def _possibly_inject_failure(self):
    to_raise = self._check_queued_exceptions()
    if to_raise is None:
        to_raise = self._check_random_failure()
    if to_raise is not None:
        raise to_raise

def _check_queued_exceptions(self) -> Exception | None:
    wrapper = global_exception_queue.next()
    if wrapper is None:
        return None

    if not isinstance(wrapper, TargetWrappedException):
        logger.warning(f"Unexpected type in queue: {type(wrapper)}. Discarding.")
        return None

    if self._matches(wrapper.target_class, wrapper.target_method):
        # --- MATCH ---
        if wrapper.repeat:
            # re-enqueue a fresh copy (back of queue) so it fires again later
            global_exception_queue.insert(copy.deepcopy(wrapper))
        logger.debug(
            f"Injecting {wrapper.wrapped!r} "
            f"into {self._class_names}.{self._method}"
        )
        return wrapper.wrapped

    # --- NO MATCH ---
    if wrapper.retries == -1:
        # infinite: always re-queue
        global_exception_queue.requeue(wrapper)
    elif wrapper.retries > 0:
        # finite: decrement and re-queue
        wrapper.retries -= 1
        global_exception_queue.requeue(wrapper)
    else:
        # retries exhausted: drop and warn
        logger.warning(
            f"Dropping unmatched injection targeting "
            f"{wrapper.target_class}.{wrapper.target_method} "
            f"(popped at {self._class_names}.{self._method}). "
            f"Probable test setup error."
        )
    return None

def _check_random_failure(self) -> Exception | None:
    if not self._failure_rate.did_failure_occur():
        return None
    if self._restrictions and not self._matches_any_restriction():
        return None
    logger.debug(f"Injecting random failure into {self._class_names}.{self._method}")
    return RuntimeError("Random failure injected by FailureInjector")

def _matches(self, target_classes: set[str], target_method: str) -> bool:
    """Suffix match on method, set intersection on class names."""
    if target_method and not self._method.endswith(target_method):
        return False
    if target_classes and self._class_names.isdisjoint(target_classes):
        return False
    return True

def _matches_any_restriction(self) -> bool:
    return any(
        self._matches(r.target_class, r.target_method)
        for r in self._restrictions
    )
```

## Component 2: `ExceptionInjectionQueue`

### Role

A **thread-safe deque** that holds `TargetWrappedException` objects waiting to be injected.

### Key Operations

| Operation | Behavior |
|-----------|----------|
| `next()` | Pop from the **right** (FIFO order). Returns `None` if empty. |
| `insert(wrapper)` | Push to the **left** (new entries go to the back). Returns queue size. |
| `requeue(wrapper)` | Push back to the **right** (front of queue). Called internally when a non-matching wrapper still has retries remaining. |
| `enqueue(exception, target_class, target_method, message, retries=0, repeat=False)` | High-level API: takes an exception class name (dotted string) or `Exception` instance, wraps it in `TargetWrappedException`, and inserts. |
| `clear()` | Empties the queue. Called at the start of tests. |
| `dump()` | Returns a human-readable list of queued exceptions (including remaining retries). |
| `size` | Property returning the current queue length. |

### Exception Resolution

When given a dotted class name string (e.g., `"myapp.exceptions.TimeoutError"`), the queue resolves it by:
1. Splitting into module path and class name
2. Looking up the module in `sys.modules` (must already be imported)
3. Getting the class via `getattr` and instantiating with the provided message

### Target Class Normalization (`normalize_target_class`)

A shared static utility used by both the queue and `FailureInjection`:

| Input | Output |
|-------|--------|
| `type` (a class) | `{ClassName}` (set with the `__name__`) |
| `str` (non-empty) | `{the_string}` |
| `str` (empty) or `None` | `set()` (no restriction — matches everything) |
| `Iterable[str]` | `set(items)` — defensively copied to a plain Python set |

## Component 3: `RandomFailureRate`

### Role

Probabilistic failure generation with a single configurable rate.

### Constructor

```python
RandomFailureRate(rate: int = 0)
```

### Rate Semantics

- Rate is an integer 0–100 representing percentage probability.
- Clamped to `[0, 100]`.
- Check: `random.randint(1, 100) <= rate` — rate=0 never fires, rate=100 always fires.
- Rate of 0 (default) means random failures are completely disabled.

### Key Methods

| Method | Behavior |
|--------|----------|
| `did_failure_occur() -> bool` | Roll the dice against the current rate. Returns `False` if rate is 0. |
| `rate` | Property to get/set the current failure rate. |

## Component 4: `Restriction`

### Role

A lightweight `(target_class: set[str], target_method: str)` pair used to **limit which injection points receive random failures**. Stored in `global_failure_restrictions`.

When restrictions are present, random failures **only fire** at injection points whose class/method match at least one restriction. This allows tests to focus random failures on specific subsystems rather than spraying them everywhere.

Thread safety is achieved via **atomic replacement** — callers set `global_failure_restrictions` to a new `tuple` rather than mutating a list in place. No lock is needed because Python's GIL makes reference assignment atomic.

## Usage Patterns

### Basic: Exception Handling Validation

Place injection points in production code, enqueue targeted exceptions from tests:

```python
# --- production code ---
def process_order(self, order):
    try:
        with FailureInjection(cls=type(self), method="process_order"):
            result = self.db.save(order)
    except Exception as e:
        self.logger.error(f"Failed to save order: {e}")
        return ErrorResponse(str(e))
    return SuccessResponse(result)

# --- test code ---
def test_process_order_handles_db_failure(self):
    global_exception_queue.enqueue(
        exception="myapp.exceptions.DatabaseError",
        target_class="OrderService",
        target_method="process_order",
        message="Connection refused",
        retries=0,  # default: drop immediately if no injection point matches
    )
    response = self.service.process_order(some_order)
    assert isinstance(response, ErrorResponse)
```

### Alternative Code Path: Return Value Modification

Catch `InjectedException` to return a degraded/null value. Simulates component failures.

```python
try:
    with FailureInjection(cls=type(self), method="setup_connection"):
        conn = ConnectionPool.connect(host, port)
except InjectedException:
    conn = None  # simulate connection not available
return conn
```

### Alternative Code Path: Response Replacement

Return an entirely different response object with specific error codes.

```python
try:
    with FailureInjection(cls=type(self), method="get_resource"):
        return self._do_get_resource(request)
except InjectedException:
    return ResourceResponse(error=ErrorCode.resource_not_found)
```

### Alternative Code Path: State Variable Modification

Set flags that alter subsequent control flow. The `with` body can be empty — the injection point exists solely to flip state.

```python
try:
    with FailureInjection(cls=type(self), method="check_stability"):
        pass
except InjectedException:
    is_unstable = True
```

### Alternative Code Path: Exception Attribute Branching

Use `InjectedException.code` to drive fine-grained error code selection.

```python
except InjectedException as e:
    response.error = error_mapping.get(e.code, DEFAULT_ERROR)
```

### Alternative Code Path: Trigger-Only Blocks

Entire code blocks that **only execute** when an exception is injected — they exist purely as test-driven alternative paths.

```python
try:
    with FailureInjection(cls=type(self), method="record_result"):
        pass
except InjectedException:
    self._record_result(keep=False, error=ErrorCode.injected)
```

### Alternative Code Path: Silent Swallow

Catch and discard the injection, allowing code to continue with uninitialized/None values. Tests downstream null-handling.

```python
try:
    with FailureInjection(cls=type(self), method="init_hardware"):
        self._device = self.setup_device(bus_id)
except InjectedException:
    pass  # _device stays None; tests downstream null handling
```

## Design Decisions & Rationale

1. **Global singletons**: The queue and failure rate are process-global because services typically run in a single Python interpreter and tests may interact via a separate channel (e.g., gRPC). The globals bridge the two.

2. **Suffix matching on method names**: Allows flexibility — you can target `"foo"` and it will match `"foo"`, `"foo+1"`, `"foo+2"`. This supports the multi-try-block naming convention.

3. **Retry-limited requeue with drop-and-warn default**: The original implementation silently re-queued every non-matching exception forever, which masked test setup errors (wrong target class or method name). The reimplementation defaults to `retries=0` — a non-matching exception is **dropped** and a `WARNING` is logged identifying the orphaned target, making misconfigured tests fail visibly. For concurrent/non-deterministic dispatch scenarios, callers can set `retries=N` or `retries=-1` (infinite) to allow the exception to wait for the right injection point.

4. **`repeat` vs `retries` are orthogonal**: `retries` governs non-match requeue attempts (how long to wait for the *right* injection point). `repeat` governs post-match behavior (re-inject the same exception again after it fires). Both can be combined: an exception with `retries=5, repeat=True` will wait up to 5 non-matches to find its target, fire, then re-enqueue a fresh copy that also has up to 5 retries.

5. **deepcopy for repeat**: Repeated exceptions are deep-copied before re-insertion to prevent mutation across injections.

6. **Caller-controlled enable**: The `enabled` parameter is passed by the caller rather than the module reading a config system. This keeps the injection module dependency-free and usable in any project.

7. **Self-contained**: All enums, exception classes, and utilities are defined within the module. No external dependencies beyond the Python standard library (`collections`, `copy`, `enum`, `logging`, `random`, `sys`, `threading`, `typing`).

## Resolved Issues from the Original Implementation

All of the following bugs from the original implementation have been fixed in the current code.

1. **Bug in `__init__` validation**: `if not cls or method is None` evaluated as `(not cls) or (method is None)` due to operator precedence. **Fixed**: separate guards `if cls is None` and `if not isinstance(method, str)` with explicit `ValueError`.

2. **Bug in `_matches_restriction`**: The `isdisjoint` check combined `and not self._suppress_logging` into the `if` condition rather than guarding just the logging. When `suppress_logging=True`, the restriction check returned `True` (match) even when classes were disjoint. **Fixed**: `_matches_any_restriction` is a pure matching function; `suppress_logging` only gates the logging call.

3. **`__exit__` returns `True` unconditionally**: This suppressed *all* exceptions raised within the `with` block, not just injected ones. **Fixed**: `__exit__` always returns `False`, allowing real exceptions to propagate.

4. **Thread safety of restrictions list**: The original used a mutable `list` without synchronization. **Fixed**: `global_failure_restrictions` is a `tuple[Restriction, ...]`; callers replace it atomically (see Component 4).

5. **Random rate boundary**: `random.randint(1, 99) <= rate` meant rate=100 had only 99% chance, not 100%. **Fixed**: uses `random.randint(1, 100) <= self._rate`.

6. **Tight coupling to external config**: The original accessed `configs().args.*` deep inside constructors. **Fixed**: config values are accepted as constructor parameters, keeping the module dependency-free.

7. **Caller validation used `inspect.trace()`**: Broken — `trace()` only returns frames during active exception handling, so `__init__` always got `[]` and `[-1]` raised `IndexError`. **Fixed**: uses `sys._getframe(2)` (see "Optional: Caller Validation" section above).
