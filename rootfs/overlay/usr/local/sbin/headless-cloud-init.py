#!/usr/bin/python3
"""Upgrade-safe cloud-init wrapper working around sysfs EISDIR crashes.

In cloud-init <= 25.1.4 (including Debian 13 trixie's 25.1.4-1+deb13u1),
``cloudinit.net.read_sys_net()`` handles ENOENT, ENOTDIR, and EINVAL when
reading ``/sys/class/net/<iface>/<attr>`` but omits EISDIR
(``IsADirectoryError``). Stacked non-PCI network interfaces such as IEEE
802.15.4 / UWB ``wpan0`` (e.g., Qorvo DW3000 over SPI) expose
``/sys/class/net/wpan0/device`` -> ``phy0`` and ``device/device`` ->
``spi10.0`` (a directory, not a PCI hex device-ID file). During
``cloud-init-local``, ``device_devid("wpan0")`` calls
``read_sys_net_safe("wpan0", "device/device")`` and aborts the entire local
stage before ``/etc/netplan/50-cloud-init.yaml`` is written, breaking
hands-free first-boot Wi-Fi.

Instead of patching dpkg-owned files under ``/usr/lib/python3/dist-packages``
(which ``apt upgrade`` overwrites) or hardcoding device-specific driver
blacklists, this wrapper patches ``cloudinit.net.read_sys_net`` in-process to
route ``EISDIR`` through ``on_enoent`` identically to ``ENOENT``/``ENOTDIR``,
then executes ``/usr/bin/cloud-init`` in-process with its original import path
and argv.
"""

from __future__ import annotations

import errno
import functools
import importlib
import inspect
import os
import runpy
import sys
from pathlib import Path
from typing import Any, Callable

CLOUD_INIT_BIN = "/usr/bin/cloud-init"
_PATCH_SENTINEL = "_headless_eisdir_patched"
_TRACKED_CALLBACKS: tuple[tuple[str, int], ...] = (
    ("on_enoent", 3),
    ("on_keyerror", 4),
    ("on_einval", 5),
)


def _prepare_tracked_call(
    orig_sig: inspect.Signature | None,
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
    make_tracker: Callable[[Callable[..., Any]], Callable[..., Any]],
) -> tuple[tuple[Any, ...], dict[str, Any], Any]:
    """Bind call arguments, wrap any callable error callbacks, and extract on_enoent."""
    on_enoent: Any = None

    if orig_sig is not None:
        try:
            bound = orig_sig.bind(*args, **kwargs)
        except TypeError:
            return args, kwargs, None
        bound.apply_defaults()

        params = list(orig_sig.parameters.values())
        var_pos_idx: int | None = None
        var_pos_name: str | None = None
        var_kw_name: str | None = None
        for idx, param in enumerate(params):
            if param.kind == inspect.Parameter.VAR_POSITIONAL:
                var_pos_idx = idx
                var_pos_name = param.name
            elif param.kind == inspect.Parameter.VAR_KEYWORD:
                var_kw_name = param.name

        var_pos_list = list(bound.arguments[var_pos_name]) if var_pos_name is not None else None
        var_kw_dict = dict(bound.arguments[var_kw_name]) if var_kw_name is not None else None

        for param_name, fallback_pos in _TRACKED_CALLBACKS:
            if param_name in orig_sig.parameters:
                val = bound.arguments.get(param_name)
                if param_name == "on_enoent":
                    on_enoent = val
                if callable(val):
                    bound.arguments[param_name] = make_tracker(val)
            elif var_kw_dict is not None and param_name in var_kw_dict:
                val = var_kw_dict[param_name]
                if param_name == "on_enoent":
                    on_enoent = val
                if callable(val):
                    var_kw_dict[param_name] = make_tracker(val)
            elif var_pos_list is not None and var_pos_idx is not None and fallback_pos >= var_pos_idx:
                rel_idx = fallback_pos - var_pos_idx
                if rel_idx < len(var_pos_list):
                    val = var_pos_list[rel_idx]
                    if param_name == "on_enoent":
                        on_enoent = val
                    if callable(val):
                        var_pos_list[rel_idx] = make_tracker(val)

        if var_pos_name is not None and var_pos_list is not None:
            bound.arguments[var_pos_name] = tuple(var_pos_list)
        if var_kw_name is not None and var_kw_dict is not None:
            bound.arguments[var_kw_name] = var_kw_dict

        return bound.args, bound.kwargs, on_enoent

    call_args_list = list(args)
    call_kwargs = dict(kwargs)
    for param_name, fallback_pos in _TRACKED_CALLBACKS:
        if param_name in call_kwargs:
            val = call_kwargs[param_name]
            if param_name == "on_enoent":
                on_enoent = val
            if callable(val):
                call_kwargs[param_name] = make_tracker(val)
        elif fallback_pos < len(call_args_list):
            val = call_args_list[fallback_pos]
            if param_name == "on_enoent":
                on_enoent = val
            if callable(val):
                call_args_list[fallback_pos] = make_tracker(val)
    return tuple(call_args_list), call_kwargs, on_enoent


def wrap_read_sys_net(orig_read_sys_net: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap cloudinit.net.read_sys_net so EISDIR invokes on_enoent like ENOENT/ENOTDIR."""
    if getattr(orig_read_sys_net, _PATCH_SENTINEL, False):
        return orig_read_sys_net

    try:
        orig_sig: inspect.Signature | None = inspect.signature(orig_read_sys_net)
    except (TypeError, ValueError):
        orig_sig = None

    @functools.wraps(orig_read_sys_net)
    def _read_sys_net_eisdir_safe(*args: Any, **kwargs: Any) -> Any:
        any_callback_called = False

        def _make_tracker(cb: Callable[..., Any]) -> Callable[..., Any]:
            def _tracked(*cb_args: Any, **cb_kwargs: Any) -> Any:
                nonlocal any_callback_called
                any_callback_called = True
                return cb(*cb_args, **cb_kwargs)

            return _tracked

        call_args, call_kwargs, on_enoent = _prepare_tracked_call(
            orig_sig, args, kwargs, _make_tracker
        )

        try:
            return orig_read_sys_net(*call_args, **call_kwargs)
        except OSError as exc:
            if (
                not any_callback_called
                and on_enoent is not None
                and (isinstance(exc, IsADirectoryError) or getattr(exc, "errno", None) == errno.EISDIR)
            ):
                return on_enoent(exc)
            raise

    setattr(_read_sys_net_eisdir_safe, _PATCH_SENTINEL, True)
    return _read_sys_net_eisdir_safe


def install_eisdir_patch(net_module: Any = None) -> bool:
    """Install the EISDIR wrapper onto cloudinit.net.read_sys_net idempotently."""
    if net_module is None:
        try:
            net_module = importlib.import_module("cloudinit.net")
        except ImportError as exc:
            print(
                f"[headless-cloud-init] WARN: could not import cloudinit.net ({exc}); running unpatched",
                file=sys.stderr,
            )
            return False

    orig = getattr(net_module, "read_sys_net", None)
    if not callable(orig):
        print(
            "[headless-cloud-init] WARN: cloudinit.net.read_sys_net not found; running unpatched",
            file=sys.stderr,
        )
        return False

    wrapped = wrap_read_sys_net(orig)
    setattr(net_module, "read_sys_net", wrapped)

    # Update any already-imported cloudinit.* modules that bound read_sys_net directly.
    if wrapped is not orig:
        for mod_name, mod in list(sys.modules.items()):
            if mod is None or mod is net_module:
                continue
            if mod_name == "cloudinit" or mod_name.startswith("cloudinit."):
                if getattr(mod, "read_sys_net", None) is orig:
                    setattr(mod, "read_sys_net", wrapped)
    return True


def _is_elf_binary(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def run_cloud_init(
    argv: list[str] | None = None,
    cloud_init_bin: str = CLOUD_INIT_BIN,
    net_module: Any = None,
) -> int:
    """Patch cloudinit.net.read_sys_net and execute the upstream cloud-init entrypoint."""
    target = Path(cloud_init_bin)
    if os.path.realpath(str(target)) == os.path.realpath(__file__):
        raise RuntimeError(f"refusing recursive invocation of {target}")

    args = list(sys.argv[1:]) if argv is None else list(argv)

    if _is_elf_binary(target):
        os.execv(str(target), [str(target), *args])

    wrapper_dir = os.path.dirname(os.path.realpath(__file__))
    target_dir = os.path.dirname(os.path.realpath(str(target)))
    saved_argv = sys.argv
    saved_sys_path = list(sys.path)
    try:
        if sys.path and sys.path[0] != "" and os.path.realpath(sys.path[0]) == wrapper_dir:
            sys.path.pop(0)
        if not sys.path or sys.path[0] == "" or os.path.realpath(sys.path[0]) != target_dir:
            sys.path.insert(0, target_dir)
        install_eisdir_patch(net_module=net_module)
        sys.argv = [str(target), *args]
        runpy.run_path(str(target), run_name="__main__")
        return 0
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return int(exc.code)
        print(exc.code, file=sys.stderr)
        return 1
    finally:
        sys.argv = saved_argv
        sys.path[:] = saved_sys_path


def main(argv: list[str] | None = None) -> int:
    return run_cloud_init(argv=argv)


if __name__ == "__main__":
    sys.exit(main())
