# Copyright (c) 2025-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0

import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Callable, ClassVar, Iterator, List, Optional, Tuple, Union

from jinja2 import Template

from topwrap.backend.sv.common import get_template, serialize_select, sv_varname
from topwrap.model.condition import (
    ConditionalBranch,
    ConditionalPathFrame,
    ConditionPath,
    normalize_condition_path,
)
from topwrap.model.connections import (
    Connection,
    ConstantConnection,
    InterfaceConnection,
    Port,
    PortConnection,
    PortDirection,
    ReferencedInterface,
    ReferencedPort,
)
from topwrap.model.design import Design, ModuleInstance
from topwrap.model.hdl_types import (
    Bit,
    Bits,
    Dimensions,
    ElabvalueEvaluator,
    Logic,
    LogicArray,
    LogicSelect,
    has_symbolic_dimensions,
)
from topwrap.model.interface import Interface, InterfaceDefinition
from topwrap.model.misc import ElaboratableValue, ObjectId
from topwrap.model.module import Module
from topwrap.util import MISSING, unwrap_simple_parenthesized_sv_literal

logger = logging.getLogger(__name__)


_SV_SIZED_LITERAL_RE = re.compile(r"\d*\s*'[sS]?[bBoOdDhH][0-9a-fA-F_xXzZ?]+")


@dataclass
class _SystemVerilogPartialConn:
    select: LogicSelect
    source: Union[ReferencedPort, ElaboratableValue, str]
    invert: bool


class _SystemVerilogDesignData:
    #: Contains external interfaces with independent signals
    intf_exts: dict[str, InterfaceDefinition]

    #: Interfaces that should be instantiated in the design
    #: in order to realize an `InterfaceConnection` between
    #: two components. Key is the generated name for the instance
    intf_decls: dict[str, ReferencedInterface]

    #: Nets that should be instantiated in the design to realize
    #: sliced connections between components. Keys are nets'
    #: names and values are their types.
    nets: dict[str, Logic]

    #: Scalar keyword for each net declaration (``logic`` vs ``wire``).
    net_primitives: dict[str, str]

    #: Optional macro condition for each generated net declaration in ``nets``.
    net_conditions: dict[str, str]

    #: A dict keyed by components instantiated in the design
    #: with values being mappings of serialized port names
    #: to expressions that the ports are connected to. Sometimes
    #: they'll be connected to nets, sometimes directly to other
    #: components, sliced or not, sometimes to interface modports and so on
    port_maps: dict[ObjectId[ModuleInstance], dict[str, str]]

    #: A map holding all ``assign`` statements that should be realized
    #: in the serialized design to connect net slices and interface
    #: signals to each other. Keys are left-hand sides of an assign
    #: statement and values are right-hand sides
    assign_map: dict[str, str]

    #: Optional macro condition for generated ``assign_map`` entries.
    assign_conditions: dict[str, str]

    #: All ``design.connections`` are parsed into this temporal
    #: structure (see ``self.store_sel(...)``) which is later
    #: parsed by ``self.parse_partial_conns(...)`` to generate the
    #: port maps, assign maps and net declarations.
    #:
    #: Its keys are ports on components (or externals, ModuleInstance = None)
    #: and the values are pairs of slice of the port and the
    #: expression it's connected to. If there's only one such slice
    #: then a net is not needed and the singular expression can be
    #: directly added to the port map. When there are multiple slices,
    #: then a net is generated, a connection to that net is added to the
    #: port map and slices of that net are added to the assign map with their drivers
    conns_to_partials: dict[
        tuple[Optional[ObjectId[ModuleInstance]], ObjectId[Port]],
        list[_SystemVerilogPartialConn],
    ]

    #: A set of ports where something has been connected. Used for
    #: determining whether a port needs to have it's default value
    #: assigned to it.
    used_ports: set[tuple[Optional[ObjectId[ModuleInstance]], ObjectId[Port]]]

    def __init__(self) -> None:
        self.intf_exts = {}
        self.intf_decls = {}
        self.nets = {}
        self.net_primitives = {}
        self.net_conditions = {}
        self.port_maps = defaultdict(dict)
        self.assign_map = {}
        self.assign_conditions = {}
        self.conns_to_partials = defaultdict(list)
        self.used_ports = set()
        #: Top-level external port names that intermediate wires must not
        #: shadow. Set by ``serialize`` before any connections are parsed.
        self.reserved_names: set[str] = set()
        #: Parameter/localparam names declared by the parent (top) module.
        #: A net whose type references one of these resolves at top scope, so
        #: it can be declared as a definitive wire rather than a hierarchical
        #: reference. Set by ``serialize`` before connections are parsed.
        self.top_param_names: set[str] = set()
        #: Parameters of child modules that are not visible in this module
        self.child_param_names: set[str] = set()

    def store_sel(
        self,
        ref: ReferencedPort,
        other: Union[ReferencedPort, ElaboratableValue, str],
        invert: bool,
    ):
        """Shortcut for storing a connection to a slice of an input"""

        i = ref.instance
        self.conns_to_partials[(i if i is None else i._id, ref.io._id)].append(
            _SystemVerilogPartialConn(ref.select, other, invert)
        )

        if i is not None:
            self.used_ports.add((i._id, ref.io._id))

    def parse_connection(self, conn: Connection):
        if isinstance(conn, ConstantConnection):
            self.store_sel(conn.target, conn.source, False)
        elif isinstance(conn, PortConnection):
            self.handle_port_con(conn)
        elif isinstance(conn, InterfaceConnection):
            self.handle_intf_con(conn)

    def handle_port_con(self, conn: PortConnection):
        if (
            conn.source.is_external
            and conn.source.io.direction is PortDirection.OUT
            or not conn.source.is_external
            and conn.source.io.direction is PortDirection.IN
        ):
            self.store_sel(conn.source, conn.target, conn.invert)
        else:
            self.store_sel(conn.target, conn.source, conn.invert)

    def _check_warn_incompatible_intf_defs(self, conn: InterfaceConnection):
        sio = conn.source.io
        tio = conn.target.io
        sdef = sio.definition
        tdef = tio.definition
        sinst = f" in {conn.source.instance.name}" if conn.source.instance else ""
        tinst = f" in {conn.target.instance.name}" if conn.target.instance else ""

        if sdef == tdef:
            return

        logger.warning(
            f"Attempting to connect incompatible interfaces. Source port {sio.name}{sinst} uses "
            f"definition {sdef.id.name}, while target port {tio.name}{tinst} uses {tdef.id.name}."
        )

    def handle_intf_con(self, conn: InterfaceConnection):
        self._check_warn_incompatible_intf_defs(conn)

        src_ind = conn.source.io.has_independent_signals
        trg_ind = conn.target.io.has_independent_signals
        intf = None
        if src_ind or trg_ind:
            # Find what will be the interface instance, either an external
            # independent interface or a freshly created instance if no
            # external independent interfaces are involved
            if conn.source.instance is None and src_ind:
                intf = sv_varname(conn.source.io.name)
            elif conn.target.instance is None and trg_ind:
                intf = sv_varname(conn.target.io.name)
            else:
                csn = conn.source.instance.name if conn.source.instance is not None else "EXT"
                ctn = conn.target.instance.name if conn.target.instance is not None else "EXT"
                intf = sv_varname(f"{csn}__{conn.source.io.name}__{ctn}__{conn.target.io.name}")
                self.intf_decls[intf] = conn.source if src_ind else conn.target

            # All internal independent interfaces must be connected to an interface instance
            if src_ind and conn.source.instance is not None:
                self.port_maps[conn.source.instance._id][conn.source.io.name] = intf
            if trg_ind and conn.target.instance is not None:
                self.port_maps[conn.target.instance._id][conn.target.io.name] = intf

        # ALL INTERFACE INSTANCES ARE CONNECTED BY THIS POINT
        # now only dependent/sliced signals are left or defaults
        for sig in conn.source.io.definition.signals:
            ssig = conn.source.io.signals.get(sig._id, MISSING)
            tsig = conn.target.io.signals.get(sig._id, MISSING)

            try:
                for side in (conn.source, conn.target):
                    if sig.modes.get(side.io.mode) is None:
                        logger.warning(
                            f"Signal '{sig.name}' of interface '{side.io.name}' "
                            f"is not allowed for '{side.io.mode}'"
                        )
                        raise ValueError()
            except ValueError:
                continue

            # Assigns default value if one signal is an input and its corresponding
            # other side is missing and the default value was defined
            for this, side, other in [(ssig, conn.source, tsig), (tsig, conn.target, ssig)]:
                if sig.modes[side.io.mode].direction is PortDirection.IN and other is MISSING:
                    # TODO: This default value assignment works only for sliced signals
                    # and will not work to assign a default value to an independent port.
                    # I believe this should be resolved together with adding support for
                    # PortConnections to interface signals.
                    if sig.default is not None and isinstance(this, ReferencedPort):
                        self.store_sel(
                            ReferencedPort(instance=side.instance, select=this.select, io=this.io),
                            sig.default,
                            False,
                        )
                        continue

            ref_port, ref_side, other_port, other_side = (
                (ssig, conn.source, tsig, conn.target)
                if isinstance(ssig, ReferencedPort)
                else (tsig, conn.target, ssig, conn.source)
            )

            # Special case, despite there being two independent signals,
            # they exist on external interfaces, which can't be connected
            # together using an SV connection between instances
            if ref_side.is_external and other_side.is_external and ref_port is other_port is None:
                left = f"{sv_varname(ref_side.io.name)}.{sv_varname(sig.name)}"
                right = f"{sv_varname(other_side.io.name)}.{sv_varname(sig.name)}"
                if sig.modes[ref_side.io.mode].direction is PortDirection.IN:
                    left, right = right, left
                self.assign_map[left] = right
            # If this is not a `ReferencedPort` then this is a connection
            # between two independent signals which was already realized
            # above while initializing interface instances and nothing else has to be done
            elif isinstance(ref_port, ReferencedPort):
                if isinstance(other_port, ReferencedPort):
                    self.handle_port_con(
                        PortConnection(
                            source=ReferencedPort(
                                instance=ref_side.instance, io=ref_port.io, select=ref_port.select
                            ),
                            target=ReferencedPort(
                                instance=other_side.instance,
                                io=other_port.io,
                                select=other_port.select,
                            ),
                        )
                    )
                    continue
                elif other_port is None:
                    assert intf is not None, (
                        "`other` being None implies `trg_ind` == True or `src_ind` == True"
                        ", which implies `intf` not being None"
                    )
                    inst = None if ref_side.instance is None else ref_side.instance._id
                    sigref = f"{intf}.{sv_varname(sig.name)}"
                    self.conns_to_partials[(inst, ref_port.io._id)].append(
                        _SystemVerilogPartialConn(ref_port.select, sigref, False)
                    )

    def _is_port_map_eligible(
        self,
        lhs: Port,
        partial: _SystemVerilogPartialConn,
    ) -> bool:
        if len(partial.select.ops) > 0:
            return False
        if not partial.invert:
            return True

        assert isinstance(partial.source, ReferencedPort)

        if lhs.direction is PortDirection.IN and partial.source.io.direction is PortDirection.OUT:
            return True

        if lhs.direction is PortDirection.IN and partial.source.is_external:
            return True

        return False

    def parse_partial_conns(self):
        """
        Goes through ``self.conns_to_partials`` in order to update the
        port map, potentially add nets and add entries to the assign map
        """
        for (instance, port), selects in self.conns_to_partials.items():
            self._parse_partial_conn_entry(instance, port.resolve(), selects)

    @staticmethod
    def _type_has_symbolic_dims(net_type: Optional[Logic]) -> bool:
        return has_symbolic_dimensions(net_type)

    @staticmethod
    def _type_refs_instance_params(
        net_type: Optional[Logic], src_inst, top_names: Optional[set] = None
    ) -> bool:
        """True if any dimension of ``net_type`` references a parameter of the
        source instance's module that is NOT also declared at top scope —
        meaning the type can't be materialized at the wrapper, so the
        connection must fall back to a hierarchical reference.

        ``top_names`` are the parameter/localparam names the parent (top)
        module declares. When the source-instance parameter has been promoted
        to the top (same name), the dimension resolves at top scope and we can
        declare a definitive wire instead of a hierarchical reference."""
        if net_type is None:
            return False
        dims = getattr(net_type, "dimensions", None) or []
        if not dims:
            return False
        try:
            param_names = {p.name for p in src_inst.module.parameters}
        except AttributeError:
            return False
        if not param_names:
            return False
        top_names = top_names or set()
        token_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
        for dim in dims:
            for bound in (dim.upper, dim.lower):
                for token in token_re.findall(str(bound.value)):
                    if token in param_names and token not in top_names:
                        return True
        return False

    @staticmethod
    def _normalize_port_expr(expr: str) -> str:
        """
        Canonicalize simple parenthesized literals to avoid emitting
        redundant wrappers in port maps, e.g. `.in((0))`.
        """
        return unwrap_simple_parenthesized_sv_literal(expr)

    def _serialize_conn_value(self, right: Union[ElaboratableValue, ReferencedPort, str]) -> str:
        if isinstance(right, ElaboratableValue):
            return right.value
        if not isinstance(right, ReferencedPort):
            return str(right)
        if right.instance is None:
            return sv_varname(right.io.name) + serialize_select(right.select)
        return f"{sv_varname(right.instance.name)}.{sv_varname(right.io.name)}" + serialize_select(
            right.select
        )

    @staticmethod
    def _is_untyped_scalar(net_type: Logic) -> bool:
        if getattr(net_type, "external", False) or net_type.name is not None:
            return False
        if isinstance(net_type, Bit):
            return True
        if isinstance(net_type, LogicArray):
            return isinstance(net_type.item, Bit) and net_type.item.name is None
        return False

    @staticmethod
    def _logic_type_rank(net_type: Logic) -> tuple[int, int]:
        """Prefer named typedefs, then ports with explicit packed dimensions."""
        named = 1 if getattr(net_type, "name", None) else 0
        dims = len(getattr(net_type, "dimensions", None) or [])
        return (named, dims)

    @staticmethod
    def _type_in_parent_scope(net_type: Logic, inst: ModuleInstance) -> Logic:
        """Rewrite a child port's type for a net declared in the parent.

        The child's dimensions may reference its own parameters, which do not
        exist in the parent. Substitute the instance's values (or the defaults)
        and fold the result to a constant where possible."""
        if not isinstance(net_type, LogicArray):
            return net_type
        values = {}
        for param in inst.module.parameters:
            val = inst.parameters.get(param._id, param.default_value)
            if val is not None:
                values[param.name] = val.value

        def subst(value: ElaboratableValue) -> ElaboratableValue:
            expr = value.value
            for name, val in values.items():
                expr = re.sub(rf"\b{re.escape(name)}\b", f"({val})", expr)
            if expr == value.value:
                return value
            try:
                return ElaboratableValue(
                    ElabvalueEvaluator.just_eval(
                        ElaboratableValue(ElabvalueEvaluator._sanitize(expr)), {}
                    )
                )
            except Exception:
                return ElaboratableValue(expr)

        dims = [Dimensions(upper=subst(d.upper), lower=subst(d.lower)) for d in net_type.dimensions]
        if all(
            d.upper is o.upper and d.lower is o.lower
            for d, o in zip(dims, net_type.dimensions, strict=True)
        ):
            return net_type
        result = net_type.copy()
        result.dimensions = dims
        return result

    def _declarable_here(self, net_type: Logic) -> bool:
        """Whether a net of this type can be declared in this module: its
        dimensions must not name a parameter that only exists inside a child
        module. Other names are taken to be package or global constants."""
        if not isinstance(net_type, LogicArray):
            return True
        for dim in net_type.dimensions:
            for bound in (dim.upper, dim.lower):
                text = _SV_SIZED_LITERAL_RE.sub("", str(bound.value))
                text = re.sub(r"[`$][A-Za-z_]\w*", "", text)
                for ident in re.findall(r"[A-Za-z_]\w*", text):
                    if ident in self.child_param_names:
                        return False
        return True

    def _prefer_interconnect_net_type(self, sink_type: Logic, source_type: Logic) -> Logic:
        """When the driver IP YAML omits typedefs, prefer the sink port's type."""
        if self._is_untyped_scalar(source_type) and not self._is_untyped_scalar(sink_type):
            return sink_type
        sink_rank = self._logic_type_rank(sink_type)
        source_rank = self._logic_type_rank(source_type)
        if sink_rank > source_rank:
            return sink_type
        # Same shape: a constant width is valid in any scope, a symbolic one
        # may name a parameter of the module it came from.
        if (
            sink_rank == source_rank
            and has_symbolic_dimensions(source_type)
            and not has_symbolic_dimensions(sink_type)
        ):
            return sink_type
        return source_type

    def _record_net(
        self,
        name: str,
        net_type: Logic,
        *,
        primitive: str = "logic",
    ) -> None:
        self.nets[name] = net_type
        if primitive != "logic":
            self.net_primitives[name] = primitive

    def _unique_net(self, base: str, net_type: Logic, *, primitive: str = "logic") -> str:
        name = sv_varname(base)
        if name not in self.nets and name not in self.reserved_names:
            self._record_net(name, net_type, primitive=primitive)
            return name
        idx = 1
        while True:
            cand = sv_varname(f"{base}__{idx}")
            if cand not in self.nets and cand not in self.reserved_names:
                self._record_net(cand, net_type, primitive=primitive)
                return cand
            idx += 1

    @staticmethod
    def _expr_mentions_name(expr: str, name: str) -> bool:
        if name.startswith("\\"):
            return name in expr
        return re.search(rf"(?<![A-Za-z0-9_$]){re.escape(name)}(?![A-Za-z0-9_$])", expr) is not None

    def infer_net_conditions(
        self,
        component_port_conditions: dict[ObjectId[ModuleInstance], dict[str, object]],
    ) -> None:
        """Guard internal nets whose only connected component ports share a condition."""
        explicit_conditions = dict(self.net_conditions)
        self.net_conditions.clear()
        for net in self.nets:
            if net in explicit_conditions:
                self.net_conditions[net] = explicit_conditions[net]
                continue
            conditions: set[object] = set()
            has_unconditional_user = False

            for comp_id, pmap in self.port_maps.items():
                comp_conds = component_port_conditions.get(comp_id, {})
                for port_name, expr in pmap.items():
                    if not self._expr_mentions_name(expr, net):
                        continue
                    condition = comp_conds.get(port_name)
                    if condition:
                        conditions.add(condition)
                    else:
                        has_unconditional_user = True

            if not has_unconditional_user and len(conditions) == 1:
                self.net_conditions[net] = next(iter(conditions))

        for lhs, rhs in self.assign_map.items():
            if lhs in self.assign_conditions:
                continue
            conditions = {
                condition
                for net, condition in self.net_conditions.items()
                if self._expr_mentions_name(lhs, net) or self._expr_mentions_name(rhs, net)
            }
            if len(conditions) == 1:
                self.assign_conditions[lhs] = next(iter(conditions))

    def _port_map_or_assign(
        self,
        port: Union[ElaboratableValue, ReferencedPort, str],
        other: Union[ElaboratableValue, ReferencedPort, str],
        invert: bool,
    ) -> None:
        if (
            isinstance(port, ReferencedPort)
            and port.instance is not None
            and port.select.ops == []
            and port.io.name not in self.port_maps[port.instance._id]
        ):
            self.port_maps[port.instance._id][port.io.name] = self._normalize_port_expr(
                ("~" if invert else "") + self._serialize_conn_value(other)
            )
            return

        # if other side is an external input, the sides need
        # to be swapped, otherwise an assignment to an external input
        # will be generated
        if (
            isinstance(other, ReferencedPort)
            and other.is_external
            and other.io.direction is PortDirection.IN
        ):
            left, right = port, other
        else:
            left, right = other, port

        self.assign_map[self._serialize_conn_value(left)] = (
            "~" if invert else ""
        ) + self._serialize_conn_value(right)

    def _dedupe_partial_selects(
        self,
        selects: list[_SystemVerilogPartialConn],
    ) -> list[_SystemVerilogPartialConn]:
        uniq_selects: list[_SystemVerilogPartialConn] = []
        seen: set[tuple[str, str, bool]] = set()
        for select in selects:
            key = (
                serialize_select(select.select),
                self._serialize_conn_value(select.source),
                select.invert,
            )
            if key in seen:
                continue
            seen.add(key)
            uniq_selects.append(select)
        return uniq_selects

    @staticmethod
    def _is_plain_output_ref(target: Union[ReferencedPort, ElaboratableValue, str]) -> bool:
        return (
            isinstance(target, ReferencedPort)
            and target.instance is not None
            and target.select.ops == []
            and target.io.direction in (PortDirection.OUT, PortDirection.INOUT)
        )

    def _connect_internal_unsliced(
        self,
        instance: ObjectId[ModuleInstance],
        port: Port,
        target: Union[ReferencedPort, ElaboratableValue, str],
        invert: bool,
    ) -> None:
        # ``_unsliced`` in the name refers to the SINK port (this
        # function only runs when the sink has no bit-select). The
        # SOURCE may still carry a slice — handled by emitting
        # ``wire[upper:lower]`` on the sink's port-map below.
        if not (
            isinstance(target, ReferencedPort)
            and target.instance is not None
            and target.io.direction in (PortDirection.OUT, PortDirection.INOUT)
        ):
            self._port_map_or_assign(
                ReferencedPort(instance=instance.resolve(), io=port), target, invert
            )
            return
        src_inst = target.instance
        assert src_inst is not None
        # Declare (or reuse) a top-scope typed intermediate wire driven by the
        # source instance's port, then have both sides reference it. Earlier
        # sinks of the same source land here first, set the source's port-map
        # entry to the wire name; subsequent sinks see `existing` and reuse it.
        # Fall back to a hierarchical cross-ref when we can't safely declare
        # an intermediate wire at top scope:
        #   - inout ports must stay on nets, not `logic` variables;
        #   - the source port's type references a parameter scoped to the
        #     source instance (e.g. `logic [WIDTH-1:0]` where `WIDTH` is a
        #     parameter of the source module), so it'd be undefined here.
        # Symbolic dimensions that resolve via imported packages (e.g.
        # `[NUM_NETWORKS-1:0]` where the symbol comes from `net_pkg`)
        # work fine at top scope and aren't a reason to fall back.
        slice_text = serialize_select(target.select)
        if target.io.direction is PortDirection.INOUT or self._type_refs_instance_params(
            target.io.type, src_inst, self.top_param_names
        ):
            src_port_map = self.port_maps.get(src_inst._id)
            existing = None if src_port_map is None else src_port_map.get(target.io.name)
            if existing is None:
                # Sliced sources still need their hierarchical ref to
                # carry the bit-select; serialize_conn_value handles
                # that. Unsliced fall through to a bare hierarchical
                # reference.
                self.port_maps[instance][port.name] = ("~" if invert else "") + (
                    self._serialize_conn_value(target)
                )
            else:
                self.port_maps[instance][port.name] = ("~" if invert else "") + (
                    existing + slice_text
                )
            return
        existing = self.port_maps.get(src_inst._id, {}).get(target.io.name)
        if existing is None:
            sink_inst = instance.resolve()
            sink_type = self._type_in_parent_scope(port.type, sink_inst)
            src_type = self._type_in_parent_scope(target.io.type, src_inst)
            sink_ok = self._declarable_here(sink_type)
            src_ok = self._declarable_here(src_type)
            if not (sink_ok or src_ok):
                # Neither side's width is expressible in this scope; keep the
                # hierarchical reference instead of declaring a net.
                self.port_maps[instance][port.name] = ("~" if invert else "") + (
                    self._serialize_conn_value(target)
                )
                return
            if not src_ok:
                net_type = sink_type
            elif not sink_ok:
                net_type = src_type
            else:
                net_type = self._prefer_interconnect_net_type(sink_type, src_type)
            wire = self._unique_net(target.io.name, net_type)
            self.port_maps[src_inst._id][target.io.name] = wire
            existing = wire
        # If the source carries a bit-select, slice the WIRE on the
        # sink's port-map — the source instance still drives the full
        # wire (``.wide_tap(wide_tap)``), and the sink consumes only
        # ``wide_tap[upper:lower]``.
        self.port_maps[instance][port.name] = ("~" if invert else "") + existing + slice_text

    def _connect_external_unsliced(
        self, port: Port, target: Union[ReferencedPort, ElaboratableValue, str], invert: bool
    ) -> None:
        ext_port = ReferencedPort.external(port)
        # Inout-to-external: bind the component port directly to the external
        # name (with any select on `target`). `_port_map_or_assign` would fall
        # through to `assign_map` which is invalid for inouts.
        if (
            isinstance(target, ReferencedPort)
            and target.instance is not None
            and target.io.direction is PortDirection.INOUT
        ):
            expr = self._normalize_port_expr(
                ("~" if invert else "") + sv_varname(port.name) + serialize_select(target.select)
            )
            self.port_maps[target.instance._id][target.io.name] = expr
            return
        if not self._is_plain_output_ref(target):
            self._port_map_or_assign(target, ext_port, invert)
            return
        assert isinstance(target, ReferencedPort)
        assert target.instance is not None
        existing = self.port_maps[target.instance._id].get(target.io.name)
        if existing:
            self._port_map_or_assign(existing, ext_port, invert)
        else:
            self._port_map_or_assign(target, ext_port, invert)

    def _try_direct_partial_connection(
        self,
        instance: Optional[ObjectId[ModuleInstance]],
        port: Port,
        selects: list[_SystemVerilogPartialConn],
    ) -> bool:
        if len(selects) != 1:
            return False
        select, target, invert = selects[0].select, selects[0].source, selects[0].invert
        if select.ops != []:
            return False
        if invert:
            assert isinstance(target, ReferencedPort)

            if not (
                port.direction is PortDirection.IN
                and (target.io.direction is PortDirection.OUT or target.is_external)
            ):
                return False

        if instance is not None:
            self._connect_internal_unsliced(instance, port, target, invert)
        else:
            self._connect_external_unsliced(port, target, invert)
        return True

    def _wire_for_partial_port(
        self, instance: Optional[ObjectId[ModuleInstance]], port: Port, any_inverted: bool
    ) -> str:
        if instance is None and any_inverted:
            wire = sv_varname(f"inv__{port.name}")
            self.nets[wire] = port.type
            self.assign_map[port.name] = wire
            return wire
        if instance is None:
            return sv_varname(port.name)
        wire = sv_varname(f"{instance.resolve().name}__{port.name}")
        self.nets[wire] = self._type_in_parent_scope(port.type, instance.resolve())
        self.port_maps[instance][port.name] = wire
        return wire

    def _connect_partial_slice(
        self,
        instance: Optional[ObjectId[ModuleInstance]],
        port: Port,
        wire: str,
        partial: _SystemVerilogPartialConn,
    ) -> None:
        wire_slice = wire + serialize_select(partial.select)
        # External inout fanouts: when the external port is INOUT, each
        # component port must port-map to the (possibly sliced) wire directly.
        # `_port_map_or_assign` with a string LHS would fall through to
        # `assign_map`, but `assign` isn't valid for inouts.
        if (
            instance is None
            and port.direction is PortDirection.INOUT
            and isinstance(partial.source, ReferencedPort)
            and partial.source.instance is not None
        ):
            expr = self._normalize_port_expr(("~" if partial.invert else "") + wire_slice)
            self.port_maps[partial.source.instance._id][partial.source.io.name] = expr
            return
        if (instance is None and port.direction is PortDirection.OUT) or (
            instance is not None and port.direction is PortDirection.IN
        ):
            self._port_map_or_assign(partial.source, wire_slice, partial.invert)
            return
        self._port_map_or_assign(wire_slice, partial.source, partial.invert)

    def _parse_partial_conn_entry(
        self,
        instance: Optional[ObjectId[ModuleInstance]],
        port: Port,
        selects: list[_SystemVerilogPartialConn],
    ) -> None:
        deduped = self._dedupe_partial_selects(selects)
        if self._try_direct_partial_connection(instance, port, deduped):
            return
        any_inverted = any(partial.invert for partial in deduped)
        wire = self._wire_for_partial_port(instance, port, any_inverted)
        for partial in deduped:
            self._connect_partial_slice(instance, port, wire, partial)

    def compact_passthrough_nets(self, top_ports: set[str]):
        """
        Collapse trivial top-level passthrough nets of the form:

          <type> tmp;
          assign top_out = tmp;
          u_block (... .out(tmp) ...);

        into direct port mapping:

          u_block (... .out(top_out) ...);
        """

        while True:
            changed = False
            for lhs, rhs in self.assign_map.items():
                if lhs not in top_ports or rhs not in self.nets:
                    continue

                # The passthrough net must not participate in any other assign and can only
                # appear as a direct port-map expression.
                rhs_as_rhs = sum(1 for _l, _r in self.assign_map.items() if _r == rhs)
                rhs_as_lhs = sum(1 for _l in self.assign_map if _l == rhs)
                if rhs_as_rhs != 1 or rhs_as_lhs != 0:
                    continue

                refs: list[tuple[ObjectId[ModuleInstance], str]] = []
                for inst_id, pmap in self.port_maps.items():
                    for pname, expr in pmap.items():
                        if expr == rhs:
                            refs.append((inst_id, pname))
                if not refs:
                    continue

                for inst_id, pname in refs:
                    self.port_maps[inst_id][pname] = lhs
                del self.assign_map[lhs]
                del self.nets[rhs]
                self.net_conditions.pop(rhs, None)
                changed = True
                break
            if not changed:
                break


_IO_DIR_RANK = {PortDirection.IN: 0, PortDirection.OUT: 1, PortDirection.INOUT: 2}


def _io_group_prefix(name: str) -> str:
    """Heuristic bus/interface group for a top-level port name.

    Uses the first two underscore-delimited tokens (e.g. ``mmr_axi_araddr`` ->
    ``mmr_axi``, ``i_dst_sink_clk_dis`` -> ``i_dst``), falling back to the whole
    name for short identifiers. This clusters a bus's signals into one block
    while keeping the ordering fully deterministic.
    """
    tokens = name.split("_")
    return "_".join(tokens[:2]) if len(tokens) >= 2 else name


def _io_sort_key(port) -> tuple:
    """Order top-level IO: interface/bus prefix, then direction, then name.

    Top-level ports have no inter-declaration dependency (widths reference
    params/localparams, never other ports), so this reordering is purely
    cosmetic and cannot change elaboration.
    """
    return (_io_group_prefix(port.name), _IO_DIR_RANK.get(port.direction, 3), port.name)


@dataclass
class _PortlistItem:
    """One entry in a Jinja-rendered port list with its comma flags."""

    item: Any
    leading_comma: bool
    trailing_comma: bool


@dataclass
class _PortlistEvent:
    """A preprocessor directive or one annotated port-list item."""

    kind: str
    expression: Optional[str] = None
    item: Optional[_PortlistItem] = None


@dataclass
class _ConditionalPortDeclaration:
    name: str
    direction: PortDirection
    type: Logic
    condition_path: ConditionPath
    direction_overrides: dict[str, PortDirection]

    @property
    def direction_override(self):
        if not self.direction_overrides:
            return None
        return next(iter(self.direction_overrides.items()))


class _ConditionalPortNode:
    def __init__(self):
        self.items: List[Any] = []
        self.groups: dict[Tuple[ConditionalBranch, ...], List["_ConditionalPortNode"]] = {}


def _insert_conditional_item(node: _ConditionalPortNode, path: ConditionPath, item: Any):
    if not path:
        node.items.append(item)
        return
    frame = path[0]
    branches = node.groups.setdefault(
        frame.branches,
        [_ConditionalPortNode() for _ in frame.branches],
    )
    _insert_conditional_item(branches[frame.selected], path[1:], item)


def _conditional_node_has_items(node: _ConditionalPortNode) -> bool:
    return bool(node.items) or any(
        _conditional_node_has_items(branch)
        for branches in node.groups.values()
        for branch in branches
    )


def _emit_conditional_events(
    node: _ConditionalPortNode,
    *,
    prefix_present: bool,
) -> List[_PortlistEvent]:
    events: List[_PortlistEvent] = []
    for index, item in enumerate(node.items):
        events.append(
            _PortlistEvent(
                kind="item",
                item=_PortlistItem(
                    item=item,
                    leading_comma=prefix_present and index == 0,
                    trailing_comma=index < len(node.items) - 1,
                ),
            )
        )

    branch_prefix_present = prefix_present or bool(node.items)
    populated_groups = [
        (chain, branches)
        for chain, branches in node.groups.items()
        if any(_conditional_node_has_items(branch) for branch in branches)
    ]
    if not branch_prefix_present and len(populated_groups) > 1:
        raise NotImplementedError(
            "Conditional compilation requires an unconditional port anchor "
            "when multiple independently-selectable groups are present"
        )

    for chain, branches in populated_groups:
        for branch_spec, branch_node in zip(chain, branches, strict=False):
            events.append(
                _PortlistEvent(
                    kind=branch_spec.kind,
                    expression=branch_spec.expression,
                )
            )
            events.extend(
                _emit_conditional_events(
                    branch_node,
                    prefix_present=branch_prefix_present,
                )
            )
        events.append(_PortlistEvent(kind="endif"))
    return events


def _compute_portlist_events(
    items: List[Any],
    name_of: Callable[[Any], str],
    conditions: dict,
) -> List[_PortlistEvent]:
    """Build an arbitrary-depth preprocessor event stream with safe commas."""

    root = _ConditionalPortNode()
    for item in items:
        item_path = getattr(item, "condition_path", None)
        if item_path is None and isinstance(item, tuple) and len(item) > 2:
            item_path = item[2]
        if item_path is None:
            item_path = conditions.get(name_of(item))
        path = normalize_condition_path(condition_path=item_path)
        _insert_conditional_item(root, path, item)
    return _emit_conditional_events(root, prefix_present=False)


def _compute_portlist_sections(
    items: List[Any],
    name_of: Callable[[Any], str],
    conditions: dict,
) -> List[Tuple[Optional[str], List[_PortlistItem]]]:
    """Group adjacent same-condition items into sections and annotate commas.

    The conditional ifdef wrapping in the template relies on these flags:
      * leading_comma -> emit `    ,` on its own line inside the ifdef before
        the section's first port, so the comma disappears with the section
        when the macro is undefined.
      * trailing_comma -> emit `,` after the port iff another port follows
        in the SAME section. Cross-section bridges (including the bridge to
        any trailing intf_exts section) are owned by the destination section
        via its leading comma, not by the source.

    Inputs must be pre-sorted so that ports with the same condition are
    contiguous (baseline first, then conditional groups).
    """
    items = list(items)
    if not items:
        return []

    sections: List[Tuple[Optional[str], List[Any]]] = []
    current_cond = conditions.get(name_of(items[0]))
    current_bucket: List[Any] = [items[0]]
    for it in items[1:]:
        cond = conditions.get(name_of(it))
        if cond == current_cond:
            current_bucket.append(it)
        else:
            sections.append((current_cond, current_bucket))
            current_cond = cond
            current_bucket = [it]
    sections.append((current_cond, current_bucket))

    result: List[Tuple[Optional[str], List[_PortlistItem]]] = []
    for s_idx, (cond, bucket) in enumerate(sections):
        annotated: List[_PortlistItem] = []
        for i_idx, it in enumerate(bucket):
            is_first_in_section = i_idx == 0
            is_last_in_section = i_idx == len(bucket) - 1
            is_first_overall = s_idx == 0 and i_idx == 0
            leading = is_first_in_section and not is_first_overall and cond is not None
            trailing = not is_last_in_section
            annotated.append(_PortlistItem(item=it, leading_comma=leading, trailing_comma=trailing))
        result.append((cond, annotated))
    return result


class SystemVerilogDesignBackend:
    template: ClassVar[Template] = get_template("design.j2")

    @dataclass
    class _InterfacePortGroup:
        name: str
        ports: list[str]

    #: The package from which type and interface definitions
    #: should be imported
    package_name: Optional[str]

    def __init__(
        self,
        package_name: Optional[str],
        all_pins: bool,
        desc_comms: bool,
        sort_io: bool = False,
        implicit_ports: bool = False,
    ) -> None:
        self.package_name = package_name
        self.all_pins = all_pins
        self.desc_comms = desc_comms
        self.sort_io = sort_io
        self.implicit_ports = implicit_ports

    def port_connection(self, port_name: str, expr: str) -> str:
        """Render one named port connection of an instance.

        With ``implicit_ports``, a connection whose expression is the port's
        own plain identifier is emitted as ``.name`` instead of ``.name(name)``.
        Escaped identifiers keep the explicit form.
        """
        name = sv_varname(port_name)
        if self.implicit_ports and expr == name and not name.startswith("\\"):
            return f".{name}"
        return f".{name}({expr})"

    @staticmethod
    def _interface_port_groups(
        module: Module,
    ) -> Iterator["SystemVerilogDesignBackend._InterfacePortGroup"]:
        """Yield interface pins grouped and sorted by signal name."""
        seen: set[str] = set()
        for interface in module.interfaces:
            names: list[str] = []
            for signal in sorted(interface.definition.signals, key=lambda signal: signal.name):
                port = interface.signals.get(signal._id)
                if port is not None and port.io.name not in seen:
                    names.append(port.io.name)
                    seen.add(port.io.name)
            yield SystemVerilogDesignBackend._InterfacePortGroup(interface.name, names)

    @staticmethod
    def _ordered_io_names(module: Module, *, sort_scalar: bool = False) -> Iterator[str]:
        """Yield scalar names first, then each interface and its pins sorted by signal name."""
        interface_ports: set[str] = set()
        for group in SystemVerilogDesignBackend._interface_port_groups(module):
            interface_ports.update(group.ports)

        scalar_names = [port.name for port in module.ports if port.name not in interface_ports]
        if sort_scalar:
            scalar_names.sort()
        yield from scalar_names

        for group in SystemVerilogDesignBackend._interface_port_groups(module):
            yield group.name
            yield from group.ports

    @staticmethod
    def _ordered_module_ports(module: Module) -> list[Port]:
        """Keep scalar ports in their original order and group interface pins."""
        ports_by_name = {port.name: port for port in module.ports}
        return [
            ports_by_name[name]
            for name in SystemVerilogDesignBackend._ordered_io_names(module)
            if name in ports_by_name
        ]

    @staticmethod
    def _ordered_port_map(module: Module, port_map: dict[str, str]) -> dict[str, str]:
        """Sort scalar connections by name and group interface connections."""
        ordered = {
            name: port_map[name]
            for name in SystemVerilogDesignBackend._ordered_io_names(module, sort_scalar=True)
            if name in port_map
        }
        for name in sorted(port_map):
            if name not in ordered:
                ordered[name] = port_map[name]
        return ordered

    @staticmethod
    def _expr_mentions_port(expr: str, port_names: set[str]) -> bool:
        for pname in port_names:
            if pname == "":
                continue
            if pname.startswith("\\"):
                if pname in expr:
                    return True
                continue
            if re.search(rf"(?<![A-Za-z0-9_$]){re.escape(pname)}(?![A-Za-z0-9_$])", expr):
                return True
        return False

    @staticmethod
    def _io_width_identifiers(ports) -> set[str]:
        """Collect every identifier token appearing in any port's type
        dimensions (packed-array bounds). A localparam whose name is in this
        set is used in an IO width and must be declared in the module header."""
        token_re = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
        tokens: set[str] = set()
        for port in ports:
            net_type = getattr(port, "type", None)
            for dim in getattr(net_type, "dimensions", None) or []:
                for bound in (getattr(dim, "upper", None), getattr(dim, "lower", None)):
                    if bound is not None:
                        tokens.update(token_re.findall(str(bound)))
        return tokens

    @staticmethod
    def _logic_type_from_bound(bound) -> Logic:
        """Build a packed ``logic`` type from a net's ``dimensions`` / ``bound``."""
        if not bound:
            return Bit()
        pairs = bound if isinstance(bound[0], list) else [bound]
        dimensions = [
            Dimensions(upper=ElaboratableValue(upper), lower=ElaboratableValue(lower))
            for upper, lower in pairs
        ]
        return Bits(dimensions=dimensions)

    def serialize(self, des: Design, *, top_level: bool = True) -> str:  # noqa: C901
        data = _SystemVerilogDesignData()
        data.reserved_names = {sv_varname(p.name) for p in des.parent.ports}
        data.top_param_names = {p.name for p in des.parent.parameters}
        data.child_param_names = {
            p.name for comp in des.components for p in comp.module.parameters
        } - data.top_param_names

        # Pre-declare any explicitly-listed intermediate wires (`nets:` field on
        # the design). Each entry points at a source component port; topwrap
        # copies that port's IR type into `data.nets` so the existing template
        # loop renders a typed declaration. The source component's port-map
        # also gets bound to the net name so the wire is actually driven —
        # otherwise the wire would be declared but dangle (no SV producer).
        for net_spec in des.parent.nets:
            net_name = net_spec["name"]
            src_inst_name = net_spec.get("source_instance")
            src_port_name = net_spec.get("source_port")
            fanout = net_spec.get("fanout") or []
            explicit_bound = net_spec.get("bound")
            net_condition = normalize_condition_path(
                net_spec.get("condition"),
                net_spec.get("condition_path"),
            )
            explicit_primitive = net_spec.get("primitive")

            net_sv_name = sv_varname(net_name)
            net_type: Logic = Bit()
            primitive = explicit_primitive or "logic"
            port = None
            comp = None
            if src_inst_name and src_port_name:
                comp = des.components.find_by_name(src_inst_name)
                if comp is not None:
                    port = comp.module.ports.find_by_name(src_port_name)
                    if port is not None:
                        net_type = data._type_in_parent_scope(port.type, comp)
                        if explicit_primitive is None:
                            primitive = "wire" if port.direction is PortDirection.INOUT else "logic"
            if explicit_bound is not None:
                net_type = self._logic_type_from_bound(explicit_bound)
                if explicit_primitive is None:
                    primitive = (
                        "wire"
                        if port is not None and port.direction is PortDirection.INOUT
                        else "logic"
                    )
            for sink_inst_name, sink_port_name in fanout:
                sink_comp = des.components.find_by_name(sink_inst_name)
                if sink_comp is None:
                    continue
                sink_port = sink_comp.module.ports.find_by_name(sink_port_name)
                if sink_port is None:
                    continue
                net_type = data._prefer_interconnect_net_type(
                    data._type_in_parent_scope(sink_port.type, sink_comp), net_type
                )
                data.port_maps[sink_comp._id][sink_port.name] = net_sv_name
                data.used_ports.add((sink_comp._id, sink_port._id))
            if net_condition:
                data.net_conditions[net_sv_name] = net_condition
            data._record_net(net_sv_name, net_type, primitive=primitive)
            if comp is not None and port is not None and port.name not in data.port_maps[comp._id]:
                # A generate_array source drives one slice of the net per
                # iteration; the net's leading dimension is the loop size.
                loop = comp.generate_array
                data.port_maps[comp._id][port.name] = (
                    f"{net_sv_name}[{loop.index_var}]" if loop is not None else net_sv_name
                )
                data.used_ports.add((comp._id, port._id))

        for intf in des.parent.interfaces:
            if intf.has_independent_signals:
                data.intf_exts[sv_varname(intf.name)] = intf.definition

        for conn in des.connections:
            data.parse_connection(conn)
        data.parse_partial_conns()
        data.compact_passthrough_nets({sv_varname(p.name) for p in des.parent.ports})

        # Fill in default values for ports with nothing assigned to them
        for comp in des.components:
            for io in comp.module.ios:
                if (comp._id, io._id) not in data.used_ports:
                    if (
                        isinstance(io, Port)
                        and io.default_value is not None
                        and io.direction is PortDirection.IN
                    ):
                        data.port_maps[comp._id][io.name] = io.default_value.value

        if self.all_pins:
            for comp in des.components:
                for io in comp.module.ios:
                    if isinstance(io, Interface) and not io.has_independent_signals:
                        continue
                    if io.name not in data.port_maps[comp._id]:
                        data.port_maps[comp._id][io.name] = ""

        # Declaration order, not connection order
        mod_ports = self._ordered_module_ports(des.parent)
        inst_params = {}
        for comp in des.components:
            inst_params[comp._id] = dict(
                sorted(comp.parameters.items(), key=lambda item: item[0].resolve().name)
            )
            if comp._id in data.port_maps:
                data.port_maps[comp._id] = self._ordered_port_map(
                    comp.module, data.port_maps.get(comp._id, {})
                )

        # Parameter / localparam placement:
        #   * plain parameters  -> always header `#( parameter ... )`
        #   * localparams        -> header `#( localparam ... )` iff their name
        #                           is used in any port/IO width (so the port
        #                           list can reference it), else module body.
        # A localparam whose default mentions a port name can never be a header
        # decl (it would reference a not-yet-declared port), so it falls to the
        # body regardless.
        header_params = []
        header_localparams = []
        local_params = []
        port_names = {p.name for p in des.parent.ports}
        io_width_tokens = self._io_width_identifiers(des.parent.ports)

        # Header placement must be transitive: a localparam that lands in the
        # header because its name appears in a port width may itself reference
        # other localparams in its default expression (e.g.
        # ``MAX = (NUM_NTRACE_INST > NUM_DST_INST) ? ...``). Those referenced
        # localparams must ALSO be header-declared, otherwise the header decl
        # references a body-scope localparam ("not declared in current scope").
        # Expand the token set over localparam expressions to a fixpoint so
        # every (transitive) dependency of a header localparam is header-placed.
        _tok_re = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
        _lp_exprs = {
            par.name: str(par.default_value.value)
            for par in des.parent.parameters
            if par.is_localparam and par.default_value is not None
        }
        _expanding = True
        while _expanding:
            _expanding = False
            for _name, _expr in _lp_exprs.items():
                if _name not in io_width_tokens:
                    continue
                if self._expr_mentions_port(_expr, port_names):
                    continue
                _new = set(_tok_re.findall(_expr))
                if not _new <= io_width_tokens:
                    io_width_tokens |= _new
                    _expanding = True

        for par in des.parent.parameters:
            expr = ""
            if par.default_value is not None:
                expr = str(par.default_value.value)
            if not par.is_localparam:
                header_params.append(par)
                continue
            mentions_port = expr != "" and self._expr_mentions_port(expr, port_names)
            if par.name in io_width_tokens and not mentions_port:
                header_localparams.append(par)
            else:
                local_params.append(par)

        conditionals = {}  # Legacy template context; port paths are authoritative.

        # Map component ports to their complete outer-to-inner condition paths.
        component_port_conditions = {}

        for comp in des.components:
            for port in comp.module.ports:
                if port.condition_path:
                    component_port_conditions.setdefault(comp._id, {})[port.name] = (
                        port.condition_path
                    )

            # Backward compatibility for old IP YAML ``conditionals:`` maps.
            if hasattr(comp.module, "conditionals") and comp.module.conditionals:
                for condition, ports_obj in comp.module.conditionals.items():
                    path = normalize_condition_path(condition)
                    for collection in (
                        getattr(ports_obj, "input", ()),
                        getattr(ports_obj, "output", ()),
                        getattr(ports_obj, "inout", ()),
                    ):
                        for sig in collection:
                            port_name = (
                                sig
                                if isinstance(sig, str)
                                else sig.name
                                if hasattr(sig, "name")
                                else sig[0]
                            )
                            component_port_conditions.setdefault(comp._id, {}).setdefault(
                                port_name, path
                            )

        # Design-level conditions on external ports override
        # IP-YAML conditions on the connected component-side ports. The
        # same component port can appear under multiple IP-YAML conditions
        # (e.g. an inout under both VERILATOR and SENSOR_EN); the
        # design YAML's `condition:` knob picks which one is authoritative
        # at this assembly level.
        for conn in des.connections:
            if not isinstance(conn, PortConnection):
                continue
            for endpoint in (conn.source, conn.target):
                if endpoint.instance is None:
                    continue
                ext_endpoint = conn.target if endpoint is conn.source else conn.source
                if ext_endpoint.instance is not None:
                    continue
                ext_port = ext_endpoint.io
                if not isinstance(ext_port, Port):
                    continue
                if not ext_port.condition_path:
                    continue
                comp_id = endpoint.instance._id
                port_name = endpoint.io.name
                component_port_conditions.setdefault(comp_id, {})[port_name] = (
                    ext_port.condition_path
                )

        # Explicit design-level per-instance/per-port condition overrides.
        # These are intended for connection-level conditional wiring in
        # generated instance port maps (e.g. `connect: {to: inst.port,
        # from: "'0", condition: "!SHADOW_MODEL"}`).
        component_port_alternates = {}
        for comp_id in data.port_maps.keys():
            comp_name = comp_id.resolve().name
            for port_name, condition in des.parent.connection_conditions.get(comp_name, {}).items():
                if port_name in data.port_maps[comp_id]:
                    if isinstance(condition, dict) and "else" in condition:
                        if not condition.get("condition"):
                            raise ValueError(
                                f"Conditional connection {comp_name}.{port_name} "
                                "with an else source requires a condition"
                            )
                        path = normalize_condition_path(condition["condition"])
                        component_port_alternates.setdefault(comp_id, {})[port_name] = (
                            path,
                            str(condition["else"]),
                        )
                    elif isinstance(condition, dict) and "condition_path" in condition:
                        path = normalize_condition_path(
                            condition.get("condition"),
                            condition["condition_path"],
                        )
                    elif isinstance(condition, str):
                        path = normalize_condition_path(condition)
                    else:
                        path = normalize_condition_path(condition_path=condition)
                    component_port_conditions.setdefault(comp_id, {})[port_name] = path

        # Reorder external ports to group conditionals together (minimize
        # ifdef blocks). Conditions on external ports MUST come from the
        # design-level `condition:` field (Port.condition). We deliberately do
        # NOT lift conditions from same-named component ports: e.g. an
        # external `cold_reset_n` is unconditional even
        # when a component port of the same name is `\`ifdef
        # PARITY_EN`-gated, because the design declares the external
        # unconditionally.
        baseline_ports = []
        conditional_port_groups = {}  # {ConditionPath: [Port objects]}

        for port in mod_ports:
            declarations = port.conditional_declarations
            if declarations:
                for path, direction, port_type in declarations:
                    declaration = _ConditionalPortDeclaration(
                        name=port.name,
                        direction=direction,
                        type=port_type,
                        condition_path=path,
                        direction_overrides=port.direction_overrides,
                    )
                    conditional_port_groups.setdefault(path, []).append(declaration)
            elif port.condition_path:
                conditional_port_groups.setdefault(port.condition_path, []).append(port)
            else:
                baseline_ports.append(port)

        # Reorder ports for readability (interface/bus prefix -> direction ->
        # name). Opt-in (default preserves declaration order). Safe because
        # top-level ports carry no inter-dependency; done within each condition
        # group so ifdef sectioning is unaffected.
        if self.sort_io:
            baseline_ports.sort(key=_io_sort_key)
            for group in conditional_port_groups.values():
                group.sort(key=_io_sort_key)

        # Build ordered port list: baseline + conditional groups
        ordered_ports = baseline_ports.copy()
        for condition in sorted(conditional_port_groups.keys(), key=repr):
            ordered_ports.extend(conditional_port_groups[condition])

        # We need at least one unconditional anchor to know where to place the
        # leading comma of subsequent conditional sections. Without a baseline
        # port we can't statically decide which `ifdef` will be the first one
        # emitted, so reject this case rather than silently emit broken SV.
        # The bridge to an unconditional intf_exts section counts as another
        # "section" for this purpose.
        n_outer_sections = len(conditional_port_groups) + (1 if data.intf_exts else 0)
        if not baseline_ports and n_outer_sections > 1:
            raise NotImplementedError(
                f"Module {des.parent.id.name!r}: conditional compilation requires at "
                f"least one unconditional port when more than one section follows "
                f"(multiple conditions, or a condition plus exported interfaces)"
            )

        # Reorder port_maps to group conditional ports together (minimize ifdef blocks)
        # Strategy: for each component, emit baseline ports first, then all ports for each condition
        for comp_id in data.port_maps.keys():
            original_pmap = data.port_maps[comp_id]
            comp_conds = component_port_conditions.get(comp_id, {})

            # Group ports by condition
            baseline = {}  # No condition
            by_condition = {}  # {condition: {port: expr}}

            for port_name, expr in original_pmap.items():
                condition = comp_conds.get(port_name)
                if condition:
                    if condition not in by_condition:
                        by_condition[condition] = {}
                    by_condition[condition][port_name] = expr
                else:
                    baseline[port_name] = expr

            if not baseline and len(by_condition) > 1:
                raise NotImplementedError(
                    "Component instance: conditional compilation requires at least one "
                    "unconditional port connection when multiple conditions are used"
                )

            # Rebuild port_maps: baseline first, then conditional groups
            # Use dict (Python 3.7+ preserves insertion order)
            reordered = {}
            reordered.update(baseline)
            for condition in sorted(by_condition.keys(), key=repr):
                reordered.update(by_condition[condition])

            data.port_maps[comp_id] = reordered

        # Annotate the port sections with leading/trailing comma flags so the
        # template doesn't need to track them itself.
        outer_port_conditions = {
            p.name: cond for cond, ports in conditional_port_groups.items() for p in ports
        }
        ordered_port_sections = _compute_portlist_events(
            ordered_ports,
            lambda p: p.name,
            outer_port_conditions,
        )

        def expanded_component_port_items(comp_id, items):
            component = comp_id.resolve()
            expanded = []
            for port_name, expression in items:
                alternate = component_port_alternates.get(comp_id, {}).get(port_name)
                if alternate:
                    path, else_expression = alternate
                    if len(path) != 1 or len(path[0].branches) != 1 or path[0].selected != 0:
                        raise NotImplementedError(
                            f"Conditional connection {component.name}.{port_name}: "
                            "else sources currently require one simple ifdef/ifndef condition"
                        )
                    branch_chain = path[0].branches + (ConditionalBranch(kind="else"),)
                    expanded.extend(
                        (
                            port_name,
                            branch_expression,
                            (
                                ConditionalPathFrame(
                                    branches=branch_chain,
                                    selected=selected,
                                ),
                            ),
                        )
                        for selected, branch_expression in enumerate((expression, else_expression))
                    )
                    continue
                port = component.module.ports.find_by_name(port_name)
                declarations = port.conditional_declarations if port is not None else []
                if declarations:
                    expanded.extend(
                        (port_name, expression, path) for path, _direction, _type in declarations
                    )
                else:
                    expanded.append((port_name, expression))
            return expanded

        component_port_sections = {
            comp_id: _compute_portlist_events(
                expanded_component_port_items(
                    comp_id,
                    list(data.port_maps[comp_id].items()),
                ),
                lambda kv: kv[0],
                component_port_conditions.get(comp_id, {}),
            )
            for comp_id in data.port_maps.keys()
        }
        conditional_component_port_sections = {}
        for comp in des.components:
            if not comp.conditional_variants:
                continue
            conditions = [
                variant.condition for variant in comp.conditional_variants if not variant.default
            ]
            defaults = [variant for variant in comp.conditional_variants if variant.default]
            if len(conditions) != 1 or len(defaults) != 1:
                raise NotImplementedError(
                    "Conditional instances require one guarded variant and one default"
                )
            selector_condition = conditions[0]
            variants = []
            for variant in comp.conditional_variants:
                available_ports = set(variant.ports)
                available_parameters = (
                    None if variant.parameters is None else set(variant.parameters)
                )
                port_items = [
                    item
                    for item in expanded_component_port_items(
                        comp._id,
                        list(data.port_maps[comp._id].items()),
                    )
                    if str(item[0]) in available_ports
                ]
                parameter_items = [
                    (parameter.resolve(), value)
                    for parameter, value in comp.parameters.items()
                    if available_parameters is None
                    or parameter.resolve().name in available_parameters
                ]
                branch_condition = (
                    f"!{selector_condition}" if variant.default else variant.condition
                )
                branch_path = normalize_condition_path(branch_condition)

                # The entire instance branch already carries this guard.
                # Remove it from per-port sections to avoid redundant nested
                # `ifdef/`ifndef blocks while preserving unrelated conditions.
                def strip_branch_prefix(path, branch_path=branch_path):
                    path = normalize_condition_path(condition_path=path)
                    if path[: len(branch_path)] == branch_path:
                        return path[len(branch_path) :]
                    return path

                port_conditions = {}
                for port_name, condition in component_port_conditions.get(comp._id, {}).items():
                    remaining = strip_branch_prefix(condition)
                    if remaining:
                        port_conditions[port_name] = remaining

                # Conditional declarations carry their paths inline on each
                # port item, rather than through component_port_conditions.
                # Strip the same already-active branch prefix there as well.
                branch_port_items = []
                for item in port_items:
                    if len(item) < 3:
                        branch_port_items.append(item)
                        continue
                    remaining = strip_branch_prefix(item[2])
                    branch_port_items.append(
                        (item[0], item[1], remaining) if remaining else (item[0], item[1])
                    )
                variants.append(
                    (
                        variant,
                        _compute_portlist_events(
                            branch_port_items,
                            lambda kv: kv[0],
                            port_conditions,
                        ),
                        parameter_items,
                    )
                )
            conditional_component_port_sections[comp._id] = variants
        generate_branch_port_sections = {}
        for comp in des.components:
            branches = getattr(comp.generate_array, "if_", None) or []
            if not any(branch.block.instance.ports is not None for branch in branches):
                continue
            port_items = expanded_component_port_items(
                comp._id, list(data.port_maps[comp._id].items())
            )
            per_branch = {}
            for index, branch in enumerate(branches):
                if branch.block.instance.ports is None:
                    continue
                declared = set(branch.block.instance.ports)
                per_branch[index] = _compute_portlist_events(
                    [item for item in port_items if str(item[0]) in declared],
                    lambda kv: kv[0],
                    component_port_conditions.get(comp._id, {}),
                )
            generate_branch_port_sections[comp._id] = per_branch
        data.infer_net_conditions(component_port_conditions)
        # Explicit design-level conditional assigns (the "else" companion of
        # ifdef_instance): added after condition inference so a user-supplied
        # condition (or deliberate lack of one) is never overridden.
        for ca_lhs, ca_rhs, ca_condition in des.parent.conditional_assigns:
            data.assign_map[ca_lhs] = ca_rhs
            if ca_condition:
                data.assign_conditions[ca_lhs] = normalize_condition_path(ca_condition)
            else:
                data.assign_conditions.pop(ca_lhs, None)
        # Bridge from the port section to intf_exts is statically present iff at
        # least one port is emitted unconditionally — i.e. baseline_ports exists.
        # (When only conditional ports precede intf_exts, the guard above already
        # rejected the case.)
        intf_exts_needs_leading_comma = bool(baseline_ports) and bool(data.intf_exts)

        # Merge the backend-level package_name (CLI/--package-name) with the
        # module's own `imports` list (declared in design.yaml). Order:
        # package_name first if set, then mod.imports, with dedupe so a
        # repeated name doesn't render twice.
        merged_imports: list[str] = []
        seen_imports: set[str] = set()
        for name in ([self.package_name] if self.package_name else []) + list(des.parent.imports):
            if name not in seen_imports:
                merged_imports.append(name)
                seen_imports.add(name)

        # Internal net declarations have no ordering dependency in SV, so sort
        # them alphabetically for readability (they are otherwise emitted in
        # net-creation order, which is effectively random). Opt-in.
        if self.sort_io:
            data.nets = dict(sorted(data.nets.items()))

        out = self.template.render(
            mod=des.parent,
            back=data,
            mod_ports=mod_ports,
            inst_params=inst_params,
            mod_header_params=header_params,
            mod_header_localparams=header_localparams,
            mod_local_params=local_params,
            top_level=top_level,
            desc_comms=self.desc_comms,
            package_name=self.package_name,
            imports=merged_imports,
            conditional_imports=des.parent.conditional_imports,
            conditional_parameters=des.parent.conditional_parameters,
            prologue=des.parent.prologue,
            header_parameter_macros=des.parent.header_parameter_macros,
            epilogue=des.parent.epilogue,
            module_includes=[
                {"condition": condition, "includes": includes}
                for condition, includes in des.parent.module_includes
            ],
            conditionals=conditionals,
            ordered_ports=ordered_ports,
            ordered_port_sections=ordered_port_sections,
            port_conn=self.port_connection,
            component_port_conditions=component_port_conditions,
            component_port_sections=component_port_sections,
            conditional_component_port_sections=conditional_component_port_sections,
            generate_branch_port_sections=generate_branch_port_sections,
            intf_exts_needs_leading_comma=intf_exts_needs_leading_comma,
        )

        return out
