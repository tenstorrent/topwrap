# Copyright (c) 2025-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0

import logging
import re
from dataclasses import asdict
from pathlib import Path
from typing import Dict, Iterable, Mapping, Optional, Union

import yaml

from topwrap import library
from topwrap.backend.kpm.common import Positions
from topwrap.backend.yaml.common.ip_core_schema import (
    IPCoreComplexSignal,
    param_to_ir_param,
    param_type,
)
from topwrap.frontend.yaml.design_schema import (
    DesignDescription,
    DesignInoutFanout,
    DesignIP,
    DesignNodePosition,
    DesignPositionDefinition,
    DesignPositions,
    DesignSectionInterconnect,
    MemoryMap,
    MemoryMapEntry,
)
from topwrap.frontend.yaml.ip_core import IPCoreDescriptionFrontend
from topwrap.interconnects.types import INTERCONNECT_TYPES, InterconnectTypeInfo
from topwrap.model.connections import (
    Clock,
    ConstantConnection,
    InterfaceConnection,
    Port,
    PortConnection,
    PortDirection,
    ReferencedInterface,
    ReferencedIO,
    ReferencedPort,
    Reset,
    ResetPolarity,
)
from topwrap.model.design import ClockDomain, Design, ModuleInstance, ResetDomain
from topwrap.model.hdl_types import (
    Bit,
    Dimensions,
    ElabvalueEvaluator,
    Logic,
    LogicBitSelect,
    LogicSelect,
)
from topwrap.model.interconnect import Interconnect
from topwrap.model.interface import Interface, InterfaceMode
from topwrap.model.memory_map import MemoryMap as IRMemoryMap
from topwrap.model.memory_map import MemoryMapSubordinate
from topwrap.model.misc import (
    ElaboratableValue,
    ExtensionData,
    FileReference,
    Identifier,
    ObjectId,
    Parameter,
)
from topwrap.model.module import Module
from topwrap.plugin.base import (
    IPGenerator,
    IPGeneratorException,
    IPGeneratorNotFoundException,
)
from topwrap.resource_field import RepoReferenceHandler

logger = logging.getLogger(__name__)


# Matches SV unsized (`'0`, `'1`, `'x`, `'z`) and sized (`8'h3F`, `12'd255`,
# `16'b1010`) integer/state literals. We use this to recognize string-valued
# `connections.ports.<inst>.<port>` entries as constant ties rather than
# (failed) external-port lookups. Whitespace is allowed between the size and
# the apostrophe, matching the SV LRM.
_SV_LITERAL_RE = re.compile(
    r"^\s*(?:\d[\d_]*\s*)?'\s*[sS]?[bBoOhHdDxXzZ01]\s*[0-9a-fA-F_xXzZ?]*\s*$"
)
_BARE_EXTERNAL_SLICE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_$]*)(\[[^\]]+\])$")
_PORT_SLICE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_$]*)\[([^:\]]+)(?::([^\]]+))?\]$")


def _is_sv_literal(ref: str) -> bool:
    return bool(_SV_LITERAL_RE.match(ref))


class DesignDescriptionFrontendException(Exception):
    pass


class DesignDescriptionFrontend:
    #: A list of preparsed modules by name
    # Can be referenced either by module id (in the format ":vlnv")
    # or a repo reference (in the format "repo:name")
    _modules: dict[str, Module]

    def __init__(
        self,
        modules: Iterable[Module] = (),
        ip_generators: Mapping[str, IPGenerator] = {},
    ) -> None:
        self._modules = {f":{str(m.id)}": m for m in modules}
        self._ip_generators = ip_generators

    def parse_file(self, path: Path) -> tuple[Design, dict[Identifier, Positions]]:
        """
        Parse a design description YAML file into the IR ``Design``.

        :param path: Path to the design description YAML
        """

        desc = DesignDescription.load(path)
        with self._library_scope(desc, path.parent):
            return self._parse_hier(path, desc, "top" if desc.name is None else desc.name)

    def parse_str(self, source: str) -> tuple[Design, dict[Identifier, Positions]]:
        """
        Parse a string representation of a design description YAML into the IR ``Design``.

        :param source: Design description YAML source
        """

        desc = DesignDescription.from_yaml(source)
        with self._library_scope(desc, Path()):
            return self._parse_hier(None, desc, "top" if desc.name is None else desc.name)

    def _library_scope(self, desc: DesignDescription, base: Path):
        """Make the design's libraries available only during this parse.

        ``base`` is the directory relative library paths are resolved against -
        the design file's own directory, so that a design stays valid wherever
        it is built from.
        """
        from topwrap.config import _resolve_library_uris, library_scope

        libraries = desc.config.libraries if desc.config is not None else {}
        return library_scope(_resolve_library_uris(libraries, base))

    def _parse_memory_maps(self, des: Design, memory_maps: Dict[str, MemoryMap]):
        ir_maps = dict[str, IRMemoryMap]()
        for map_name, memory_map in memory_maps.items():
            map = dict[int, MemoryMapSubordinate]()
            for module_name, entry_or_entries in memory_map.items():
                try:
                    component = des.components.find_by_name_or_error(module_name)
                    if isinstance(entry_or_entries, MemoryMapEntry):
                        # yaml don't specify iface
                        entry: MemoryMapEntry = entry_or_entries
                        ifaces = component.module.interfaces
                        # so there should be only one iface in module
                        if len(ifaces) > 1:
                            raise DesignDescriptionFrontendException(
                                "subordinate has more that one interface, it is needed "
                                "to specify which one needs to be connected"
                            )
                        if len(ifaces) == 0:
                            raise DesignDescriptionFrontendException(
                                "subordinate doesn't have any interface"
                            )
                        ref_iface = ReferencedInterface(instance=component, io=ifaces[0])
                        map[entry.address] = MemoryMapSubordinate(ref_iface, entry.params)
                    else:
                        # yaml specified iface's
                        entries: dict[str, MemoryMapEntry] = entry_or_entries
                        for iface_name, entry in entries.items():
                            iface = component.module.interfaces.find_by_name_or_error(iface_name)
                            ref_iface = ReferencedInterface(instance=component, io=iface)
                            map[entry.address] = MemoryMapSubordinate(ref_iface, entry.params)
                except DesignDescriptionFrontendException as e:
                    logger.warning(
                        f"Skipping subordinate '{module_name}' in address map '{map_name}' "
                        f"because {e}"
                    )
            ir_maps[map_name] = IRMemoryMap(map_name, map)
        des.add_memory_maps(ir_maps)

    def _parse_components(self, desc: DesignDescription, design: Design, source: Optional[Path]):
        # Parse regular component instances
        for cname, ip in desc.ips.items():
            if ip.generate is None:
                cmod = self._get_module(ip)
            elif ip.generate.provider in self._ip_generators:
                base = source.parent if source is not None else Path()
                try:
                    cmod = self._ip_generators[ip.generate.provider](
                        cname, ip.generate.options, base
                    )
                except IPGeneratorException as e:
                    raise type(e)(f"IP '{cname}' (provider '{ip.generate.provider}'): {e}") from e
            else:
                raise IPGeneratorNotFoundException(
                    f"IP '{cname}' uses generator '{ip.generate.provider}', "
                    "which is not provided by any installed plugin"
                )
            design.add_component(
                ModuleInstance(
                    name=cname,
                    module=cmod,
                    generate_array=ip.generate_array,
                    condition=ip.ifdef_instance,
                    conditional_variants=ip.conditional_variants,
                    module_name_expression=ip.module_name_expression,
                    parameter_macro=(
                        None
                        if ip.parameter_macro is None
                        else (
                            ip.parameter_macro.name,
                            tuple(ip.parameter_macro.arguments),
                            ip.parameter_macro.condition,
                        )
                    ),
                )
            )

        # Parse hierarchical design descriptions as more components
        for hname, hdesc in desc.hierarchies.items():
            parsed, _ = self._parse_hier(source, hdesc, hname)
            design.add_component(ModuleInstance(name=hname, module=parsed.parent))

    def _parse_ports(
        self, desc: DesignDescription, mod: Module
    ) -> dict[
        str,
        tuple[
            PortDirection,
            bool,
            Optional[Logic],
            Optional[str],
            object,
            list,
        ],
    ]:
        # The third tuple slot is the user-declared port type (None when only a
        # bare name was given; in that case we still fall back to inferring the
        # type from the inner port the external is connected to, preserving the
        # pre-typed-externals behaviour). The fourth slot is the optional
        # ifdef condition macro from `condition:` on the design-level Signal.
        declared_exts = dict[
            str,
            tuple[
                PortDirection,
                bool,
                Optional[Logic],
                Optional[str],
                object,
                list,
            ],
        ]()
        for is_port, group in ((True, desc.external.ports), (False, desc.external.interfaces)):
            for dir, decls in ((PortDirection.IN, group.input), (PortDirection.OUT, group.output)):
                for d in decls:
                    if is_port:
                        name, type, _, _ = IPCoreDescriptionFrontend.signal_shape(d)
                        explicit_type = None if isinstance(d, str) else type
                        condition = d.condition if isinstance(d, IPCoreComplexSignal) else None
                        condition_path = (
                            d.condition_path if isinstance(d, IPCoreComplexSignal) else None
                        )
                        # A declaration reachable several ways carries a path
                        # per way; the first stands as the port's own so the
                        # single-path case is unchanged.
                        condition_paths = (
                            d.condition_paths if isinstance(d, IPCoreComplexSignal) else None
                        )
                        if condition_paths:
                            condition_path = condition_paths[0]
                    else:
                        name, explicit_type, condition, condition_path = d, None, None, None
                        condition_paths = None
                    own_paths = list(condition_paths or ())
                    if not own_paths and condition_path:
                        own_paths = [condition_path]
                    if name in declared_exts:
                        existing = declared_exts[name]
                        variants = list(existing[5])
                        variants.extend((dir, explicit_type, path) for path in own_paths)
                        declared_exts[name] = (*existing[:5], variants)
                        continue
                    variants = [(dir, explicit_type, path) for path in own_paths]
                    declared_exts[name] = (
                        dir,
                        is_port,
                        explicit_type,
                        condition,
                        condition_path,
                        variants,
                    )
        return declared_exts

    def _parse_connections(
        self,
        desc: DesignDescription,
        design: Design,
        declared_exts: dict[
            str,
            tuple[PortDirection, bool, Optional[Logic], Optional[str], object, list],
        ],
    ):
        for group in (desc.connections.ports, desc.connections.interfaces):
            for comp, maps in group.items():
                for sig, ref in maps.items():
                    try:
                        self._parse_connection(design, declared_exts, comp, sig, ref)
                    except DesignDescriptionFrontendException as e:
                        logger.warning(f"Skipping invalid connection: {e}")

    def _add_ports(
        self,
        mod: Module,
        declared_exts: dict[
            str,
            tuple[PortDirection, bool, Optional[Logic], Optional[str], object, list],
        ],
    ):
        for name, (
            dir,
            port,
            explicit_type,
            condition,
            condition_path,
            variants,
        ) in declared_exts.items():
            if mod.ios.find_by_name(name) is not None:
                continue
            if port:
                external = Port(
                    name=name,
                    direction=dir,
                    type=explicit_type or Bit(),
                    condition=condition,
                    condition_path=condition_path,
                )
                for variant_dir, variant_type, variant_path in variants:
                    external.add_conditional_declaration(
                        variant_path,
                        variant_dir,
                        variant_type or Bit(),
                    )
                mod.add_port(external)
            else:
                logger.warning(
                    f"External interface '{name}' is not connected to anything in the hierarchy so"
                    f" its type cannot be resolved and it will be skipped"
                )
                continue

    def _parse_interconnects(
        self, desc: DesignDescription, design: Design, decls: dict[str, tuple[PortDirection, bool]]
    ):
        for iname, intr in desc.interconnects.items():
            try:
                self._parse_interconnect(design, iname, intr, decls)
            except DesignDescriptionFrontendException as e:
                logger.warning(f"Skipping interconnect '{iname}' because of: {e}")

    def _parse_inout(self, desc: DesignDescription, design: Design):
        for entry in desc.external.ports.inout:
            if isinstance(entry, DesignInoutFanout):
                top_name = entry.name
                fanout = list(entry.fanout)
                explicit_type = self._inout_explicit_type(entry)
                fanout_slices = entry.slices
                condition = entry.condition
                condition_path = entry.condition_path
                direction_overrides = self._direction_overrides(top_name, entry.direction_overrides)
            else:
                # Legacy 2-tuple [comp, port]: the top-level inout name is the
                # same as the inner port name, and there is exactly one fanout.
                comp, io = entry
                # A top port of the same name already exists: suffix `$n`.
                top_name = io
                n = 1
                while design.parent.ports.find_by_name(top_name) is not None:
                    top_name = f"{io}${n}"
                    n += 1
                fanout = [(comp, io)]
                explicit_type = None
                fanout_slices = {}
                condition = None
                condition_path = None
                direction_overrides = {}

            external_port: Optional[Port] = None
            if not fanout:
                # No submodule fanout: declare the boundary inout using the
                # explicit type/bound from the design YAML. This handles
                # pass-through inouts (e.g. an analog pad) that
                # exist at the top boundary but are not connected to any
                # submodule listed in the design.
                port_type = explicit_type if explicit_type is not None else Bit()
                external_port = Port(
                    name=top_name,
                    direction=PortDirection.INOUT,
                    type=port_type,
                    condition=condition,
                    condition_path=condition_path,
                    direction_overrides=direction_overrides,
                )
                design.parent.add_port(external_port)
            for comp, io in fanout:
                try:
                    refio, refsig = self._resolve_ref(design, comp, io)
                    if external_port is None:
                        result = self._parse_external(
                            design,
                            refsig,
                            top_name,
                            PortDirection.INOUT,
                            True,
                            comp,
                            explicit_type=explicit_type,
                            condition=condition,
                            condition_path=condition_path,
                            direction_overrides=direction_overrides,
                        )
                        if not isinstance(result, Port):
                            raise DesignDescriptionFrontendException(
                                "External inout did not resolve to a port"
                            )
                        external_port = result
                    if not isinstance(refio, ReferencedPort):
                        raise DesignDescriptionFrontendException("Not connected to a port")
                except DesignDescriptionFrontendException as e:
                    logger.warning(f"Skipping inout '{comp}.{io}' because: {e}'")
                    continue

                # Per-fanout slice: this component sees `name[upper:lower]`
                # rather than the full inout.
                slice_for_comp = fanout_slices.get(comp) if fanout_slices else None
                target_select = LogicSelect(logic=external_port.type)
                if slice_for_comp is not None:
                    target_select.ops.append(
                        LogicBitSelect(
                            slice=Dimensions(
                                upper=ElaboratableValue(slice_for_comp[0]),
                                lower=ElaboratableValue(slice_for_comp[1]),
                            )
                        )
                    )

                design.add_connection(
                    PortConnection(
                        source=refio,
                        target=ReferencedPort.external(external_port, select=target_select),
                    )
                )

    @staticmethod
    def _inout_explicit_type(entry: DesignInoutFanout) -> Optional[Logic]:
        # Reuse the existing IPCoreComplexSignal-shaped fields (bound/slice)
        # so the inout type knob matches typed in:/out: ports.
        if entry.bound is None and entry.slice is None:
            return None
        complex_sig = IPCoreComplexSignal(name=entry.name, bound=entry.bound, slice=entry.slice)
        _, type, _, _ = IPCoreDescriptionFrontend.signal_shape(complex_sig)
        return type

    @staticmethod
    def _direction_overrides(name: str, overrides: dict[str, str]) -> dict[str, PortDirection]:
        if len(overrides or {}) > 1:
            raise DesignDescriptionFrontendException(
                f"External inout '{name}' has multiple direction_overrides; "
                "only one conditional direction override is supported"
            )
        return {
            condition: PortDirection(direction)
            for condition, direction in (overrides or {}).items()
        }

    def _parse_hier(
        self, source: Optional[Path], desc: DesignDescription, name_hint: str
    ) -> tuple[Design, dict[Identifier, Positions]]:
        design = Design()
        args = {"name": name_hint}
        if desc.vendor is not None:
            args["vendor"] = desc.vendor
        if desc.library is not None:
            args["library"] = desc.library
        if desc.version is not None:
            args["version"] = desc.version
        mod = Module(
            id=Identifier(**args),
            design=design,
            refs=[FileReference(source)] if source else (),
        )

        for pname, pval in desc.parameters.items():
            mod.add_parameter(
                Parameter(
                    name=pname,
                    default_value=param_to_ir_param(pval),
                    type=param_type(pval),
                )
            )

        # Wrapper-level localparams (added after parameters so a localparam may
        # reference a parameter declared above it). Header/body placement is
        # decided by the SV backend based on whether the name is used in a port
        # width, so the caller need not state it here.
        for lpname, lpval in desc.localparams.items():
            mod.add_parameter(
                Parameter(
                    name=lpname,
                    default_value=param_to_ir_param(lpval),
                    is_localparam=True,
                    type=param_type(lpval),
                )
            )

        for import_name in desc.imports:
            mod.add_import(import_name)

        mod._conditional_imports = [
            (ci.condition, list(ci.packages)) for ci in desc.conditional_imports
        ]

        for group in desc.conditional_parameters:
            mod.add_conditional_parameter_group(
                group.condition,
                [
                    Parameter(
                        name=name,
                        default_value=param_to_ir_param(value),
                        type=param_type(value),
                    )
                    for name, value in group.parameters.items()
                ],
            )

        mod._conditional_assigns = [
            (ca.lhs, ca.rhs, ca.condition) for ca in desc.conditional_assigns
        ]

        mod.name_is_expression = bool(desc.name_is_expression)
        mod.prologue = desc.prologue
        mod.epilogue = desc.epilogue
        mod.header_parameter_macros = desc.header_parameter_macros
        mod.connection_conditions = desc.connection_conditions

        for net in desc.nets:
            src_inst = src_port = None
            if net.source is not None:
                src_inst, src_port = net.source
            mod.add_net(
                net.name,
                src_inst,
                src_port,
                list(net.fanout),
                bound=net.bound,
                condition=net.condition,
                condition_path=net.condition_path,
                primitive=net.primitive,
            )

        for inc in desc.module_includes:
            mod.add_module_include(list(inc.includes), inc.condition)

        self._parse_components(desc, design, source)
        self._parse_parameters(desc, design)

        # Gather declarations of external ports and interfaces so that
        # they can be instantiated with the inferred type later on
        declared_exts = self._parse_ports(desc, mod)
        # Parse regular connections between ports, interfaces and externals
        self._parse_connections(desc, design, declared_exts)

        # Parse memory maps, need to be done after interfaces are parsed
        self._parse_memory_maps(design, desc.memory_maps)

        # Realize leftover, internally unconnected, external IO declarations
        self._add_ports(mod, declared_exts)

        # Parse interconnects
        self._parse_interconnects(desc, design, declared_exts)

        # Handle the specific syntax of inout connections
        self._parse_inout(desc, design)

        self._parse_clocks_resets(design, desc)

        self._parse_extensions(design, desc)

        self._parse_config(design, desc)

        positions = {}
        if desc.positions:
            orig_pos_path = Path(desc.positions)
            pos_path = orig_pos_path

            # Try the path as-is
            if not pos_path.exists():
                # Try the path in the same directory as the design, if possible.
                if not pos_path.is_absolute() and source is not None:
                    pos_path = source.absolute().parent / pos_path

            if not pos_path.exists():
                logger.warning(
                    f"Positions file {orig_pos_path} referenced in design does not exist, ignoring."
                )
            else:
                frontend = DesignPositionsFrontend()
                positions = frontend.parse_file(pos_path)

        return design, positions

    def _parse_config(self, des: Design, desc: DesignDescription):
        if desc.config is not None:
            des.add_config(desc.config)

    def _parse_extensions(self, des: Design, desc: DesignDescription):
        for plugin_name, metadata in desc.extensions.items():
            md = ExtensionData(name=plugin_name, data=metadata)
            des.add_extensions(md)

    def _parse_parameters(self, desc: DesignDescription, design: Design):
        for cname, ip in desc.ips.items():
            comp = design.components.find_by_name(cname)
            if comp is None:
                logger.warning(f"Skipping unresolved component: '{cname}'")
                continue
            for pname, val in ip.parameters.items():
                pdef = comp.module.parameters.find_by_name(pname)
                if pdef is None:
                    logger.warning(
                        f"Skipping non-existent parameter '{pname}' of component '{cname}'"
                    )
                    continue

                maybe_param = param_to_ir_param(val)
                assert maybe_param is not None, "Parameter value cannot be None here"

                comp.parameters[pdef._id] = maybe_param

    def _parse_interconnect_managers(
        self,
        des: Design,
        intr: DesignSectionInterconnect,
        ir_intr: Interconnect,
        itype: InterconnectTypeInfo,
        iname: str,
    ):
        def get_refio_from_manager(
            des: Design, mname: str, man: str
        ) -> Optional[ReferencedInterface]:
            try:
                # if sub name is the same as toplevel name,
                # then reference might be to external interface
                # check whether it will resolve to module
                # and if not, then we know its external
                try:
                    refio, _ = self._resolve_ref(des, mname, man)
                except DesignDescriptionFrontendException as e:
                    if mname == des.parent.id.name:
                        refio, _ = self._resolve_ref(des, None, man)
                    else:
                        raise e

                if not isinstance(refio, ReferencedInterface):
                    raise DesignDescriptionFrontendException(
                        "Manager reference is not an interface"
                    )
                else:
                    return refio
            except DesignDescriptionFrontendException as e:
                logger.warning(
                    f"Skipping manager '{man}' for interconnect '{iname}' because of: {e}"
                )

        for mname, mans in intr.managers.items():
            if isinstance(mans, list):
                for man in mans:
                    refio = get_refio_from_manager(des, mname, man)
                    if not refio:
                        continue
                    ir_intr.managers[refio._id] = itype.man_params()
            else:  # Dict
                for man, params in mans.items():
                    refio = get_refio_from_manager(des, mname, man)
                    if not refio:
                        continue
                    ir_intr.managers[refio._id] = itype.man_params.from_dict(params)

    def _parse_interconnect_subordinates(
        self,
        des: Design,
        intr: DesignSectionInterconnect,
        ir_intr: Interconnect,
        itype: InterconnectTypeInfo,
        iname: str,
    ):
        for sname, subs in intr.subordinates.items():
            for sub, params in subs.items():
                try:
                    # if sub name is the same as toplevel name,
                    # then reference might be to external interface
                    # check whether it will resolve to module
                    # and if not, then we know its external
                    try:
                        refio, _ = self._resolve_ref(des, sname, sub)
                    except DesignDescriptionFrontendException as e:
                        if sname == des.parent.id.name:
                            refio, _ = self._resolve_ref(des, None, sub)
                        else:
                            raise e
                    if not isinstance(refio, ReferencedInterface):
                        raise DesignDescriptionFrontendException(
                            "Subordinate reference is not an interface"
                        )

                except DesignDescriptionFrontendException as e:
                    logger.warning(
                        f"Skipping subordinate '{sub}' for interconnect '{iname}' because of: {e}"
                    )
                    continue
                ir_intr.subordinates[refio._id] = itype.sub_params.from_dict(asdict(params))

    def _parse_interconnect(
        self,
        des: Design,
        iname: str,
        intr: DesignSectionInterconnect,
        decls: dict[str, tuple[PortDirection, bool]],
    ):
        itype = INTERCONNECT_TYPES[intr.type]
        params = itype.params.from_dict(intr.params)
        try:
            clock, _ = self._resolve_ref(
                des, *([None, intr.clock] if isinstance(intr.clock, str) else [*intr.clock])
            )
            reset, _ = self._resolve_ref(
                des, *([None, intr.reset] if isinstance(intr.reset, str) else [*intr.reset])
            )
        except DesignDescriptionFrontendException as e:
            raise DesignDescriptionFrontendException(
                "Couldn't resolve a clock or a reset reference"
            ) from e

        if not isinstance(clock, ReferencedPort) or not isinstance(reset, ReferencedPort):
            raise DesignDescriptionFrontendException("Clock or reset is not connected to a port")

        mem_map = None
        try:
            if intr.memory_map is not None:
                if intr.memory_map not in des.memory_maps:
                    raise DesignDescriptionFrontendException(
                        f"Memory map: '{intr.memory_map}' is not defined"
                    )
                else:
                    mem_map = des.memory_maps[intr.memory_map]
        except DesignDescriptionFrontendException as e:
            logger.warning(f"Skipping memory map in '{iname}' interconnect, because of: {e}")

        ir_intr = itype.intercon(
            name=iname, params=params, clock=clock, reset=reset, memory_map=mem_map
        )

        self._add_interconnect_externals(des, iname, intr, decls)
        self._parse_interconnect_managers(des, intr, ir_intr, itype, iname)
        self._parse_interconnect_subordinates(des, intr, ir_intr, itype, iname)

        des.add_interconnect(ir_intr)

    def _infer_interconnect_interface(
        self, intr: DesignSectionInterconnect, des: Design, iname: str
    ) -> tuple[Interface, str]:
        def get_refio_from_connection(
            des: Design, name: str, ref: str
        ) -> Optional[ReferencedInterface]:
            try:
                refio, _ = self._resolve_ref(des, name, ref)
            except DesignDescriptionFrontendException:
                # skip all externals, only ModuleInstances
                return None
            if not isinstance(refio, ReferencedInterface):
                return None
            else:
                return refio

        for mname, mans in intr.managers.items():
            for man in mans:
                refio = get_refio_from_connection(des, mname, man)
                if not refio:
                    continue
                return refio.io, mname
        for sname, subs in intr.subordinates.items():
            for sub, _ in subs.items():
                refio = get_refio_from_connection(des, sname, sub)
                if not refio:
                    continue
                return refio.io, sname

        raise DesignDescriptionFrontendException(
            f"Interconnect '{iname}' has all its connections connecting to external ports;"
            f"Cannot infer interface"
        )

    def _add_interconnect_externals(
        self,
        des: Design,
        iname: str,
        intr: DesignSectionInterconnect,
        decls: dict[str, tuple[PortDirection, bool]],
    ):
        """
        add all external interfaces used by this interconnect to the design
        """

        def add_external(
            des: Design,
            name: str,
            decls: dict[str, tuple[PortDirection, bool]],
            mode: InterfaceMode,
        ):
            intf = des.parent.ios.find_by_name(name)
            if intf is None:
                if name in decls:
                    logger.debug(f"adding external interconnect({iname}) interface: {name}")

                    # This interface doesn't exist, we only describe definitions and signals
                    # of what to infer from external interface connected to interconnect
                    conn_to = Interface(
                        "dummy",
                        mode,
                        source.definition,
                        source.signals,
                        parameters=source.parameters,
                    )
                    conn_to.parent = source.parent

                    self._parse_external(des, conn_to, name, decls[name][0], decls[name][1], comp)
                    del decls[name]

        source, comp = self._infer_interconnect_interface(intr, des, iname)

        for _, mans in intr.managers.items():
            for man in mans:
                add_external(des, man, decls, InterfaceMode.SUBORDINATE)

        for _, subs in intr.subordinates.items():
            for sub, _ in subs.items():
                add_external(des, sub, decls, InterfaceMode.MANAGER)

    def _resolve_ref(
        self, des: Design, comp: Optional[str], io: str
    ) -> tuple[ReferencedIO, Union[Port, Interface]]:
        """
        Resolve a YAML-styled reference (described by the ``Signal`` type from
        ``ip_desc.py``) to a port of interface, to our IR's ``ReferencedIO``.

        :param des: Current design hierarchy
        :param comp: The name of the component containing the referenced IO.
            If ``None`` then the reference is to an external port
        :param io: The name of the referenced IO
        """

        slice_match = _PORT_SLICE_RE.match(io)
        base_io = slice_match.group(1) if slice_match is not None else io

        if comp is None:
            target_comp = None
            target_sig = des.parent.ios.find_by_name(base_io)
            if target_sig is None:
                raise DesignDescriptionFrontendException(
                    f"Design YAML references non-existent external: '{io}'"
                )
        else:
            target_comp = des.components.find_by_name(comp)
            if target_comp is None:
                raise DesignDescriptionFrontendException(
                    f"Design YAML contains an unresolved component: '{comp}'"
                )
            target_sig = target_comp.module.ios.find_by_name(base_io)
            if target_sig is None:
                raise DesignDescriptionFrontendException(
                    f"Design YAML references non-existent IO: '{io}' in component: '{comp}'"
                )
        refio = (
            ReferencedInterface(instance=target_comp, io=target_sig)
            if isinstance(target_sig, Interface)
            else ReferencedPort(instance=target_comp, io=target_sig)
        )
        if slice_match is not None:
            if not isinstance(refio, ReferencedPort):
                raise DesignDescriptionFrontendException(
                    f"Attempted sliced reference to interface: '{comp}.{io}'"
                )
            upper = slice_match.group(2).strip()
            lower = (slice_match.group(3) or upper).strip()
            refio.select.ops.append(
                LogicBitSelect(
                    slice=Dimensions(
                        upper=ElaboratableValue(upper),
                        lower=ElaboratableValue(lower),
                    )
                )
            )
        return refio, target_sig

    def _parse_connection(  # noqa: C901
        self,
        des: Design,
        decls: dict[str, tuple[PortDirection, bool, Optional[Logic], Optional[str]]],
        comp: str,
        sig: str,
        ref: Union[int, str, tuple[str, str]],
    ):
        refio, refsig = self._resolve_ref(des, comp, sig)
        inverted = False

        # Try parse the ref if it's inverted
        if isinstance(ref, str) and ref.startswith("~"):
            inverted = True
            ref = ref[1:]
            ref = yaml.safe_load(ref)
            pass

        if isinstance(ref, int) or (isinstance(ref, str) and _is_sv_literal(ref)):
            if inverted:
                raise DesignDescriptionFrontendException(
                    f"Attempted to invert a constant value: '{comp}.{sig} -> ~{ref}'"
                )
            if not isinstance(refio, ReferencedPort):
                raise DesignDescriptionFrontendException(
                    f"Attempted expression connection to an interface: '{comp}.{sig} -> {ref}'"
                )
            des.add_connection(ConstantConnection(source=ElaboratableValue(ref), target=refio))
            return
        elif isinstance(ref, str):
            # Empty string means an explicitly open (unconnected) port.
            if ref == "":
                if not isinstance(refio, ReferencedPort):
                    raise DesignDescriptionFrontendException(
                        f"Attempted open connection to an interface: '{comp}.{sig} -> (open)'"
                    )
                des.add_connection(ConstantConnection(source=ElaboratableValue(""), target=refio))
                return
            if ref.strip().startswith("{"):
                raise DesignDescriptionFrontendException(
                    "Inline SystemVerilog concatenations are not supported"
                )
            # An expression of a generate_array's index variable, e.g.
            # ``(1)'(k)`` driving a per-iteration constant.
            loop = getattr(des.components.find_by_name(comp), "generate_array", None)
            index_var = getattr(loop, "index_var", None)
            if (
                index_var
                and re.search(r"[()'+\-*/%<>?:&|^~]", ref)
                and re.search(rf"(?<![A-Za-z0-9_$]){re.escape(index_var)}(?![A-Za-z0-9_$])", ref)
            ):
                if not isinstance(refio, ReferencedPort):
                    raise DesignDescriptionFrontendException(
                        f"Attempted loop expression connection to an interface: "
                        f"'{comp}.{sig} -> {ref}'"
                    )
                des.add_connection(ConstantConnection(source=ElaboratableValue(ref), target=refio))
                return
            # ``MTIP[8]`` / ``bus[7:0]`` on a declared external port.
            slice_match = _BARE_EXTERNAL_SLICE_RE.match(ref.strip())
            if slice_match is not None:
                ext_base = slice_match.group(1)
                if des.parent.ios.find_by_name(ext_base) is not None or ext_base in decls:
                    if not isinstance(refio, ReferencedPort):
                        raise DesignDescriptionFrontendException(
                            f"Attempted sliced external connection to an interface: "
                            f"'{comp}.{sig} -> {ref}'"
                        )
                    des.add_connection(
                        ConstantConnection(source=ElaboratableValue(ref), target=refio)
                    )
                    return
            # ``top.tracedStruct.member`` when ``top.tracedStruct`` is a declared
            # external port: drive the component port from that SV expression.
            if "." in ref and not _is_sv_literal(ref):
                ext_base, _member = ref.split(".", 1)
                if des.parent.ios.find_by_name(ext_base) is not None or ext_base in decls:
                    if not isinstance(refio, ReferencedPort):
                        raise DesignDescriptionFrontendException(
                            f"Attempted struct-member connection to an interface: "
                            f"'{comp}.{sig} -> {ref}'"
                        )
                    des.add_connection(
                        ConstantConnection(source=ElaboratableValue(ref), target=refio)
                    )
                    return
            external = des.parent.ios.find_by_name(ref)
            if external is None:
                if ref in decls:
                    (
                        dir_,
                        is_port_,
                        explicit_type_,
                        condition_,
                        condition_path_,
                        variants_,
                    ) = decls[ref]
                    if (
                        explicit_type_ is None
                        and isinstance(refio, ReferencedPort)
                        and len(refio.select.ops) == 1
                        and isinstance(refio.select.ops[0], LogicBitSelect)
                        and refio.select.ops[0].slice.upper == refio.select.ops[0].slice.lower
                    ):
                        explicit_type_ = Bit()
                    external = self._parse_external(
                        des,
                        refsig,
                        ref,
                        dir_,
                        is_port_,
                        comp,
                        explicit_type=explicit_type_,
                        condition=condition_,
                        condition_path=condition_path_,
                        conditional_declarations=variants_,
                    )
                    del decls[ref]
                else:
                    raise DesignDescriptionFrontendException(
                        f"Connection to non-existent external: '{comp}.{sig} -> {ref}'"
                    )
            srcref = (
                ReferencedInterface.external(external)
                if isinstance(external, Interface)
                else ReferencedPort.external(external)
            )
        else:
            # Source ref is a sequence. The 2-element form
            # ``[src_inst, src_port]`` is the full-port reference. The
            # 4-element form ``[src_inst, src_port, upper, lower]`` adds
            # a bit-select slice — the source is wired as
            # ``src_inst.src_port[upper:lower]``, exposing only that
            # subrange to the target. Mirrors the per-fanout-slice shape
            # ``_parse_inout`` already uses for inout fanouts.
            srcref, _ = self._resolve_ref(des, ref[0], ref[1])
            if len(ref) >= 4 and isinstance(srcref, ReferencedPort):
                srcref.select.ops.append(
                    LogicBitSelect(
                        slice=Dimensions(
                            upper=ElaboratableValue(ref[2]),
                            lower=ElaboratableValue(ref[3]),
                        )
                    )
                )

        if isinstance(srcref, ReferencedPort) and isinstance(refio, ReferencedPort):
            des.add_connection(PortConnection(source=srcref, target=refio, invert=inverted))
        elif isinstance(srcref, ReferencedInterface) and isinstance(refio, ReferencedInterface):
            if inverted:
                raise DesignDescriptionFrontendException(
                    f"Attempted to invert an interface connection: '{comp}.{sig} -> ~{ref}'."
                )

            des.add_connection(InterfaceConnection(source=srcref, target=refio))
        else:
            raise DesignDescriptionFrontendException(
                f"IO type mismatch: '{comp}.{sig}' is {type(refio)}, but '{ref}' is {type(srcref)}"
            )

    def _parse_external(
        self,
        des: Design,
        conn_to: Union[Port, Interface],
        name: str,
        dir: PortDirection,
        is_port: bool,
        comp: str,
        explicit_type: Optional[Logic] = None,
        condition: Optional[str] = None,
        condition_path=None,
        conditional_declarations=None,
        direction_overrides: Optional[dict[str, PortDirection]] = None,
    ) -> Union[Port, Interface]:
        """
        Add an external IO to the design. The type is taken from the explicit
        declaration in design.yaml when present, otherwise inferred from the
        inner port the external is wired to.
        """
        if isinstance(conn_to, Port):
            if not is_port:
                raise DesignDescriptionFrontendException(
                    f"External '{name}' was declared as an interface, but tries to represent a port"
                )
            io = Port(
                name=name,
                direction=dir,
                type=explicit_type if explicit_type is not None else conn_to.type,
                condition=condition,
                condition_path=condition_path,
                direction_overrides=direction_overrides,
            )
            for variant_dir, variant_type, variant_path in conditional_declarations or []:
                io.add_conditional_declaration(
                    variant_path,
                    variant_dir,
                    variant_type or Bit(),
                )
            des.parent.add_port(io)
        else:
            if is_port:
                raise DesignDescriptionFrontendException(
                    f"External '{name}' was declared as a port, but tries to represent an interface"
                )
            if (
                conn_to.mode == InterfaceMode.MANAGER
                and dir != PortDirection.OUT
                or conn_to.mode == InterfaceMode.SUBORDINATE
                and dir != PortDirection.IN
            ):
                raise DesignDescriptionFrontendException(
                    f"External interface '{name}' was declared as {dir}, "
                    f"but is connected to {conn_to.mode}"
                )

            inst = des.components.find_by_name_or_error(comp)
            params, _ = ElabvalueEvaluator.resolve_intf_values(conn_to, inst.parameters)

            # maybe we should pass clock, reset, size too?
            io = Interface(
                name=name,
                mode=conn_to.mode,
                definition=conn_to.definition,
                signals={s: None for s in conn_to.signals},
                parameters=params,
            )
            des.parent.add_interface(io)

        return io

    def _get_module(self, ip: DesignIP) -> Module:
        from topwrap.repo.user_repo import Core

        if ip.core is not None:
            mod = self._modules.get(":" + ip.core)
            if mod is not None:
                return mod
            try:
                path = library.resolve_module(ip.core)
            except library.LibraryError as e:
                raise DesignDescriptionFrontendException(str(e)) from e
            mod = IPCoreDescriptionFrontend().parse_file(path)
            mod = self._modules.setdefault(":" + str(mod.id), mod)
            self._modules[":" + ip.core] = mod
            return mod

        if isinstance(ip.file, RepoReferenceHandler):
            key = list(ip.file.args)[0] + ":" + ip.file.value
            mod = self._modules.get(key)
            if mod is not None:
                return mod
            mod = ip.file.to_resource(Core).top
            id_key = ":" + str(mod.id)
            if id_key in self._modules:
                mod = self._modules[id_key]
            else:
                self._modules[id_key] = mod
            self._modules[key] = mod
        else:
            key = ":" + str(ip.module.id)
            mod = self._modules.get(key)
            if mod is None:
                mod = IPCoreDescriptionFrontend().parse_file(ip.path)
                self._modules[key] = mod

        return mod

    def _parse_clock_reset_domains(self, design: Design, desc: DesignDescription):
        for name, domain in desc.clock_domains.items():
            if isinstance(domain.signal, str):
                comp = None
                sig = domain.signal
            else:
                comp, sig = domain.signal

            refio, _ = self._resolve_ref(design, comp, sig)

            if isinstance(refio, ReferencedInterface):
                raise DesignDescriptionFrontendException(
                    f"Attempted to use interface '{domain.signal}' as clock signal"
                )

            design.add_clock_domain(
                ClockDomain(
                    name=name,
                    clock=refio,
                )
            )

        for name, domain in desc.reset_domains.items():
            if isinstance(domain.signal, str):
                comp = None
                sig = domain.signal
            else:
                comp, sig = domain.signal

            refio, _ = self._resolve_ref(design, comp, sig)

            if isinstance(refio, ReferencedInterface):
                raise DesignDescriptionFrontendException(
                    f"Attempted to use interface '{domain.signal}' as reset signal"
                )

            synchronous_to = (
                design.clock_domains.find_by_name(domain.synchronous_to)
                if domain.synchronous_to is not None
                else None
            )

            if synchronous_to is None and domain.synchronous_to is not None:
                raise DesignDescriptionFrontendException(
                    f"Attempted to use non-existent clock domain '{domain.synchronous_to}'"
                    f" for reset domain '{name}'"
                )

            design.add_reset_domain(
                ResetDomain(
                    name=name,
                    reset=refio,
                    polarity=ResetPolarity(domain.polarity),
                    synchronous_to=synchronous_to,
                )
            )

    def _parse_clock_reset_assignments(
        self, design: Design, name: str, mod: Module, ip: DesignIP
    ) -> tuple[dict[ObjectId[Clock], ClockDomain], dict[ObjectId[Reset], ResetDomain]]:
        clock_dom_names = {}
        for cname, dname in ip.clocks.items():
            clock = mod.clocks.find_by_name(cname)
            if clock is None:
                raise DesignDescriptionFrontendException(
                    f"Instance '{name}' of module '{mod.id.name}' references "
                    f"non-existent clock '{cname}'"
                )
            clock_dom_names[clock._id] = dname

        # Assign default domain to all unmentioned clocks
        for clock in mod.clocks:
            if clock._id in clock_dom_names:
                continue
            clock_dom_names[clock._id] = "default"

        reset_dom_names = {}
        for rname, dname in ip.resets.items():
            reset = mod.resets.find_by_name(rname)
            if reset is None:
                raise DesignDescriptionFrontendException(
                    f"Instance '{name}' of module '{mod.id.name}' references "
                    f"non-existent reset '{rname}'"
                )
            reset_dom_names[reset._id] = dname

        # Assign default domain to all unmentioned resets
        for reset in mod.resets:
            if reset._id in reset_dom_names:
                continue
            reset_dom_names[reset._id] = "default"

        clocks = {}
        for cid, dname in clock_dom_names.items():
            dom = design.clock_domains.find_by_name(dname)
            if dom is None:
                raise DesignDescriptionFrontendException(
                    f"Clock '{cid.resolve().name}' of instance '{name}' of "
                    f"module '{mod.id.name}' references non-existent clock domain '{dname}'"
                )
            clocks[cid] = dom

        resets = {}
        for rid, dname in reset_dom_names.items():
            dom = design.reset_domains.find_by_name(dname)
            if dom is None:
                raise DesignDescriptionFrontendException(
                    f"Reset '{rid.resolve().name}' of instance '{name}' of "
                    f"module '{mod.id.name}' references non-existent reset domain '{dname}'"
                )
            resets[rid] = dom

        return clocks, resets

    def _parse_clocks_resets(self, design: Design, desc: DesignDescription):
        self._parse_clock_reset_domains(design, desc)

        for cname, ip in desc.ips.items():
            inst = design.components.find_by_name(cname)
            assert inst is not None
            clocks, resets = self._parse_clock_reset_assignments(design, cname, inst.module, ip)

            inst.clocks.update(clocks)
            inst.resets.update(resets)

        design.lower_domains()


class DesignPositionsFrontend:
    def parse_file(self, path: Path) -> dict[Identifier, Positions]:
        """
        Parse a design positions YAML file and apply positions to the given module.

        :param path: Path to the design positions YAML
        :param module: Module to apply positions to
        """

        desc = DesignPositions.load(path)
        return self._parse(desc)

    def parse_str(self, source: str) -> dict[Identifier, Positions]:
        """
        Parse a string representation of a design positions YAML file and apply positions to
        the given module.

        :param source: String containing the design positions YAML source
        :param module: Module to apply positions to
        """

        desc = DesignPositions.from_yaml(source)
        return self._parse(desc)

    def _parse(self, positions: DesignPositions) -> dict[Identifier, Positions]:
        return {pos.id: self._parse_def(pos) for pos in positions.modules}

    def _parse_def(self, positions: DesignPositionDefinition) -> Positions:
        def _handle_nodes(nodes: list[DesignNodePosition], tgt: dict[str, tuple[float, float]]):
            for node in nodes:
                tgt[node.name] = node.position

        out = Positions()

        out.identifier = positions.identifier
        _handle_nodes(positions.components, out.components)
        _handle_nodes(positions.externals, out.externals)
        _handle_nodes(positions.constants, out.constants)
        _handle_nodes(positions.clock_domains, out.clock_domains)
        _handle_nodes(positions.reset_domains, out.reset_domains)
        _handle_nodes(positions.interconnects, out.interconnects)

        for inv in positions.inverters:
            if isinstance(inv.source, str):
                sinst = None
                sio = inv.source
            else:
                assert isinstance(inv.source, tuple)
                sinst = inv.source[0]
                sio = inv.source[1]

            if isinstance(inv.target, str):
                tinst = None
                tio = inv.target
            else:
                assert isinstance(inv.target, tuple)
                tinst = inv.target[0]
                tio = inv.target[1]

            out.inverters[((sinst, sio), (tinst, tio))] = inv.position

        return out
