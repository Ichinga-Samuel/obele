"""Signal/hook system for model lifecycle events.

Provides a lightweight publish-subscribe mechanism for decoupled
model lifecycle logic:

    from obele import pre_save, post_save, receiver

    @receiver(pre_save, sender=User)
    def hash_password(sender, instance, **kwargs):
        if 'password' in instance.dirty_fields:
            instance.password = bcrypt.hash(instance.password)

    @receiver(post_save)
    def log_save(sender, instance, created, **kwargs):
        print(f"{'Created' if created else 'Updated'} {sender.__name__} pk={instance.pk}")
"""

from __future__ import annotations

import threading
import weakref
from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
	from .model import Model

_Receiver = Callable[..., Any]


def _resolve_receiver(receiver: Any) -> _Receiver | None:
	"""Resolve a stored strong or weak receiver reference."""
	return receiver() if isinstance(receiver, weakref.ReferenceType) else receiver


def _same_receiver(left: _Receiver, right: _Receiver) -> bool:
	"""Compare callables, including separately-created bound-method objects."""
	if left is right:
		return True
	left_self = getattr(left, "__self__", None)
	left_func = getattr(left, "__func__", None)
	return left_self is not None and left_self is getattr(right, "__self__", None) and left_func is getattr(right, "__func__", None)


class Signal:
	"""A signal that receivers can connect to and that senders can emit.

	Thread-safe and supports optional sender filtering.

	Args:
	    name: Human-readable signal name (used in `repr`).
	    providing_args: Documentation-only list of keyword argument names
	        that `send` will provide to receivers.
	"""

	__slots__ = ("name", "providing_args", "_receivers", "_lock")

	def __init__(self, name: str = "", providing_args: list[str] | None = None) -> None:
		"""Create an empty signal with no connected receivers."""
		self.name = name
		self.providing_args = providing_args or []
		self._receivers: dict[Any, list[_Receiver]] = defaultdict(list)
		self._lock = threading.Lock()

	def connect(self, receiver: _Receiver, *, sender: type[Model] | None = None, weak: bool = False) -> None:
		"""Register `receiver` to be called when this signal is sent.

		Args:
		    receiver: Callable `(sender, instance, **kwargs) -> None`.
		    sender: If given, only calls from this specific model class
		        trigger the receiver.  `None` means all senders.
		    weak: If `True`, store a weak reference so the receiver
		        can be garbage-collected without explicit disconnect.
		"""
		key = id(sender) if sender is not None else None
		if weak:
			ref = weakref.WeakMethod(receiver) if hasattr(receiver, "__self__") else weakref.ref(receiver)
			fn = ref
		else:
			fn = receiver
		with self._lock:
			self._receivers[key].append(fn)

	def disconnect(self, receiver: _Receiver, *, sender: type[Model] | None = None) -> bool:
		"""Remove a previously connected receiver.  Returns `True` if found."""
		key = id(sender) if sender is not None else None
		with self._lock:
			receivers = self._receivers.get(key, [])
			for i in range(len(receivers) - 1, -1, -1):
				resolved = _resolve_receiver(receivers[i])
				if resolved is None:
					receivers.pop(i)
				elif _same_receiver(resolved, receiver):
					receivers.pop(i)
					return True
		return False

	def send(self, sender: type[Model], **kwargs: Any) -> list[tuple[_Receiver, Any]]:
		"""Emit this signal.  Returns `[(receiver, return_value), ...]`.

		Calls all receivers registered for the specific `sender` **and**
		all receivers registered without a sender filter.
		"""
		responses: list[tuple[_Receiver, Any]] = []
		with self._lock:
			# Global receivers (sender=None) + sender-specific receivers
			to_call = list(self._receivers.get(None, []))
			sender_key = id(sender)
			to_call.extend(self._receivers.get(sender_key, []))

		for fn in to_call:
			resolved = _resolve_receiver(fn)
			if resolved is None:
				continue  # Weak ref was collected
			result = resolved(sender, **kwargs)
			responses.append((resolved, result))
		return responses

	def has_receivers(self, sender: type[Model] | None = None) -> bool:
		"""Return `True` if any receivers are connected."""
		with self._lock:
			keys = list(self._receivers) if sender is None else [None, id(sender)]
			for key in keys:
				receivers = self._receivers.get(key, [])
				receivers[:] = [stored for stored in receivers if _resolve_receiver(stored) is not None]
				if receivers:
					return True
			return False

	def __repr__(self) -> str:
		"""Return a debug representation with the total receiver count."""
		with self._lock:
			total = sum(1 for receivers in self._receivers.values() for stored in receivers if _resolve_receiver(stored) is not None)
		return f"<Signal {self.name!r} receivers={total}>"


pre_save = Signal("pre_save", providing_args=["instance", "created"])
post_save = Signal("post_save", providing_args=["instance", "created"])
pre_delete = Signal("pre_delete", providing_args=["instance"])
post_delete = Signal("post_delete", providing_args=["instance"])
pre_create = Signal("pre_create", providing_args=["instance"])
post_create = Signal("post_create", providing_args=["instance"])


def receiver(signal: Signal | list[Signal], *, sender: type[Model] | None = None) -> Callable[[_Receiver], _Receiver]:
	"""Decorator to connect a function to one or more signals:

	@receiver(post_save, sender=User)
	def on_user_saved(sender, instance, created, **kwargs):
	    ...

	@receiver([pre_save, pre_delete])
	def audit_all(sender, instance, **kwargs):
	    ...
	"""
	signals = signal if isinstance(signal, (list, tuple)) else [signal]

	def decorator(fn: _Receiver) -> _Receiver:
		"""Connect `fn` to each target signal and return it unchanged."""
		for sig in signals:
			sig.connect(fn, sender=sender)
		return fn

	return decorator


__all__ = ["Signal", "pre_save", "post_save", "pre_delete", "post_delete", "pre_create", "post_create", "receiver"]
