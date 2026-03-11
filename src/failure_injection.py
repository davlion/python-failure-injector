"""
Failure Injection System — a test-only fault injection framework.

Allows deterministic and stochastic failure injection into production code paths
without modifying the production logic itself. Self-contained, no external dependencies.

See docs/failure-injection-design.md for full specification.
"""

from __future__ import annotations

import collections
import copy
import enum
import logging
import random
import sys
import threading
import typing

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class InjectionTiming(enum.Enum):
    AT_ENTRY = 0
    AT_EXIT = 1


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------
class InjectedException(Exception):
    def __init__(self, message: str = "", code: int = 0):
        super().__init__(message)
        self.code = code


class TargetWrappedException:
    def __init__(
        self,
        wrapped: Exception,
        target_class: set[str],
        target_method: str,
        retries: int = 0,
        repeat: bool = False,
    ):
        self.wrapped = wrapped
        self.target_class = target_class
        self.target_method = target_method
        self.retries = retries
        self.repeat = repeat

    def __repr__(self) -> str:
        repeat_str = " Repeat" if self.repeat else ""
        retries_str = f" retries={self.retries}" if self.retries != 0 else ""
        return (
            f"TargetWrappedException({self.wrapped!r} -> "
            f"{self.target_class}.{self.target_method}"
            f"{retries_str}{repeat_str})"
        )


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def normalize_target_class(
    target_class: type | str | set[str] | typing.Iterable[str] | None,
) -> set[str]:
    if isinstance(target_class, type):
        return {target_class.__name__}
    if isinstance(target_class, str):
        if target_class:
            return {target_class}
        return set()
    if target_class is None:
        return set()
    if isinstance(target_class, typing.Iterable):
        items = set(target_class)
        for item in items:
            if not isinstance(item, str):
                raise TypeError(
                    f"Target class iterable must contain only strings, got {type(item)}"
                )
        return items
    raise TypeError(
        f"target_class must be a type, str, None, or Iterable[str], "
        f"got {type(target_class)}"
    )


# ---------------------------------------------------------------------------
# ExceptionInjectionQueue
# ---------------------------------------------------------------------------
class ExceptionInjectionQueue:
    def __init__(self):
        self._deque: collections.deque[TargetWrappedException] = collections.deque()
        self._lock = threading.Lock()

    def next(self) -> TargetWrappedException | None:
        with self._lock:
            if self._deque:
                return self._deque.pop()
        return None

    def insert(self, wrapper: TargetWrappedException) -> int:
        with self._lock:
            self._deque.appendleft(wrapper)
            return len(self._deque)

    def requeue(self, wrapper: TargetWrappedException) -> None:
        with self._lock:
            self._deque.append(wrapper)

    def enqueue(
        self,
        exception: str | Exception,
        target_class: type | str | set[str] | typing.Iterable[str] | None,
        target_method: str,
        message: str,
        retries: int = 0,
        repeat: bool = False,
    ) -> None:
        if isinstance(exception, str):
            exc_instance = self._resolve_dotted_name(exception, message)
        elif isinstance(exception, Exception):
            exc_instance = copy.deepcopy(exception)
        else:
            raise TypeError(
                f"exception must be a str or Exception, got {type(exception)}"
            )

        normalized_class = normalize_target_class(target_class)
        wrapper = TargetWrappedException(
            wrapped=exc_instance,
            target_class=normalized_class,
            target_method=target_method,
            retries=retries,
            repeat=repeat,
        )
        self.insert(wrapper)

    def clear(self) -> None:
        with self._lock:
            self._deque.clear()

    def dump(self) -> list[str]:
        with self._lock:
            return [repr(item) for item in self._deque]

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._deque)

    @staticmethod
    def _resolve_dotted_name(dotted_name: str, message: str) -> Exception:
        mod_name, class_name = dotted_name.rsplit(".", 1)
        mod = sys.modules.get(mod_name)
        if mod is None:
            raise ModuleNotFoundError(
                f"No module currently imported named '{mod_name}'"
            )
        exc_class = getattr(mod, class_name)
        if message:
            return exc_class(message)
        return exc_class()


# ---------------------------------------------------------------------------
# RandomFailureRate
# ---------------------------------------------------------------------------
class RandomFailureRate:
    def __init__(self, rate: int = 0):
        self._rate = self._clamp(rate)

    @property
    def rate(self) -> int:
        return self._rate

    @rate.setter
    def rate(self, value: int) -> None:
        self._rate = self._clamp(value)

    def did_failure_occur(self) -> bool:
        if self._rate <= 0:
            return False
        return random.randint(1, 100) <= self._rate

    @staticmethod
    def _clamp(value: int) -> int:
        return min(100, max(0, int(value)))


# ---------------------------------------------------------------------------
# Restriction
# ---------------------------------------------------------------------------
class Restriction:
    def __init__(
        self,
        target_class: type | str | set[str] | typing.Iterable[str] | None,
        target_method: str,
    ):
        self.target_class = normalize_target_class(target_class)
        self.target_method = target_method


# ---------------------------------------------------------------------------
# Module-level globals
# ---------------------------------------------------------------------------
global_exception_queue = ExceptionInjectionQueue()
global_failure_rate = RandomFailureRate()
global_failure_restrictions: tuple[Restriction, ...] = ()


# ---------------------------------------------------------------------------
# FailureInjection (Context Manager)
# ---------------------------------------------------------------------------
class FailureInjection:
    _log_level = logging.DEBUG

    def __init__(
        self,
        cls: type | str | set[str],
        method: str,
        injection_timing: InjectionTiming = InjectionTiming.AT_ENTRY,
        enabled: bool = True,
        validate: bool = False,
        suppress_logging: bool = False,
        failure_rate: RandomFailureRate | None = None,
    ):
        if cls is None:
            raise ValueError("cls must not be None")
        if not isinstance(method, str):
            raise ValueError(f"method must be a str, got {type(method)}")

        self._class_names = normalize_target_class(cls)
        self._method = method
        self._timing = injection_timing
        self._enabled = enabled
        self._suppress_logging = suppress_logging
        self._failure_rate = failure_rate or global_failure_rate

        if validate and enabled:
            self._validate_caller(method, self._class_names)

    @classmethod
    def set_verbose(cls, state: bool) -> None:
        if state:
            cls._log_level = logging.INFO
        else:
            cls._log_level = logging.DEBUG

    def _validate_caller(
        self, expected_method: str, expected_classes: set[str]
    ) -> None:
        try:
            frame = sys._getframe(2)
        except ValueError:
            return
        actual_method = frame.f_code.co_name
        actual_self = frame.f_locals.get("self")
        actual_class = type(actual_self).__name__ if actual_self else None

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

    def __enter__(self):
        if not self._enabled:
            return self
        if self._timing == InjectionTiming.AT_ENTRY:
            self._possibly_inject_failure()
        return self

    def __exit__(self, exc_type, exc_value, exc_tb):
        if exc_type is not None:
            return False
        if not self._enabled:
            return False
        if self._timing == InjectionTiming.AT_EXIT:
            self._possibly_inject_failure()
        return False

    def _possibly_inject_failure(self) -> None:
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
            logger.warning(
                f"Unexpected type in queue: {type(wrapper)}. Discarding."
            )
            return None

        if self._matches(wrapper.target_class, wrapper.target_method):
            if wrapper.repeat:
                global_exception_queue.insert(copy.deepcopy(wrapper))
            if not self._suppress_logging:
                logger.log(
                    self._log_level,
                    f"Injecting {wrapper.wrapped!r} "
                    f"into {self._class_names}.{self._method}",
                )
            return wrapper.wrapped

        # No match — handle retries
        if wrapper.retries == -1:
            global_exception_queue.requeue(wrapper)
        elif wrapper.retries > 0:
            wrapper.retries -= 1
            global_exception_queue.requeue(wrapper)
        else:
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
        restrictions = global_failure_restrictions
        if restrictions and not self._matches_any_restriction(restrictions):
            return None
        if not self._suppress_logging:
            logger.log(
                self._log_level,
                f"Injecting random failure into {self._class_names}.{self._method}",
            )
        return RuntimeError("Random failure injected by FailureInjector")

    def _matches(self, target_classes: set[str], target_method: str) -> bool:
        if target_method and not self._method.endswith(target_method):
            return False
        if target_classes and self._class_names.isdisjoint(target_classes):
            return False
        return True

    def _matches_any_restriction(
        self, restrictions: tuple[Restriction, ...]
    ) -> bool:
        return any(
            self._matches(r.target_class, r.target_method) for r in restrictions
        )
