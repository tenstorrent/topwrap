# Copyright (c) 2021-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0
from dataclasses import field, fields
from functools import cached_property
from pathlib import Path
from typing import Any, ClassVar, Dict, Iterator, List, Literal, Optional, Tuple, Type, Union

import marshmallow
import marshmallow_dataclass

from topwrap.backend.yaml.common.ip_core_schema import (
    IPCoreComplexSignal,
    IPCoreDescription,
    IPCoreParameter,
    IPCoreParameterField,
    Signal,
)
from topwrap.common_serdes import (
    HexInt,
    HexIntField,
    MarshmallowDataclassExtensions,
    ResourcePathT,
    ext_field,
)
from topwrap.hdl_parsers_utils import PortDirection
from topwrap.interconnects.types import INTERCONNECT_TYPES
from topwrap.model.condition import ConditionalPathFrame
from topwrap.model.config import ConfigDescription
from topwrap.model.misc import Identifier


@marshmallow_dataclass.dataclass(frozen=True)
class DesignIPGenerate(MarshmallowDataclassExtensions):
    #: Name of an IP generator provided by a plugin
    provider: str
    #: Provider-specific options, passed to the generator as-is
    options: Dict[str, Any] = ext_field(dict)


@marshmallow_dataclass.dataclass(frozen=True)
class InstanceSpec(MarshmallowDataclassExtensions):
    """Instance specification within a case/if block."""

    module: str
    """Module name to instantiate"""

    name: str
    """Instance name"""

    parameters: Dict[str, Any] = ext_field(dict)
    """Parameter overrides for this instance"""

    ports: Optional[List[str]] = ext_field(None)
    """Ports this branch's module declares; when set, only these pins are emitted"""


@marshmallow_dataclass.dataclass(frozen=True)
class BlockSpec(MarshmallowDataclassExtensions):
    """Block specification for case branch or if branch."""

    name: str
    """Begin block name"""

    instance: InstanceSpec
    """Instance to create within this block"""


@marshmallow_dataclass.dataclass(frozen=True)
class CaseSpec(MarshmallowDataclassExtensions):
    """Case statement conditional specification."""

    condition: str
    """Expression for case (e.g., 'c < NUM_CORES')"""

    cases: Dict[int, BlockSpec]
    """Map of case values to blocks"""


@marshmallow_dataclass.dataclass(frozen=True)
class IfBranchSpec(MarshmallowDataclassExtensions):
    """Single if/elseif/else branch specification."""

    block: BlockSpec
    """Block to execute for this branch"""

    condition: Optional[str] = ext_field(None)
    """Condition for 'if' (first branch)"""

    elseif: Optional[str] = ext_field(None)
    """Condition for 'elseif' branches"""

    else_: Optional[bool] = ext_field(None, data_key="else")
    """True for 'else' branch (no condition)"""


@marshmallow_dataclass.dataclass(frozen=True)
class GenerateArraySpec(MarshmallowDataclassExtensions):
    """Specification for generating genvar loops (with optional conditionals)."""

    generate_name: str
    """Name for the generate block (e.g., 'cores')"""

    size: Union[int, str]
    """Loop bound - can be literal integer or parameter name"""

    index_var: str = "c"
    """Genvar variable name (default 'c')"""

    # Simple instantiation (no conditional)
    module: Optional[str] = ext_field(None)
    """Module name for simple (non-conditional) instantiation"""

    instance_name: Optional[str] = ext_field(None)
    """Instance name for simple instantiation"""

    parameters: Dict[str, Any] = ext_field(dict)
    """Parameters for simple instantiation"""

    # Conditional: case statement
    case: Optional[CaseSpec] = ext_field(None)
    """Case statement conditional specification"""

    # Conditional: if/elseif/else
    if_: Optional[List[IfBranchSpec]] = ext_field(None, data_key="if")
    """If/elseif/else conditional specification"""


@marshmallow_dataclass.dataclass(frozen=True)
class ConditionalInstanceVariant(MarshmallowDataclassExtensions):
    """One preprocessor-selected interface for a component instance."""

    ports: List[str]
    """Ports available on the selected module implementation."""

    module: Optional[str] = ext_field(None)
    """SystemVerilog module instantiated by this branch."""

    parameters: Optional[List[str]] = ext_field(None)
    """Parameters available on the selected module implementation.

    ``None`` preserves the legacy behavior where all component parameter
    mappings are emitted.  A list filters the mappings for this branch in the
    same way that ``ports`` filters port mappings.
    """

    condition: Optional[str] = ext_field(None)
    """Preprocessor symbol selecting this variant."""

    default: bool = ext_field(False)
    """Whether this is the final `else` branch."""


@marshmallow_dataclass.dataclass(frozen=True)
class DesignParameterMacro(MarshmallowDataclassExtensions):
    r"""A macro supplying an instance's whole parameter list.

    Emitted verbatim as ``\`name(arguments...)`` at the head of the instance's
    ``#()``. The macro's expansion is opaque here: a design may bundle a
    configuration and the types derived from it behind one name, and this
    carries that name rather than restating what it expands to.
    """

    name: str
    arguments: List[str] = ext_field(list)
    """Macro arguments, emitted comma-separated. Empty means no argument list
    at all, so the macro is referenced bare."""

    condition: Optional[str] = ext_field(None)
    """Preprocessor symbol guarding the macro, as elsewhere."""


@marshmallow_dataclass.dataclass(frozen=True)
class DesignIP(MarshmallowDataclassExtensions):
    #: Reference to an IP core description file.
    #: Exactly one of ``file``, ``core`` and ``generate`` must be set.
    file: Optional[ResourcePathT] = ext_field(None)
    #: FuseSoC VLNV of a module provided by a registered library (may be
    #: partial, e.g. just the name).
    core: Optional[str] = ext_field(None)
    #: Module generated by a plugin-provided IP generator.
    generate: Optional[DesignIPGenerate] = ext_field(None)
    parameters: Dict[str, IPCoreParameter] = ext_field(
        dict,
        self_cleanup=True,
        deep_cleanup=True,
        marshmallow_field=marshmallow.fields.Dict(
            keys=marshmallow.fields.Str(),
            values=IPCoreParameterField(),
        ),
    )
    parameter_macro: Optional[DesignParameterMacro] = ext_field(None)
    # Emit this verbatim as the instantiated module's name. A subtree
    # built once per configuration is named by a macro, so the parent
    # picks one without being regenerated.
    module_name_expression: Optional[str] = ext_field(None)
    clocks: dict[str, str] = ext_field(dict)
    resets: dict[str, str] = ext_field(dict)
    generate_array: Optional[GenerateArraySpec] = ext_field(None)
    ifdef_instance: Optional[str] = ext_field(None)
    conditional_variants: Optional[List[ConditionalInstanceVariant]] = ext_field(None)

    @marshmallow.validates_schema
    def _validate_source(self, data: Dict[str, Any], **kwargs: Any):
        if sum(data.get(k) is not None for k in ("file", "core", "generate")) != 1:
            raise marshmallow.ValidationError(
                "exactly one of 'file', 'core' or 'generate' must be set", field_name="core"
            )

    @cached_property
    def module(self):
        if self.file is None:
            raise ValueError("DesignIP.module is only available for 'file'-based IPs")
        return IPCoreDescription.load(self.path)

    @property
    def path(self):
        if self.file is None:
            raise ValueError("DesignIP.path is only available for 'file'-based IPs")
        return self.file.to_path()


def _signal_name(sig: Signal) -> str:
    """Extract the bare name from any of the `Signal` union shapes."""
    if isinstance(sig, IPCoreComplexSignal):
        return sig.name
    if isinstance(sig, str):
        return sig
    return sig[0]


_T = Union[str, int]


@marshmallow_dataclass.dataclass(frozen=True)
class DesignInoutFanout(MarshmallowDataclassExtensions):
    """Top-level inout port wired to multiple component ports.

    Allows one external inout to fan out to several components.  The legacy
    2-tuple form ``[comp, port]`` is still accepted alongside this dict form.
    """

    name: str
    fanout: List[Tuple[str, str]] = ext_field(list, inline_depth=1)
    #: Packed-array bounds. ``(upper, lower)`` for one-dim; a tuple of
    #: pairs for multi-dim. Same shape contract as
    #: ``IPCoreComplexSignal.bound`` — tuples (not lists) so the parent
    #: dataclass stays hashable.
    bound: Optional[Union[Tuple[_T, _T], Tuple[Tuple[_T, _T], ...]]] = ext_field(None)
    slice: Optional[Tuple[_T, _T]] = ext_field(None)
    #: Per-fanout slice into the external inout, keyed by component instance
    #: name (e.g. ``{"ls": (1, 0), "mc": (3, 2)}``). When set, that fanout
    #: entry's component port connects to ``name[upper:lower]`` rather than
    #: the full external inout.
    slices: Dict[str, Tuple[_T, _T]] = ext_field(dict)
    #: Optional `ifdef` macro name. Overrides each component's IP-YAML
    #: condition for the inout fanout port-map — the same component port
    #: may appear under multiple IP-YAML conditions (e.g. both `VERILATOR`
    #: and `SENSOR_EN`), but the design knows which one is
    #: authoritative at this assembly level.
    condition: Optional[str] = ext_field(None)
    condition_path: Optional[Tuple[ConditionalPathFrame, ...]] = ext_field(None)
    #: Optional condition -> direction override for declaration-only tool
    #: variants. At most one entry is supported. Example:
    #: {"VERILATOR": "out"} emits the same port as output under VERILATOR
    #: and keeps the normal direction otherwise.
    direction_overrides: Dict[str, str] = ext_field(dict)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignExternalPorts(MarshmallowDataclassExtensions):
    input: List[Signal] = ext_field(list, data_key="in", inline_depth=1)
    output: List[Signal] = ext_field(list, data_key="out", inline_depth=1)
    inout: List[Union[Tuple[str, str], DesignInoutFanout]] = ext_field(list, inline_depth=1)

    @cached_property
    def flat(self):
        return [
            *(_signal_name(s) for s in self.input),
            *(_signal_name(s) for s in self.output),
            *[e if isinstance(e, tuple) else e.name for e in self.inout],
        ]

    @cached_property
    def as_dict(
        self,
    ) -> Dict[PortDirection, Union[List[Signal], List[Union[Tuple[str, str], DesignInoutFanout]]]]:
        return {
            PortDirection.IN: self.input,
            PortDirection.OUT: self.output,
            PortDirection.INOUT: self.inout,
        }


@marshmallow_dataclass.dataclass(frozen=True)
class DesignExternalIntfs(MarshmallowDataclassExtensions):
    input: List[str] = ext_field(list, data_key="in")
    output: List[str] = ext_field(list, data_key="out")

    @cached_property
    def flat(self):
        return [*self.input, *self.output]

    @cached_property
    def as_dict(self):
        return {PortDirection.IN: self.input, PortDirection.OUT: self.output}


@marshmallow_dataclass.dataclass(frozen=True)
class DesignExternalSection(MarshmallowDataclassExtensions):
    ports: DesignExternalPorts = ext_field(DesignExternalPorts)
    interfaces: DesignExternalIntfs = ext_field(DesignExternalIntfs)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignSectionInterconnect(MarshmallowDataclassExtensions):
    @marshmallow_dataclass.dataclass(frozen=True)
    class Subordinate:
        address: HexInt = field(metadata={"marshmallow_field": HexIntField()})
        size: HexInt = field(metadata={"marshmallow_field": HexIntField()})

    @marshmallow.validates("type")
    def _validate_type(self, type: str) -> bool:
        if type not in INTERCONNECT_TYPES:
            raise marshmallow.ValidationError(f"Invalid interconnect type: '{type}'")
        return True

    type: str
    clock: Union[str, Tuple[str, str]] = ext_field(inline_depth=0)
    reset: Union[str, Tuple[str, str]] = ext_field(inline_depth=0)
    params: Dict[str, Any] = ext_field(dict)
    managers: Dict[str, Union[List[str], Dict[str, Dict[str, Any]]]] = ext_field(dict)
    subordinates: Dict[str, Dict[str, Subordinate]] = ext_field(dict)
    memory_map: Optional[str] = ext_field(None)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignSectionClockDomain(MarshmallowDataclassExtensions):
    signal: Union[str, Tuple[str, str]]


@marshmallow_dataclass.dataclass(frozen=True)
class DesignSectionResetDomain(MarshmallowDataclassExtensions):
    signal: Union[str, Tuple[str, str]]
    polarity: Union[Literal["active low"], Literal["active high"]]
    synchronous_to: Optional[str] = ext_field(None)


# Connection ref shapes:
#   Target dictionary keys may select a sink range using ``port[upper:lower]``.
#   int / str        — constant or external port name.
#   (str, str)       — full-port reference to ``inst.port``.
#   (str, str, T, T) — bit-selected reference to
#                      ``inst.port[upper:lower]``. ``T`` follows the
#                      rest of the schema's ``_T = Union[str, int]``
#                      so the bounds can be symbolic expressions
#                      (resolved at SV elaboration time).
DS_PortsT = Dict[str, Dict[str, Union[int, str, Tuple[str, str], Tuple[str, str, _T, _T]]]]
DS_InterfacesT = Dict[str, Dict[str, Union[str, Tuple[str, str]]]]


class PortsField(marshmallow.fields.Dict):
    def _serialize(self, value: DS_PortsT, attr: Optional[str], obj: Any, **kwargs: Any):
        for _, mod_data in value.items():
            for port, tgt in mod_data.items():
                if isinstance(tgt, tuple):
                    continue
                try:
                    tgt = int(tgt)
                except ValueError:
                    pass
                mod_data[port] = tgt
        return super()._serialize(value, attr, obj, **kwargs)


@marshmallow_dataclass.dataclass(frozen=True)
class ConnectionsSection(MarshmallowDataclassExtensions):
    ports: DS_PortsT = ext_field(
        dict, deep_cleanup=True, inline_depth=2, marshmallow_field=PortsField()
    )
    interfaces: DS_InterfacesT = ext_field(dict, deep_cleanup=True, inline_depth=2)


@marshmallow_dataclass.dataclass(frozen=True)
class MemoryMapEntry(MarshmallowDataclassExtensions):
    address: int
    params: dict[str, Any] = field(default_factory=dict)

    class Meta:
        unknown = marshmallow.INCLUDE

    @marshmallow.post_load()
    def collect_params(self, data: dict[str, Any], **kwargs: Dict[Any, Any]):
        known_fields = {f.name for f in fields(MemoryMapEntry)}
        extra = {k: v for k, v in data.items() if k not in known_fields}

        for k in extra:
            data.pop(k)

        if "params" in data:
            params = data["params"]
            if not isinstance(params, dict):
                raise marshmallow.ValidationError(
                    f"Invalid memory map entry: 'params' must be a dictionary, got {params}"
                )

            duplicate_keys = set(params.keys()).intersection(set(extra.keys()))
            if duplicate_keys:
                raise marshmallow.ValidationError(
                    f"Invalid memory map entry: duplicate keys "
                    f"{', '.join(map(str, duplicate_keys))}"
                )
            params.update(extra)
        else:
            data["params"] = extra

        return data


MemoryMapSubordinate = Union[MemoryMapEntry, dict[str, MemoryMapEntry]]
MemoryMap = dict[str, MemoryMapSubordinate]  # key is module_name


class DesignDescriptionSchema(marshmallow.Schema):
    """
    Schema class providing exception message formatting
    """

    def handle_error(
        self, error: marshmallow.ValidationError, data: Any, *, many: bool, **kwargs: Any
    ):
        SKIPPED_KEYS = ("value", "_schema")

        stack: list[tuple[Any, str]] = []
        final: list[tuple[str, str]] = []
        if type(error.messages) is not dict:
            raise TypeError
        for k in error.messages.keys():
            stack.append((error.messages[k], "{}".format(k)))
        while len(stack) > 0:
            last_el, last_str = stack.pop()
            if type(last_el) is dict:
                for k in last_el.keys():
                    new_str = "{}.{}".format(last_str, k) if k not in SKIPPED_KEYS else last_str
                    stack.append((last_el[k], new_str))
            elif type(last_el) is list:
                for err in last_el:
                    final.append((last_str, err))

        raise marshmallow.ValidationError(final)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignNet(MarshmallowDataclassExtensions):
    """Top-scope intermediate wire whose type is sourced from a component port.

    The wire is declared at the top of the module body; topwrap looks up
    the resolved source port's IR type and serializes it (preserving
    typedef name and dimensions when present). When ``bound`` is set it
    overrides the inferred source-port type (e.g. for a net whose width
    differs from the port it is sourced from).
    """

    name: str
    source: Optional[Tuple[str, str]] = ext_field(None)
    fanout: List[Tuple[str, str]] = ext_field(list, inline_depth=1)
    bound: Optional[Any] = ext_field(None)
    condition: Optional[str] = ext_field(None)
    condition_path: Optional[Tuple[ConditionalPathFrame, ...]] = ext_field(None)
    primitive: Optional[str] = ext_field(None)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignModuleInclude(MarshmallowDataclassExtensions):
    """`` `include `` directives emitted inside the module body before ``endmodule``."""

    includes: List[str] = ext_field(list)
    condition: Optional[str] = ext_field(None)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignConditionalImport(MarshmallowDataclassExtensions):
    """Package imports emitted in the module header under an `ifdef guard.

    They are visible within the generated module only when the preprocessor
    macro is defined.
    """

    condition: str
    packages: List[str] = ext_field(list)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignConditionalParameterGroup(MarshmallowDataclassExtensions):
    """Wrapper parameters emitted only when a preprocessor condition is active."""

    condition: str
    parameters: Dict[str, IPCoreParameter] = ext_field(dict, deep_cleanup=True)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignConditionalAssign(MarshmallowDataclassExtensions):
    """A verbatim ``assign lhs = rhs;`` optionally wrapped in an `ifdef guard.

    ``condition`` accepts a macro name (``MACRO`` -> `ifdef) or a negated
    macro (``!MACRO`` -> `ifndef). This is the "else" companion of
    ``ifdef_instance``: when a gated instance is compiled out, a conditional
    assign can bind the orphaned internal net to a conditionally-declared
    boundary port instead.
    """

    lhs: str
    rhs: str
    condition: Optional[str] = ext_field(None)


@marshmallow_dataclass.dataclass(frozen=True, base_schema=DesignDescriptionSchema)
class DesignDescription(MarshmallowDataclassExtensions):
    name: Optional[str] = ext_field(
        None
    )  # This field is relevant only for the top-level design section
    vendor: Optional[str] = ext_field(None)
    library: Optional[str] = ext_field(None)
    version: Optional[str] = ext_field(None)
    parameters: Dict[str, IPCoreParameter] = ext_field(dict, deep_cleanup=True)
    #: Wrapper-level localparams (not externally overridable). Values are
    #: (possibly symbolic) expressions that may reference `parameters` above.
    #: Placement is decided by use: a localparam appearing in any port width is
    #: emitted in the module header `#()`, otherwise in the body. Insertion
    #: order is preserved so inter-dependent entries declare in dependency order.
    localparams: Dict[str, IPCoreParameter] = ext_field(dict, deep_cleanup=True)
    imports: List[str] = ext_field(list)
    conditional_imports: List[DesignConditionalImport] = ext_field(list)
    conditional_parameters: List[DesignConditionalParameterGroup] = ext_field(list)
    conditional_assigns: List[DesignConditionalAssign] = ext_field(list, inline_depth=1)
    name_is_expression: Optional[bool] = ext_field(None)
    r"""Emit `name` verbatim rather than as an identifier, so it may be a macro
    reference such as ``\`MOD_NAME``."""

    prologue: Optional[str] = ext_field(None)
    epilogue: Optional[str] = ext_field(None)
    header_parameter_macros: List[str] = ext_field(list)
    """Verbatim entries leading the module's own parameter port list, such as
    a macro that expands to parameter declarations."""
    nets: List["DesignNet"] = ext_field(list, inline_depth=1)
    module_includes: List["DesignModuleInclude"] = ext_field(list, inline_depth=1)
    connection_conditions: Dict[str, Dict[str, Any]] = ext_field(dict)
    connections: ConnectionsSection = ext_field(ConnectionsSection)
    ips: Dict[str, DesignIP] = ext_field(dict)
    connections: ConnectionsSection = ext_field(ConnectionsSection)
    interconnects: Dict[str, DesignSectionInterconnect] = ext_field(dict)
    clock_domains: Dict[str, DesignSectionClockDomain] = ext_field(dict)
    reset_domains: Dict[str, DesignSectionResetDomain] = ext_field(dict)
    external: DesignExternalSection = ext_field(DesignExternalSection)
    hierarchies: Dict[str, "DesignDescription"] = ext_field(dict)
    memory_maps: Dict[str, MemoryMap] = ext_field(dict)
    extensions: Dict[str, Any] = ext_field(dict)
    config: Optional[ConfigDescription] = ext_field(None)
    positions: Optional[str] = ext_field(None)

    Schema: ClassVar[Type[marshmallow.Schema]] = DesignDescriptionSchema

    @property
    def all_ips(self) -> Iterator[DesignIP]:
        yield from self.ips.values()
        for hier in self.hierarchies.values():
            yield from hier.all_ips

    def save(self, path: Optional[Path] = None, **kwargs: Any):
        if path is None:
            if self.name is None:
                path = Path("top.yaml")
            else:
                path = Path(self.name + ".yaml")

        super().save(path, **kwargs)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignInverterPosition(MarshmallowDataclassExtensions):
    source: Union[str, tuple[str, str]]
    target: Union[str, tuple[str, str]]
    position: tuple[float, float]


@marshmallow_dataclass.dataclass(frozen=True)
class DesignNodePosition(MarshmallowDataclassExtensions):
    name: str
    position: tuple[float, float]


@marshmallow_dataclass.dataclass(frozen=True)
class DesignPositionDefinition(MarshmallowDataclassExtensions):
    id: Identifier
    identifier: Optional[tuple[float, float]] = ext_field(None, inline_depth=0)
    components: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    externals: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    constants: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    clock_domains: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    reset_domains: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    interconnects: list[DesignNodePosition] = ext_field(list, inline_depth=2)
    inverters: list[DesignInverterPosition] = ext_field(list, inline_depth=2)


@marshmallow_dataclass.dataclass(frozen=True)
class DesignPositions(MarshmallowDataclassExtensions):
    modules: list[DesignPositionDefinition]
