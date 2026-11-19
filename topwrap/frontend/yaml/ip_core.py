# Copyright (c) 2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0
from pathlib import Path
from typing import (
    Any,
    Optional,
    Sequence,
    Union,
    cast,
)

import marshmallow

from topwrap.backend.yaml.common.ip_core_schema import (
    IPCoreComplexSignal,
    IPCoreDescription,
    IPCoreDescriptionFrontendException,
    IPCoreStruct,
    IPCoreType,
    Signal,
    param_to_ir_param,
)
from topwrap.model.connections import (
    Clock,
    Port,
    PortDirection,
    ReferencedPort,
    Reset,
    ResetPolarity,
)
from topwrap.model.hdl_types import (
    Bit,
    Bits,
    BitStruct,
    Dimensions,
    ElabvalueEvaluator,
    Logic,
    LogicBitSelect,
    LogicSelect,
    StructField,
)
from topwrap.model.interface import (
    Interface,
    InterfaceMode,
    InterfaceSignal,
)
from topwrap.model.misc import ElaboratableValue, ExtensionData, FileReference, ObjectId, Parameter
from topwrap.model.module import Module
from topwrap.util import get_interface_by_id

IPDFE = IPCoreDescriptionFrontendException


def _annotate_error_messages(messages: Any, suffix: str) -> Any:
    """Append ``suffix`` to every leaf string in a marshmallow error structure."""
    if isinstance(messages, dict):
        return {k: _annotate_error_messages(v, suffix) for k, v in messages.items()}
    if isinstance(messages, list):
        return [_annotate_error_messages(v, suffix) for v in messages]
    return f"{messages}{suffix}"


class IPCoreDescriptionFrontend:
    def parse_file(self, path: Path) -> Module:
        """
        Parse IP Core description YAML file to IR ``Module``.

        :param desc: Path to the IP Core description YAML.
        """

        try:
            desc = IPCoreDescription.load(path)
        except marshmallow.ValidationError as e:
            ident = e.valid_data.get("id") if isinstance(e.valid_data, dict) else None
            where = str(ident) if ident is not None else str(path)
            raise marshmallow.ValidationError(
                _annotate_error_messages(e.messages, f" (in {where})")
            ) from e
        return self.parse(path, desc)

    def parse_str(self, source: str) -> Module:
        """
        Parse a string representation of an IP Core description YAML to IR ``Module``.

        :param source: IP Core description YAML source.
        """

        desc = IPCoreDescription.from_yaml(source)
        return self.parse(None, desc)

    def parse(self, source: Optional[Path], desc: IPCoreDescription) -> Module:
        mod = Module(
            id=desc.id,
            refs=[FileReference(source)] if source else (),
            conditionals=desc.conditionals,
        )

        types = {}

        for name, type in desc.types.items():
            if name in types:
                raise IPCoreDescriptionFrontendException(f"Type '{name}' is already defined")

            types[name] = self._parse_type(type, name)

        for name, param in desc.parameters.items():
            mod.add_parameter(Parameter(name=name, default_value=param_to_ir_param(param)))

        for dir, ports in (
            (PortDirection.IN, desc.signals.input),
            (PortDirection.OUT, desc.signals.output),
            (PortDirection.INOUT, desc.signals.inout),
        ):
            for signal in ports:
                port = self._parse_signal(mod, dir, signal, types)

                if isinstance(port, ReferencedPort):
                    raise IPCoreDescriptionFrontendException(
                        f"Unexpected slice in definition of port '{port.io.name}'"
                    )

        # Ports under `conditionals:` exist only when their macro is defined. They
        # are still added to the module so that they can be connected.
        for condition_name, cond_ports in desc.conditionals.items():
            for dir, ports in (
                (PortDirection.IN, cond_ports.input),
                (PortDirection.OUT, cond_ports.output),
                (PortDirection.INOUT, cond_ports.inout),
            ):
                for signal in ports:
                    self._parse_signal(mod, dir, signal, types, condition=condition_name)

        self._parse_clocks_resets(desc, mod)

        self._parse_intfs(desc, mod, types)

        self._parse_extensions(desc, mod)

        return mod

    def _parse_signal(  # noqa: C901
        self,
        mod: Module,
        direction: PortDirection,
        signal: Signal,
        types: dict[str, Logic],
        intf_sig: Optional[InterfaceSignal] = None,
        intf_mode: Optional[InterfaceMode] = None,
        intf_subs_types: dict[ObjectId[InterfaceSignal], Logic] | None = None,
        condition: Optional[str] = None,
    ) -> Union[Port, ReferencedPort]:
        inferred_type = (
            intf_subs_types.get(intf_sig._id, Bit())
            if intf_sig is not None and intf_subs_types is not None
            else Bit()
        )

        def to_dims(lst: Sequence[Union[str, int]]):
            return Dimensions(
                upper=ElaboratableValue(lst[0]),
                lower=ElaboratableValue(lst[1]),
            )

        if isinstance(signal, IPCoreComplexSignal):
            if signal.name is not None:
                slice = None if signal.slice is None else to_dims(signal.slice)
                if signal.type is None:
                    bounds = signal.bound
                    if bounds is None:
                        type = inferred_type
                    else:
                        if not isinstance(bounds[0], tuple):
                            bounds = (cast(tuple[str | int, str | int], bounds),)
                        type = Bits(
                            dimensions=[
                                to_dims(dim) for dim in cast(Sequence[Sequence[str | int]], bounds)
                            ]
                        )
                elif signal.type in types:
                    type = types[signal.type]
                else:
                    # A type not declared under `types` is a typedef from an
                    # imported SV package: keep its name and mark it external
                    # so the backend does not emit a definition for it.
                    bounds = signal.bound
                    if bounds is None:
                        type = Bit(name=signal.type, external=True)
                    else:
                        if not isinstance(bounds[0], tuple):
                            bounds = (cast(tuple[str | int, str | int], bounds),)
                        type = Bits(
                            name=signal.type,
                            dimensions=[
                                to_dims(dim) for dim in cast(Sequence[Sequence[str | int]], bounds)
                            ],
                            external=True,
                        )
                default = ElaboratableValue(signal.default) if signal.default is not None else None

                if default is not None and direction is not PortDirection.IN:
                    raise IPCoreDescriptionFrontendException(
                        f"Default value '{default}' assigned to non-input port '{signal.name}'"
                    )

                paths = signal.condition_paths
                path = paths[0] if paths else signal.condition_path
                if not (port := mod.ports.find_by_name(signal.name)):
                    mod.add_port(
                        port := Port(
                            name=signal.name,
                            type=type,
                            direction=direction,
                            default_value=default,
                            condition=signal.condition or condition,
                            condition_path=path,
                        )
                    )
                    # A port declared in several preprocessor branches is
                    # reachable by each; every path renders as its own
                    # guarded declaration.
                    for extra in (paths or ())[1:]:
                        port.add_conditional_declaration(extra, direction, type)
                else:
                    for extra in paths or ([path] if path else []):
                        port.add_conditional_declaration(extra, direction, type)

                if slice is not None:
                    return ReferencedPort.external(
                        port, select=LogicSelect(logic=type, ops=[LogicBitSelect(slice)])
                    )
                else:
                    return port
            else:
                assert signal.path is not None

                if intf_sig is None or intf_mode is None:
                    raise IPCoreDescriptionFrontendException(
                        f"Signal 'path': '{signal.path}' specified for non-interface signal"
                    )

                return signal.path.make_referenced_port(mod, intf_mode, intf_sig)

        data = [signal] if isinstance(signal, str) else signal
        slice = to_dims(data[3:5]) if len(data) == 5 else None
        if len(data) == 1:
            type = inferred_type
        else:
            type = Bits(dimensions=[to_dims(data[1:3])])

        if not (port := mod.ports.find_by_name(data[0])):
            mod.add_port(
                port := Port(name=data[0], type=type, direction=direction, condition=condition)
            )

        if slice is not None:
            return ReferencedPort.external(
                port, select=LogicSelect(logic=type, ops=[LogicBitSelect(slice)])
            )
        else:
            return port

    @staticmethod
    def signal_shape(
        signal: Signal,
    ) -> tuple[str, Logic, Optional[Dimensions], Optional[ElaboratableValue]]:
        """Name, type, slice and default of a signal declaration, without
        adding anything to a module."""

        def to_dims(lst: Sequence[Union[str, int]]):
            return Dimensions(
                upper=ElaboratableValue(lst[0]),
                lower=ElaboratableValue(lst[1]),
            )

        if isinstance(signal, IPCoreComplexSignal):
            slice = None if signal.slice is None else to_dims(signal.slice)
            # `external=True` only when the user explicitly named a typedef;
            # the named type is assumed to come from an imported package and
            # must not be re-emitted by the backend's auto-package collector.
            external = signal.type is not None
            if signal.bound is None:
                type = Bit(name=signal.type, external=external)
            else:
                # `bound` is either a single ``(upper, lower)`` pair (legacy
                # one-dim) or a list of such pairs (multi-dim). Distinguish
                # by looking at the first element: scalars (str/int) mean
                # flat shape; anything else (list/tuple) means we already
                # have the per-dim list. ``Bits.dimensions`` is already a
                # list so multi-dim falls through to the SV backend's
                # multi-bracket renderer with no further work.
                first = signal.bound[0]
                pairs = [signal.bound] if isinstance(first, (str, int)) else list(signal.bound)
                type = Bits(
                    name=signal.type,
                    dimensions=[to_dims(p) for p in pairs],
                    external=external,
                )
            default = ElaboratableValue(signal.default) if signal.default is not None else None

            return signal.name, type, slice, default

        data = [signal] if isinstance(signal, str) else signal
        slice = to_dims(data[3:5]) if len(data) == 5 else None
        if len(data) == 1:
            type = Bit()
        else:
            type = Bits(dimensions=[to_dims(data[1:3])])

        return data[0], type, slice, None

    def _parse_intfs(self, desc: IPCoreDescription, mod: Module, types: dict[str, Logic]):
        for iname, iface in desc.interfaces.items():
            res = get_interface_by_id(iface.type)
            if res is None:
                raise IPCoreDescriptionFrontendException(
                    f"Could not find interface {iface.type} among loaded interfaces"
                )
            ird = res.definition

            byname = {s.name: s for s in ird.signals}
            signals = {}

            params = dict[ObjectId[Parameter], ElaboratableValue]()
            for pname, param in iface.parameters.items():
                def_par = ird.parameters.find_by_name_or_error(pname)

                irp = param_to_ir_param(param)
                assert irp
                params[def_par._id] = irp

            intf_subs_types = ElabvalueEvaluator.substitute_intf_params_for_module(ird, mod, params)
            for dir, sigs in (
                (PortDirection.IN, iface.signals.input),
                (PortDirection.OUT, iface.signals.output),
                (PortDirection.INOUT, iface.signals.inout),
            ):
                for sname, sig in sigs.items():
                    if sig:
                        port = self._parse_signal(
                            mod, dir, sig, types, byname[sname], iface.mode, intf_subs_types
                        )

                        if isinstance(port, Port):
                            port = ReferencedPort.external(port)

                        signals[byname[sname]._id] = port
                    else:
                        signals[byname[sname]._id] = None

            clock = mod.clocks.find_by_name(iface.clock) if iface.clock is not None else None

            if clock is None and iface.clock is not None:
                raise IPDFE(
                    f"Attempted to use non-existent clock '{iface.clock}' for interface '{iname}'"
                )

            reset = mod.resets.find_by_name(iface.reset) if iface.reset is not None else None

            if reset is None and iface.reset is not None:
                raise IPDFE(
                    f"Attempted to use non-existent reset '{iface.reset}' for interface '{iname}'"
                )

            mod.add_interface(
                Interface(
                    name=iname,
                    mode=iface.mode,
                    definition=ird,
                    signals=signals,
                    clock=clock,
                    reset=reset,
                    size=iface.size,
                    parameters=params,
                )
            )

    def _parse_clocks_resets(self, desc: IPCoreDescription, mod: Module):
        for name, domain in desc.clocks.items():
            sig = mod.ports.find_by_name(domain.signal)

            if not sig:
                raise IPDFE(f"Attempted to use non-existent port '{domain.signal}' as clock signal")

            mod.add_clock(
                Clock(
                    name=name,
                    clock=sig,
                )
            )

        for name, domain in desc.resets.items():
            sig = mod.ports.find_by_name(domain.signal)

            if not sig:
                raise IPDFE(f"Attempted to use non-existent port '{domain.signal}' as reset signal")

            synchronous_to = (
                mod.clocks.find_by_name(domain.synchronous_to)
                if domain.synchronous_to is not None
                else None
            )

            if synchronous_to is None and domain.synchronous_to is not None:
                raise IPDFE(
                    f"Attempted to use non-existent clock '{domain.synchronous_to}'"
                    f" for reset '{name}'"
                )

            mod.add_reset(
                Reset(
                    name=name,
                    reset=sig,
                    polarity=ResetPolarity(domain.polarity),
                    synchronous_to=synchronous_to,
                )
            )

    def _parse_type(self, type: IPCoreType, name: Optional[str]) -> Logic:
        if isinstance(type, tuple):
            if type[0] == type[1]:
                return Bit()

            dims = Dimensions(upper=ElaboratableValue(type[0]), lower=ElaboratableValue(type[1]))
            return Bits(dimensions=[dims])
        else:
            assert isinstance(type, IPCoreStruct)

            fields = [
                StructField(name=field.name, type=self._parse_type(field.type, None))
                for field in type.members
            ]

            return BitStruct(fields=fields, name=name)

    def _parse_extensions(self, desc: IPCoreDescription, mod: Module):
        for plugin_name, metadata in desc.extensions.items():
            md = ExtensionData(name=plugin_name, data=metadata)
            mod.add_extensions(md)
