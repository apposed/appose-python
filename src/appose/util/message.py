# Appose: multi-language interprocess cooperation with shared memory.
# Copyright (C) 2023 - 2026 Appose developers.
# SPDX-License-Identifier: BSD-2-Clause

"""
Utility functions for encoding and decoding messages.
"""

from __future__ import annotations

import json
import math
import numbers
import sys
from typing import Any, Callable

Args = dict[str, Any]

_encoders: dict[type, tuple[str, Any]] = {}
_decoders: dict[str, Any] = {}


def register(
    obj_type: type,
    appose_type: str,
    encoder: Callable[[Any], Any],
    decoder: Callable[[Any], Any],
) -> None:
    """
    Register encoder and decoder functions for a custom Appose type.

    When encoding, if an object is an instance of ``obj_type``, ``encoder``
    is called with the object and its return value is wrapped as
    ``{"appose_type": appose_type, "data": <encoded>}``.

    When decoding, if a JSON object has the given ``appose_type``, ``decoder``
    is called with the ``"data"`` field value and should return the
    reconstructed Python object.

    :param obj_type: The Python type to encode.
    :param appose_type: The ``appose_type`` string used on the wire.
    :param encoder: Callable ``(obj) -> JSON-compatible value``.
    :param decoder: Callable ``(data) -> obj``.
    """
    register_encoder(obj_type, appose_type, encoder)
    _decoders[appose_type] = decoder


def register_encoder(obj_type: type, appose_type: str, encoder) -> None:
    """
    Register an encoder function for a custom Appose type, without a decoder.

    This allows several Python types to encode as the same ``appose_type``,
    which decodes as whatever the decoder registered for it produces.

    :param obj_type: The Python type to encode.
    :param appose_type: The ``appose_type`` string used on the wire.
    :param encoder: Callable ``(obj) -> JSON-compatible value``.
    """
    _encoders[obj_type] = (appose_type, encoder)


# Flag indicating whether this process is running as an Appose worker.
# Set to True by python_worker.Worker.__init__().
_worker_mode = False

# Counter for auto-generated proxy variable names.
_proxy_counter = 0

# Reference to the worker instance, needed for auto-exporting.
_worker_instance = None


def encode(
    data: Args,
    exporter: Callable[[Any], Args] | None = None,
    link: Any = None,
    managed: list | None = None,
) -> str:
    """
    Encode the given data as a single line of JSON.

    Args:
        data: The data to encode.
        exporter: Optional function to call for objects that are not
            JSON-serializable. It must return a JSON-serializable
            reference to the object (e.g. a service_object dict).
        link: The memory link (see appose.memory) of the connection the
            message is for, which describes the references to managed shared
            memory regions it contains. If None, the message cannot refer to
            managed memory, and NumPy arrays are not copied into it.
        managed: Optional list in which to collect the views of managed
            shared memory regions the message refers to. The caller must keep
            them until the message is written, and tell the link they are
            sent (see MemoryLink.sent).
    """
    try:
        return json.dumps(
            data,
            cls=_ApposeJSONEncoder,
            separators=(",", ":"),
            exporter=exporter,
            link=link,
            managed=managed,
        )
    except BaseException:
        # Free the copies made for this message.
        for view in managed or []:
            if getattr(view, "_copy", False):
                view.dispose()
        raise


def decode(the_json: str, link: Any = None) -> Args:
    """
    Decode the given line of JSON.

    Args:
        the_json: The JSON to decode.
        link: The memory link (see appose.memory) of the connection the
            message came from, which resolves the references to managed
            shared memory regions it contains. If None, the message cannot
            refer to managed memory.
    """
    return json.loads(the_json, object_hook=lambda obj: _appose_object_hook(obj, link))


class _ApposeJSONEncoder(json.JSONEncoder):
    def __init__(self, *args, exporter=None, link=None, managed=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._exporter = exporter
        self._link = link
        self._managed = managed

    def default(self, obj):
        from ..shm import SharedMemoryView

        # NB: Check the type, rather than the managed attribute itself,
        # which a proxy (e.g. ServiceProxy) would try to fetch remotely.
        if isinstance(obj, SharedMemoryView) and obj.managed:
            if self._link is None:
                raise ValueError(
                    f"Cannot send {obj}: no managed memory on this connection"
                )
            if obj._release is None:
                raise ValueError(f"{obj} was already disposed of")
            if self._managed is not None:
                self._managed.append(obj)
            return {"appose_type": "shm", **self._link.describe(obj), "managed": True}

        for obj_type, (appose_type, encoder) in _encoders.items():
            if isinstance(obj, obj_type):
                return {"appose_type": appose_type, **encoder(obj)}

        # A scalar from another library (e.g. numpy.float32, as numpy.sum
        # returns) travels as the plain number it holds, if its type is
        # registered with the numbers ABCs (as numpy's are), and only if
        # doing so loses nothing. Otherwise, it falls through to be proxied.
        #
        # - An Integral (numpy.int64, sympy.Integer) becomes an int, which
        #   JSON holds exactly at any size.
        # - A Rational that is not Integral (fractions.Fraction,
        #   sympy.Rational) is never flattened: even when a float holds its
        #   value exactly, e.g. Fraction(1, 2), the receiver would lose the
        #   exact type, and with it exact arithmetic.
        # - Any other Real becomes a float only if the float equals it.
        #   This passes numpy.float32 and numpy.float64, but not
        #   higher-precision types such as sympy.Float or (on platforms
        #   where it is wider than a double) numpy.longdouble. NaN is
        #   checked separately, since it never equals itself.
        # - Complex numbers are not Real, so they are always proxied.
        #
        # Note: Appose could gain a "rational" wire type, encoding any
        # Rational losslessly as its numerator and denominator (which the
        # numbers.Rational ABC guarantees), decoded as fractions.Fraction
        # here, and as a small Number subclass with BigInteger fields in
        # Java (avoiding a dependency on commons-math3's BigFraction). It
        # would need support in every Appose implementation, so it awaits
        # demand from users who need rationals to travel by value.
        if isinstance(obj, numbers.Integral):
            return int(obj)
        if isinstance(obj, numbers.Real) and not isinstance(obj, numbers.Rational):
            f = float(obj)
            if f == obj or math.isnan(f):
                return f

        # Note: numpy.bool_ is not registered with the numbers ABCs. Check
        # sys.modules rather than importing numpy, which need not be
        # installed, and is slow to import when it is.
        numpy = sys.modules.get("numpy")
        if numpy is not None:
            if numpy is not None and isinstance(obj, numpy.bool_):
                return bool(obj)
            if isinstance(obj, numpy.generic):
                return obj.item()
            if isinstance(obj, numpy.ndarray) and self._link is not None:
                from ..shm import NDArray, _managed_view_of

                # An array spanning a managed region is sent by reference;
                # any other array is copied into a new managed region.
                view = _managed_view_of(obj)
                if view is not None:
                    return NDArray(obj.dtype.name, list(obj.shape), view)
                nda = NDArray.copy_of(obj, managed=True)
                nda.shm._copy = True
                return nda

        # A proxy to a service object travels back as a reference to it,
        # rather than being wrapped in another layer of proxying.
        from .proxy import ServiceProxy

        if isinstance(obj, ServiceProxy):
            return {"appose_type": "service_object", "var_name": obj._var}

        if self._exporter is not None:
            return self._exporter(obj)

        # If in worker mode and object is not JSON-serializable,
        # auto-export it and return a worker_object reference.
        if _worker_mode:
            global _proxy_counter
            var_name = f"_appose_auto_{_proxy_counter}"
            _proxy_counter += 1

            # Export the object so it persists for future tasks.
            if _worker_instance is not None:
                _worker_instance._exports[var_name] = obj

            return {
                "appose_type": "worker_object",
                "var_name": var_name,
            }

        return super().default(obj)


def _appose_object_hook(obj: dict, link: Any = None):
    atype = obj.get("appose_type")
    if atype == "shm":
        if obj.get("managed"):
            if link is None:
                raise ValueError(
                    "Cannot receive managed memory: none on this connection"
                )
            return link.resolve(obj)
        from ..shm import _decode_shm

        return _decode_shm(obj)
    if atype == "ndarray":
        from ..shm import _decode_ndarray

        return _decode_ndarray(obj)
    if atype == "worker_object":
        # Keep worker_object dicts as-is for now.
        # They will be converted to proxies by proxify_worker_objects().
        return obj
    if atype == "service_object":
        if _worker_mode and _worker_instance is not None:
            # Worker side: wrap the reference in a proxy that forwards
            # attribute accesses and calls back to the service.
            from .proxy import ServiceProxy

            return ServiceProxy(_worker_instance, obj["var_name"])
        # Service side: keep service_object dicts as-is for now.
        # They will be resolved by proxify_worker_objects().
        return obj
    if atype in _decoders:
        return _decoders[atype](obj)
    return obj


def proxify_worker_objects(data: Any, service: Any) -> Any:
    """
    Recursively convert worker_object dicts to ProxyObject instances,
    and service_object dicts back to the service objects they reference.

    This is called on task outputs and on worker calls after JSON
    deserialization to convert any worker_object references into actual
    proxy objects.

    Args:
        data: The data structure (potentially) containing worker_object
            and/or service_object dicts.
        service: The Service instance to use for creating proxies.

    Returns:
        The data with worker_object dicts replaced by ProxyObject instances,
        and service_object dicts replaced by the original service objects.
    """
    if isinstance(data, dict):
        if data.get("appose_type") == "worker_object":
            # Convert this worker_object dict to a ProxyObject.
            from .proxy import create

            var_name = data["var_name"]
            return create(service, var_name, queue=None)
        elif data.get("appose_type") == "service_object":
            # Resolve this service_object dict to the object it references.
            return service._exports[data["var_name"]]
        else:
            # Recursively process dict values.
            return {k: proxify_worker_objects(v, service) for k, v in data.items()}
    elif isinstance(data, list):
        # Recursively process list elements.
        return [proxify_worker_objects(item, service) for item in data]
    else:
        # Primitive value, return as-is.
        return data
