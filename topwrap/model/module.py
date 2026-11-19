# Copyright (c) 2024-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from collections import deque
from typing import Iterable, Iterator, Optional, Union

from topwrap.model.connections import Clock, Port, Reset
from topwrap.model.design import Design
from topwrap.model.interface import Interface
from topwrap.model.misc import (
    ExtensionData,
    FileReference,
    Identifier,
    ModelBase,
    Parameter,
    QuerableView,
    set_parent,
)


class Module(ModelBase):
    """
    The top-level class of the IR. It fully represents
    the public interface of a HDL module, holding definitions of all of its
    structured ports and interfaces, parameters, and optionally its inner
    block design if available.
    """

    id: Identifier

    _refs: list[FileReference]
    _ports: list[Port]
    _parameters: list[Parameter]
    _interfaces: list[Interface]
    _clocks: list[Clock]
    _resets: list[Reset]
    _design: Optional[Design]
    _extensions: list[ExtensionData]
    _conditionals: dict  # {condition_name: IPCorePorts} from backend.yaml schema
    _imports: list[str]  # SV `import pkg::*;` statements for the module header
    _conditional_imports: list[tuple[str, list[str]]]  # [(condition, [pkg, ...])]
    _conditional_parameters: list[tuple[str, list[Parameter]]]
    #: Verbatim `assign lhs = rhs;` statements, each optionally wrapped in an
    #: `ifdef/`ifndef guard: [(lhs, rhs, condition-or-None), ...]
    _conditional_assigns: list[tuple[str, str, Optional[str]]]
    _prologue: Optional[str]  # verbatim SV text emitted before `module …`
    #: Verbatim entries of the module's own parameter port list, emitted ahead
    #: of the declared parameters: macro references that expand to parameter
    #: declarations, which no Parameter can describe.
    _header_parameter_macros: list[str]
    _epilogue: Optional[str]  # verbatim SV text emitted after `endmodule`
    #: Top-scope intermediate wires declared by the design. Each entry is a
    #: (wire-name, source instance, source port-name) tuple; the SV backend
    #: resolves the source port's type and emits a typed `<type> <name>;` line.
    _nets: list[tuple[str, str, str]]
    #: `` `include `` blocks emitted before ``endmodule``. Each entry is
    #: (optional condition, include paths).
    _module_includes: list[tuple[Optional[str], list[str]]]
    #: Optional per-instance per-port `ifdef condition` overrides for component
    #: port maps in generated SV. Shape:
    #:   { "<instance>": { "<port>": "<macro|!macro>" } }
    _connection_conditions: dict[str, dict[str, object]]

    def __init__(
        self,
        *,
        id: Identifier,
        refs: Iterable[FileReference] = (),
        ports: Iterable[Port] = (),
        parameters: Iterable[Parameter] = (),
        interfaces: Iterable[Interface] = (),
        clocks: Iterable[Clock] = (),
        resets: Iterable[Reset] = (),
        design: Optional[Design] = None,
        extensions: Iterable[ExtensionData] = (),
        conditionals: dict = None,
        imports: Iterable[str] = (),
        conditional_imports: Iterable[tuple[str, list[str]]] = (),
        conditional_parameters: Iterable[tuple[str, list[Parameter]]] = (),
        conditional_assigns: Iterable[tuple[str, str, Optional[str]]] = (),
        prologue: Optional[str] = None,
        epilogue: Optional[str] = None,
        header_parameter_macros: Iterable[str] = (),
        nets: Iterable[dict] = (),
        module_includes: Iterable[tuple[Optional[str], list[str]]] = (),
        connection_conditions: Optional[dict[str, dict[str, object]]] = None,
    ) -> None:
        super().__init__()
        self.id = id
        self._refs = []
        self._ports = []
        self._parameters = []
        self._interfaces = []
        self._clocks = []
        self._resets = []
        self._design = None
        self._extensions = []
        self._conditionals = conditionals or {}
        self._imports = list(imports)
        self._conditional_imports = list(conditional_imports)
        self._conditional_parameters = []
        self._conditional_assigns = list(conditional_assigns)
        self._prologue = prologue
        self._epilogue = epilogue
        self._header_parameter_macros = list(header_parameter_macros)
        self._nets = list(nets)
        self._module_includes = list(module_includes)
        self._connection_conditions = dict(connection_conditions or {})

        for port in ports:
            self.add_port(port)
        for param in parameters:
            self.add_parameter(param)
        for condition, group_parameters in conditional_parameters:
            self.add_conditional_parameter_group(condition, group_parameters)
        for intf in interfaces:
            self.add_interface(intf)
        for ref in refs:
            self.add_reference(ref)
        for clock in clocks:
            self.add_clock(clock)
        for reset in resets:
            self.add_reset(reset)
        for metadata in extensions:
            self.add_extensions(metadata)
        self.design = design

    @property
    def design(self):
        """Returns the optional inner block design of this module"""
        return self._design

    @design.setter
    def design(self, des: Optional[Design]):
        if des:
            set_parent(des, self)
        self._design = des

    @property
    def ports(self) -> QuerableView[Port]:
        return QuerableView(self._ports)

    @property
    def parameters(self) -> QuerableView[Parameter]:
        return QuerableView(self._parameters)

    @property
    def interfaces(self) -> QuerableView[Interface]:
        return QuerableView(self._interfaces)

    @property
    def conditionals(self) -> dict:
        """Returns the conditionals mapping ({condition_name: IPCorePorts})"""
        return self._conditionals

    @property
    def imports(self) -> list[str]:
        """SV package names imported by the module header (`import <name>::*;`)."""
        return list(self._imports)

    @property
    def conditional_imports(self) -> list[tuple[str, list[str]]]:
        """Conditional imports: list of (condition, [pkg_name, ...]) pairs."""
        return list(self._conditional_imports)

    def add_import(self, name: str) -> None:
        """Append a package name to the module's import list (deduped)."""
        if name not in self._imports:
            self._imports.append(name)

    @property
    def conditional_parameters(self) -> list[tuple[str, list[Parameter]]]:
        """Conditional wrapper parameter groups."""
        return [
            (condition, list(parameters)) for condition, parameters in self._conditional_parameters
        ]

    def add_conditional_parameter_group(
        self, condition: str, parameters: Iterable[Parameter]
    ) -> None:
        """Append parameters guarded by one preprocessor condition."""
        group = list(parameters)
        for parameter in group:
            set_parent(parameter, self)
        self._conditional_parameters.append((condition, group))

    @property
    def conditional_assigns(self) -> list[tuple[str, str, Optional[str]]]:
        """Conditional assigns: list of (lhs, rhs, condition-or-None) triples."""
        return list(self._conditional_assigns)

    def add_conditional_assign(self, lhs: str, rhs: str, condition: Optional[str] = None) -> None:
        """Append an ``assign lhs = rhs;`` optionally guarded by an `ifdef macro."""
        self._conditional_assigns.append((lhs, rhs, condition))

    @property
    def name_is_expression(self) -> bool:
        """True when the module's name is emitted verbatim.

        A generated wrapper may take its name from a macro so one file serves
        several configurations, each including it under a different name. The
        name is then not an identifier and must not be escaped as one.
        """
        return getattr(self, "_name_is_expression", False)

    @name_is_expression.setter
    def name_is_expression(self, value: bool) -> None:
        self._name_is_expression = value

    @property
    def prologue(self) -> Optional[str]:
        """Verbatim SV text rendered before the `module …` declaration."""
        return self._prologue

    @prologue.setter
    def prologue(self, value: Optional[str]) -> None:
        self._prologue = value

    @property
    def header_parameter_macros(self) -> list[str]:
        """Verbatim entries leading the module's own parameter port list."""
        return list(self._header_parameter_macros)

    @header_parameter_macros.setter
    def header_parameter_macros(self, value) -> None:
        self._header_parameter_macros = list(value)

    @property
    def epilogue(self) -> Optional[str]:
        """Verbatim SV text rendered after the closing `endmodule`."""
        return self._epilogue

    @epilogue.setter
    def epilogue(self, value: Optional[str]) -> None:
        self._epilogue = value

    @property
    def nets(self) -> list[dict]:
        """Top-scope intermediate wires with optional explicit bounds."""
        return list(self._nets)

    def add_net(
        self,
        name: str,
        source_instance: Optional[str] = None,
        source_port: Optional[str] = None,
        fanout: Optional[list[tuple[str, str]]] = None,
        *,
        bound: object = None,
        condition: Optional[str] = None,
        condition_path=None,
        primitive: Optional[str] = None,
    ) -> None:
        """Declare an additional top-scope wire, optionally driven by a component port."""
        spec: dict = {
            "name": name,
            "source_instance": source_instance,
            "source_port": source_port,
            "fanout": fanout or [],
        }
        if bound is not None:
            spec["bound"] = bound
        if condition is not None:
            spec["condition"] = condition
        if condition_path:
            spec["condition_path"] = condition_path
        if primitive is not None:
            spec["primitive"] = primitive
        self._nets.append(spec)

    @property
    def module_includes(self) -> list[tuple[Optional[str], list[str]]]:
        """`` `include `` blocks: (optional condition, include paths)."""
        return list(self._module_includes)

    def add_module_include(
        self,
        includes: list[str],
        condition: Optional[str] = None,
    ) -> None:
        """Append `` `include `` directives to emit before ``endmodule``."""
        self._module_includes.append((condition, list(includes)))

    @property
    def connection_conditions(self) -> dict[str, dict[str, object]]:
        """Per-instance per-port `ifdef condition` overrides for port maps."""
        return {inst: dict(ports) for inst, ports in self._connection_conditions.items()}

    @connection_conditions.setter
    def connection_conditions(self, value: Optional[dict[str, dict[str, object]]]) -> None:
        self._connection_conditions = dict(value or {})

    @property
    def ios(self) -> QuerableView[Union[Port, Interface]]:
        """Returns a combined view on both ports and interfaces"""

        return QuerableView(self._ports, self._interfaces)

    @property
    def refs(self) -> QuerableView[FileReference]:
        """
        Returns references to external files that define this module, if any.
        This information is generally added by the respective frontend used to parse this module.
        """

        return QuerableView(self._refs)

    @property
    def clocks(self) -> QuerableView[Clock]:
        return QuerableView(self._clocks)

    @property
    def resets(self) -> QuerableView[Reset]:
        return QuerableView(self._resets)

    @property
    def extensions(self) -> QuerableView[ExtensionData]:
        return QuerableView(self._extensions)

    def add_port(self, port: Port):
        set_parent(port, self)
        self._ports.append(port)

    def add_parameter(self, parameter: Parameter):
        set_parent(parameter, self)
        self._parameters.append(parameter)

    def add_interface(self, interface: Interface):
        set_parent(interface, self)
        self._interfaces.append(interface)

    def add_reference(self, ref: FileReference):
        self._refs.append(ref)

    def add_clock(self, clock: Clock):
        set_parent(clock, self)
        self._clocks.append(clock)

    def add_reset(self, reset: Reset):
        set_parent(reset, self)
        self._resets.append(reset)

    def add_extensions(self, extension_data: ExtensionData):
        set_parent(extension_data, self)
        self._extensions.append(extension_data)

    def non_intf_ports(self) -> Iterator[Port]:
        """Yield ports that don't realise signals of any interface"""

        used_ports = [
            sig.io
            for intf in self.interfaces
            for sig in intf.signals.values()
            if sig is not None and sig.io is not None
        ]

        return (port for port in self.ports if port not in used_ports)

    def hierarchy(self: Module) -> QuerableView[Module]:
        """
        Traverses the entire hierarchy tree of this module
        in order, using a BFS algorithm. Returns every unique
        module encountered on the way. The result also includes
        the current module.
        """

        hier = []
        visited = {self._id}
        queue = deque([self])
        while len(queue) > 0:
            target = queue.popleft()
            hier.append(target)
            if target.design is not None:
                for comp in target.design.components:
                    if comp.module._id not in visited:
                        visited.add(comp.module._id)
                        queue.append(comp.module)

        return QuerableView(hier)
