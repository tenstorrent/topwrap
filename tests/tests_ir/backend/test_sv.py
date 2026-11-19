# Copyright (c) 2025-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0


import copy
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from pyslang import Compilation, DiagnosticEngine, SourceManager, SyntaxTree

from examples.ir_examples.axi_wb_uart.ir.design import top as axi_wb_uart_top
from examples.ir_examples.modules import (
    adv_top,
    hier_top,
    intf_top,
    intr_top,
    inv_top,
    simp_top,
)
from examples.ir_examples.SoC_AXI.ir.design import top as axi_soc_top
from examples.soc.ir.design import top as soc_top
from topwrap.backend.generator import InterconnectGenerationError
from topwrap.backend.sv.backend import GeneratorNotImplementedError, SystemVerilogBackend
from topwrap.backend.sv.common import serialize_select, serialize_type, sv_varname
from topwrap.backend.sv.design import Design, _SystemVerilogDesignData
from topwrap.backend.yaml.common.ip_core_schema import ComplexParameter, IPCorePorts
from topwrap.frontend.yaml.design import DesignDescriptionFrontend
from topwrap.interconnects.wishbone_rr import WishboneInterconnect, WishboneRRParams
from topwrap.model.condition import ConditionalBranch, ConditionalPathFrame
from topwrap.model.connections import (
    ConstantConnection,
    InterfaceConnection,
    Port,
    PortConnection,
    PortDirection,
    ReferencedPort,
)
from topwrap.model.design import ModuleInstance
from topwrap.model.hdl_types import (
    Bit,
    Bits,
    BitStruct,
    Dimensions,
    LogicArray,
    LogicBitSelect,
    LogicFieldSelect,
    LogicSelect,
    StructField,
    has_symbolic_dimensions,
)
from topwrap.model.interconnect import Interconnect, InterconnectParams
from topwrap.model.misc import ElaboratableValue, Identifier, Parameter
from topwrap.model.module import Module


class SlangDiagnosticErrors(BaseException):
    def __init__(self, pretty_diags: str, *args: object) -> None:
        super().__init__(*args, f"The generated SV design contains errors:\n{pretty_diags}")


class TestSystemVerilogCommon:
    def test_varname(self):
        assert sv_varname("regular123") == "regular123"
        assert sv_varname("s  p a\nc e") == "s__p_a_c_e"
        assert sv_varname("123backme") == r"\123backme "
        assert sv_varname("123 s 'n b") == r"\123_s_'n_b "
        assert sv_varname(r"\already_done ") == r"\already_done "

    def test_varname_macro_reference(self):
        # `` `MACRO_NAME `` is a preprocessor-macro reference; emitting it
        # verbatim is what users want when a module / module-instance name is
        # parameterized via a macro. Wrapping it as `\\`MACRO_NAME ` would
        # produce a literal escaped identifier whose name contains a backtick
        # — broken.
        assert (
            sv_varname("`_FLAVOR_NAME_DONT_USE_ANYWHERE_ELSE")
            == "`_FLAVOR_NAME_DONT_USE_ANYWHERE_ELSE"
        )
        assert sv_varname("`MY_MACRO") == "`MY_MACRO"
        # Backtick without a valid identifier after it is NOT a valid macro
        # reference; fall back to the escaped-identifier wrap.
        assert sv_varname("`") == r"\` "
        assert sv_varname("`1bad") == r"\`1bad "

    def test_varname_package_scoped(self):
        # `pkg::name` is SV's namespace-resolution operator — wherever a
        # type name is expected (e.g. an intermediate net declaration), the
        # scoped form is a single legal token sequence. Escape-wrapping it
        # produces `\\pkg::name ` which means a literal identifier whose name
        # contains `::` — wrong.
        assert sv_varname("ras_pkg::ras_signal_bus_s") == "ras_pkg::ras_signal_bus_s"
        assert sv_varname("a::b::c") == "a::b::c"
        # If any segment isn't a plain identifier, it's not a legal scoped
        # reference; escape the whole thing.
        assert sv_varname("pkg::0bad") == r"\pkg::0bad "
        assert sv_varname("::name") == r"\::name "

    def test_named_packed_array_body_declaration_is_bare(self):
        # A variable: the name may be a type parameter, and Xcelium rejects a
        # net of one.
        named = Bits(name="DbgLane_s", dimensions=[Dimensions(ElaboratableValue(4))])
        assert serialize_type(named, body_decl=True) == "DbgLane_s [4:0]"
        assert serialize_type(named) == "DbgLane_s [4:0]"
        assert serialize_type(named, primitive="wire", body_decl=True) == "wire DbgLane_s [4:0]"

    def test_serialize_type(self):
        assert serialize_type(Bit()) == "logic"
        assert (
            serialize_type(Bits(dimensions=[Dimensions(ElaboratableValue(34))])) == "logic [34:0]"
        )
        assert (
            serialize_type(Bits(dimensions=[Dimensions(ElaboratableValue(34))] * 3))
            == "logic [34:0][34:0][34:0]"
        )
        assert (
            serialize_type(
                BitStruct(
                    fields=[
                        StructField(name="a", type=Bit()),
                        StructField(
                            name="b", type=Bits(dimensions=[Dimensions(ElaboratableValue(15))])
                        ),
                        StructField(
                            name="122", type=BitStruct(fields=[StructField(name="i", type=Bit())])
                        ),
                    ]
                )
            )
            == """\
struct packed {
    logic a;
    logic [15:0] b;
    struct packed {
        logic i;
    } \\122 ;
}"""
        )

        assert serialize_type(BitStruct(name="axi_struct", fields=[])) == "axi_struct"
        assert (
            serialize_type(BitStruct(fields=[]))
            == "struct packed {\n\n}"
            == serialize_type(BitStruct(name="axi_struct", fields=[]), tld=True)
        )


class TestSystemVerilogDesignBackend:
    @pytest.fixture
    def svdb(self) -> _SystemVerilogDesignData:
        return _SystemVerilogDesignData()

    @pytest.fixture
    def adv_des(self) -> Design:
        assert adv_top.design is not None
        return adv_top.design

    @pytest.fixture
    def inv_des(self) -> Design:
        assert inv_top.design is not None
        return inv_top.design

    def test_ser_select(self):
        logic = LogicArray(
            item=BitStruct(
                fields=[
                    StructField(
                        name="uhuhu",
                        type=Bits(
                            dimensions=[
                                Dimensions(ElaboratableValue(7)),
                                Dimensions(ElaboratableValue(31)),
                            ]
                        ),
                    )
                ]
            ),
            dimensions=[Dimensions(ElaboratableValue(3))],
        )

        out = serialize_select(
            LogicSelect(
                logic=logic,
                ops=[
                    LogicBitSelect(Dimensions.single(ElaboratableValue(2))),
                    LogicFieldSelect(logic.item.fields[0]),
                    LogicBitSelect(Dimensions(ElaboratableValue(30), ElaboratableValue(20))),
                ],
            )
        )

        assert out == "[2:2].uhuhu[30:20]"

    @pytest.mark.parametrize(
        ("upper", "lower", "expected"),
        [
            ("7", "0", False),
            ("WIDTH-1", "0", True),
            ("$123", "0", True),
            ("7", "$123", True),
        ],
    )
    def test_has_symbolic_dimensions(self, upper: str, lower: str, expected: bool):
        net_type = Bits(
            dimensions=[Dimensions(upper=ElaboratableValue(upper), lower=ElaboratableValue(lower))]
        )

        assert has_symbolic_dimensions(net_type) is expected
        assert _SystemVerilogDesignData._type_has_symbolic_dims(net_type) is expected

    def test_infer_net_conditions_preserves_explicit_condition(
        self, svdb: _SystemVerilogDesignData
    ):
        svdb.nets["analog_pad"] = Bits(
            dimensions=[Dimensions(upper=ElaboratableValue(3), lower=ElaboratableValue(0))]
        )
        svdb.net_conditions["analog_pad"] = "VERILATOR"

        svdb.infer_net_conditions({})

        assert svdb.net_conditions == {"analog_pad": "VERILATOR"}

    def test_infer_net_conditions_guards_a_net_that_states_its_width(
        self, svdb: _SystemVerilogDesignData
    ):
        """A net declared with an explicit width is still a net whose guard
        can be inferred. The two are independent: stating how wide a net is
        says nothing about when it exists, and leaving it unguarded while
        every port it reaches is guarded declares a net no configuration
        uses."""
        svdb.nets["analog_pad"] = Bits(
            dimensions=[Dimensions(upper=ElaboratableValue(3), lower=ElaboratableValue(0))]
        )
        instance = next(iter(intf_top.design.components)) if intf_top.design else None
        assert instance is not None
        svdb.port_maps[instance._id]["analog_pad"] = "analog_pad"

        svdb.infer_net_conditions({instance._id: {"analog_pad": "SENSOR_EN"}})

        assert svdb.net_conditions == {"analog_pad": "SENSOR_EN"}

    def test_plain_const_conn(self, svdb: _SystemVerilogDesignData):
        assert intf_top.design is not None

        const_con = intf_top.design.connections.find_by(lambda c: isinstance(c, ConstantConnection))
        assert isinstance(const_con, ConstantConnection)
        svdb.parse_connection(const_con)
        svdb.parse_partial_conns()

        assert const_con.target.instance is not None
        assert svdb.port_maps == {
            const_con.target.instance._id: {const_con.target.io.name: const_con.source.value}
        }

    def test_plain_port_conn(self, svdb: _SystemVerilogDesignData, adv_des: Design):
        conn = adv_des.connections.find_by(
            lambda c: isinstance(c, PortConnection) and c.source.io.name == "byte"
        )
        assert isinstance(conn, PortConnection)

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        # A full-port instance-to-instance connection now allocates a typed
        # top-scope intermediate wire and binds both ends to it (rather than
        # emitting a hierarchical cross-instance ref on the sink side).
        assert conn.source.instance is not None
        assert conn.target.instance is not None
        wire = sv_varname("byte")
        assert svdb.port_maps == {
            conn.source.instance._id: {"byte": wire},
            conn.target.instance._id: {"byte": wire},
        }
        assert svdb.nets == {wire: conn.source.io.type}

    def test_cross_named_port_conn_uses_flat_typed_net(self, svdb: _SystemVerilogDesignData):
        """A tuple-style sibling connection must not serialize as an XMR."""
        source_port = Port(
            name="producer_value",
            direction=PortDirection.OUT,
            type=Bits(
                dimensions=[Dimensions(upper=ElaboratableValue(7), lower=ElaboratableValue(0))]
            ),
        )
        sink_port = Port(
            name="consumer_input",
            direction=PortDirection.IN,
            type=Bits(
                dimensions=[Dimensions(upper=ElaboratableValue(7), lower=ElaboratableValue(0))]
            ),
        )
        source = ModuleInstance(
            name="source",
            module=Module(id=Identifier(name="source_leaf"), ports=[source_port], design=Design()),
        )
        sink = ModuleInstance(
            name="sink",
            module=Module(id=Identifier(name="sink_leaf"), ports=[sink_port], design=Design()),
        )
        conn = PortConnection(
            source=ReferencedPort(instance=source, io=source_port),
            target=ReferencedPort(instance=sink, io=sink_port),
        )
        Module(
            id=Identifier(name="top"),
            design=Design(components=[source, sink], connections=[conn]),
        )

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        wire = "producer_value"
        assert svdb.nets == {wire: source_port.type}
        assert svdb.port_maps[source._id] == {"producer_value": wire}
        assert svdb.port_maps[sink._id] == {"consumer_input": wire}

    @staticmethod
    def _build_sliced_source_design(
        slice_upper="WIDTH-1",
        slice_lower=0,
        src_dir=PortDirection.OUT,
    ) -> tuple[ModuleInstance, ModuleInstance, Port, Port, PortConnection]:
        """Construct a fresh ``leaf_a → leaf_b`` design where leaf_a's
        ``wide_tap`` output is sliced down to ``[slice_upper:slice_lower]``
        and wired into leaf_b's narrower ``tap_low`` input. Returns the
        two instances plus the connection so callers can poke at the
        resulting backend state."""
        src_port = Port(
            name="wide_tap",
            direction=src_dir,
            type=Bits(
                dimensions=[
                    Dimensions(
                        upper=ElaboratableValue("BUS_WIDTH-1"),
                        lower=ElaboratableValue(0),
                    )
                ]
            ),
        )
        tgt_port = Port(
            name="tap_low",
            direction=PortDirection.IN,
            type=Bits(
                dimensions=[
                    Dimensions(
                        upper=ElaboratableValue("WIDTH-1"),
                        lower=ElaboratableValue(0),
                    )
                ]
            ),
        )
        src_mod = Module(id=Identifier(name="leaf_a"), ports=[src_port], design=Design())
        tgt_mod = Module(id=Identifier(name="leaf_b"), ports=[tgt_port], design=Design())
        src_inst = ModuleInstance(name="leaf_a", module=src_mod)
        tgt_inst = ModuleInstance(name="leaf_b", module=tgt_mod)
        src_ref = ReferencedPort(
            instance=src_inst,
            io=src_port,
            select=LogicSelect(
                logic=src_port.type,
                ops=[
                    LogicBitSelect(
                        slice=Dimensions(
                            upper=ElaboratableValue(slice_upper),
                            lower=ElaboratableValue(slice_lower),
                        )
                    ),
                ],
            ),
        )
        tgt_ref = ReferencedPort(instance=tgt_inst, io=tgt_port)
        conn = PortConnection(source=src_ref, target=tgt_ref)
        # The instances + connection have to live on a Design so the
        # backend can find them; the top module's externals don't matter
        # for these tests.
        Module(
            id=Identifier(name="top"),
            ports=[],
            design=Design(components=[src_inst, tgt_inst], connections=[conn]),
        )
        return src_inst, tgt_inst, src_port, tgt_port, conn

    def test_sliced_source_routes_through_top_scope_wire(self, svdb: _SystemVerilogDesignData):
        """A 4-tuple sliced-source connection should NOT emit a
        hierarchical reference. The source port stays bound on its own
        instantiation (``.wide_tap(wide_tap)``) and the sink receives
        the sliced wire (``.tap_low(wide_tap[WIDTH-1:0])``)."""
        src_inst, tgt_inst, src_port, tgt_port, conn = self._build_sliced_source_design()

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        wire = sv_varname("wide_tap")
        # A real top-scope wire was declared for the FULL source port type.
        assert svdb.nets == {wire: src_port.type}
        # The source instance binds the full wire to its own port.
        assert svdb.port_maps[src_inst._id]["wide_tap"] == wire
        # The sink reads only the slice — no hierarchical `leaf_a.wide_tap`
        # reference.
        assert svdb.port_maps[tgt_inst._id]["tap_low"] == f"{wire}[WIDTH-1:0]"
        # No backup assign-statements (which is what a hierarchical-ref
        # fallback would leave behind).
        assert svdb.assign_map == {}

    def test_sliced_source_no_hierarchical_ref_in_output(self, svdb: _SystemVerilogDesignData):
        """The serialized sink port-map MUST NOT contain ``leaf_a.wide_tap``
        — that was the regression the wire-routing change fixes."""
        src_inst, tgt_inst, _src_port, _tgt_port, conn = self._build_sliced_source_design()

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        sink_expr = svdb.port_maps[tgt_inst._id]["tap_low"]
        assert "leaf_a." not in sink_expr
        assert "leaf_a.wide_tap" not in sink_expr

    def test_sliced_source_inout_falls_back_to_hierarchical_ref(
        self, svdb: _SystemVerilogDesignData
    ):
        """``logic`` wires can't host an INOUT, so the wire-routing path
        deliberately falls back to a hierarchical reference for INOUT
        sources. Confirms the existing safety net still fires under the
        sliced path."""
        src_inst, tgt_inst, _src_port, _tgt_port, conn = self._build_sliced_source_design(
            src_dir=PortDirection.INOUT,
        )

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        # No wire created for the INOUT source.
        assert svdb.nets == {}
        # Sink port-map carries the hierarchical reference WITH the slice.
        assert svdb.port_maps[tgt_inst._id]["tap_low"] == "leaf_a.wide_tap[WIDTH-1:0]"

    def test_external_const_conn(self, svdb: _SystemVerilogDesignData, adv_des: Design):
        conn = adv_des.connections[0]
        assert isinstance(conn, ConstantConnection)

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        assert svdb.assign_map[conn.target.io.name] == conn.source.value

    def test_external_port_conn(self, svdb: _SystemVerilogDesignData, adv_des: Design):
        ext_in = adv_des.connections.find_by(lambda c: c.target.io.name == "clk")
        assert isinstance(ext_in, PortConnection)
        assert intf_top.design is not None
        ext_inout = intf_top.design.connections.find_by(lambda c: c.target.io.name == "ext")
        assert isinstance(ext_inout, PortConnection)
        ext_out = adv_des.connections.find_by(
            lambda c: isinstance(c, PortConnection)
            and c.target
            == ReferencedPort.external(adv_des.parent.ports.find_by_name_or_error("cow_out"))
        )
        assert isinstance(ext_out, PortConnection)

        svdb.parse_connection(ext_in)
        svdb.parse_connection(ext_out)
        svdb.parse_connection(ext_inout)
        svdb.parse_partial_conns()

        assert ext_inout.source.instance is not None
        assert ext_in.target.instance is not None
        assert svdb.port_maps == {
            ext_in.target.instance._id: {ext_in.target.io.name: ext_in.source.io.name},
            ext_inout.source.instance._id: {ext_inout.source.io.name: ext_inout.target.io.name},
        }
        assert ext_out.source.instance is not None
        assert svdb.assign_map == {
            ext_out.target.io.name: f"{ext_out.source.instance.name}.{ext_out.source.io.name}"
            f"{serialize_select(ext_out.source.select)}"
        }

    def test_net_creation(self, svdb: _SystemVerilogDesignData, adv_des: Design):
        half1 = adv_des.connections[1]
        assert isinstance(half1, PortConnection)
        half2 = adv_des.connections[2]
        assert isinstance(half2, PortConnection)

        svdb.parse_connection(half1)
        svdb.parse_connection(half2)
        svdb.parse_partial_conns()

        assert half1.target.instance is not None
        assert half1.target.instance is half2.target.instance
        assert half1.target.io is half2.target.io
        net_name = f"{half1.target.instance.name}__{half1.target.io.name}"

        assert svdb.nets == {net_name: half1.target.io.type}
        assert svdb.port_maps == {half1.target.instance._id: {half1.target.io.name: net_name}}
        assert svdb.assign_map == {
            f"{net_name}{serialize_select(half1.target.select)}": f"{half1.source.io.name}"
            f"{serialize_select(half1.source.select)}",
            f"{net_name}{serialize_select(half2.target.select)}": f"{half2.source.io.name}"
            f"{serialize_select(half2.source.select)}",
        }

    @pytest.fixture
    def svdb_and_cons(
        self, svdb: _SystemVerilogDesignData, adv_des: Design
    ) -> tuple[_SystemVerilogDesignData, InterfaceConnection, InterfaceConnection]:
        int_con = adv_des.connections.find_by(lambda c: c.target.io.name == "SCI")
        assert isinstance(int_con, InterfaceConnection)
        ext_con = adv_des.connections.find_by(
            lambda c: c.target.io.name == "externally_controlled_SCI"
        )
        assert isinstance(ext_con, InterfaceConnection)

        svdb.parse_connection(int_con)
        svdb.parse_connection(ext_con)
        svdb.parse_partial_conns()

        return svdb, int_con, ext_con

    def test_intf_independent_signals(
        self,
        svdb_and_cons: tuple[_SystemVerilogDesignData, InterfaceConnection, InterfaceConnection],
    ):
        svdb, int_con, ext_con = svdb_and_cons

        # internal part
        cs, ct = int_con.source, int_con.target
        assert cs.instance is not None and ct.instance is not None
        intf_name = f"{cs.instance.name}__{cs.io.name}__{ct.instance.name}__{ct.io.name}"
        assert svdb.intf_decls == {intf_name: int_con.source}
        assert svdb.port_maps[cs.instance._id][cs.io.name] == intf_name
        assert svdb.port_maps[ct.instance._id][ct.io.name] == intf_name

        # external part
        assert ext_con.target.instance is not None
        assert (
            svdb.port_maps[ext_con.target.instance._id][ext_con.target.io.name]
            == ext_con.source.io.name
        )

    def test_intf_sliced_signals(
        self,
        svdb_and_cons: tuple[_SystemVerilogDesignData, InterfaceConnection, InterfaceConnection],
    ):
        svdb, int_con, ext_con = svdb_and_cons

        # internal part
        cs, ct = int_con.source, int_con.target
        assert cs.instance is not None and ct.instance is not None
        intf_name = f"{cs.instance.name}__{cs.io.name}__{ct.instance.name}__{ct.io.name}"
        net_name = f"{ct.instance.name}__sci_control"
        assert svdb.intf_decls == {intf_name: int_con.source}
        assert svdb.nets == {net_name: ct.io.parent.ports.find_by_name_or_error("sci_control").type}
        assert svdb.port_maps[ct.instance._id]["sci_control"] == net_name
        for sig in ("addr", "write", "strb", "ack"):
            assert svdb.assign_map[f"{intf_name}.{sig}"] == f"{net_name}.{sig}"
        assert len(svdb.assign_map) == 6

        # external part
        cs, ct = ext_con.source, ext_con.target
        assert ct.instance is not None and cs.instance is None
        assert svdb.port_maps[ct.instance._id][ct.io.name] == cs.io.name
        assert svdb.port_maps[ct.instance._id]["plain_ack"] == f"{cs.io.name}.ack"
        assert svdb.port_maps[ct.instance._id]["plain_sack"] == f"{cs.io.name}.sack"

    def test_intf_default_value(
        self,
        svdb_and_cons: tuple[_SystemVerilogDesignData, InterfaceConnection, InterfaceConnection],
    ):
        svdb, _, ext_con = svdb_and_cons

        assert ext_con.target.instance is not None
        proc_mod = ext_con.target.instance.module
        esci = proc_mod.interfaces.find_by_name_or_error("externally_controlled_SCI")
        sig = esci.definition.signals.find_by_name_or_error("wdata")
        assert sig.default is not None
        slice = ReferencedPort.external(proc_mod.ports.find_by_name_or_error("plain_wdata"))
        assert esci.signals[sig._id] == slice
        assert svdb.port_maps[ext_con.target.instance._id][slice.io.name] == sig.default.value

    def test_intf_both_external(self, svdb: _SystemVerilogDesignData, adv_des: Design):
        conn = adv_des.connections.find_by(
            lambda c: isinstance(c, InterfaceConnection)
            and c.target.is_external
            and c.source.is_external
        )
        assert isinstance(conn, InterfaceConnection)

        svdb.handle_intf_con(conn)

        for sig in conn.source.io.definition.signals:
            src = f"{sv_varname(conn.source.io.name)}.{sv_varname(sig.name)}"
            trg = f"{sv_varname(conn.target.io.name)}.{sv_varname(sig.name)}"
            if sig.modes[conn.source.io.mode].direction is PortDirection.IN:
                assert svdb.assign_map[trg] == src
            else:
                assert svdb.assign_map[src] == trg

    def test_intf_sliced_external_to_independent_signal_conn(
        self, svdb: _SystemVerilogDesignData, adv_des: Design
    ):
        """Verify that interface signals realized by external ports connected
        to independent interface signals get serialized into the assign map correctly"""

        IN_PORT = "sci_ctrl_dbg_in"
        OUT_PORT = "sci_ctrl_dbg_out"
        IN_SIG = "dbg_in"
        OUT_SIG = "dbg_out"

        conn = adv_des.connections.find_by(
            lambda c: isinstance(c, InterfaceConnection) and c.source.io.name == "SCI_ctrl"
        )
        assert isinstance(conn, InterfaceConnection)

        # make sure these signals are actually sliced in the source
        # and independent in the target
        for side, should_be_sliced in [(conn.source, True), (conn.target, False)]:
            for sig in [IN_SIG, OUT_SIG]:
                realization = side.io.signals[
                    side.io.definition.signals.find_by_name_or_error(sig)._id
                ]
                if should_be_sliced:
                    assert isinstance(realization, ReferencedPort)
                else:
                    assert realization is None

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        # verify that the generated assignments are:
        # assign intf.IN_SIG = IN_PORT;
        # assign OUT_PORT = intf.OUT_SIG;
        assert svdb.assign_map == {
            f"{conn.source.io.name}.{IN_SIG}": IN_PORT,
            OUT_PORT: f"{conn.source.io.name}.{OUT_SIG}",
        }

    def test_plain_inv_port_conn(self, svdb: _SystemVerilogDesignData, inv_des: Design):
        conn = inv_des.connections.find_by(
            lambda c: isinstance(c, PortConnection) and c.source.io.name == "rstout"
        )
        assert isinstance(conn, PortConnection)

        svdb.parse_connection(conn)
        svdb.parse_partial_conns()

        # Inverted full-port connection: source drives the named intermediate
        # wire, sink reads `~<wire>`.
        assert conn.source.instance is not None
        assert conn.target.instance is not None
        wire = sv_varname("rstout")
        assert svdb.port_maps == {
            conn.source.instance._id: {"rstout": wire},
            conn.target.instance._id: {"enable": f"~{wire}"},
        }
        assert svdb.nets == {wire: conn.source.io.type}

    def test_external_inv_port_conn(self, svdb: _SystemVerilogDesignData, inv_des: Design):
        ext_conn = inv_des.connections.find_by(
            lambda c: isinstance(c, PortConnection) and c.source.io.name == "val"
        )
        assert isinstance(ext_conn, PortConnection)

        svdb.parse_connection(ext_conn)
        svdb.parse_partial_conns()

        assert ext_conn.target.instance is not None
        assert svdb.port_maps == {ext_conn.target.instance._id: {"b": f"~{sv_varname('val')}"}}


class TestSystemVerilogBackend:
    def test_interface_parameters_with_flattened_external(self, interface_parameter_data: Path):
        design, _ = DesignDescriptionFrontend().parse_file(
            interface_parameter_data / "external.yaml"
        )
        design.parent.interfaces[0].flatten()

        backend = SystemVerilogBackend(mod_stubs=True)
        [output] = backend.serialize(backend.represent(design.parent), combine=True)
        compilation = Compilation()
        compilation.addSyntaxTree(SyntaxTree.fromText(output.content))
        assert not [
            diagnostic for diagnostic in compilation.getAllDiagnostics() if diagnostic.isError()
        ]

    def test_multidimensional_port_from_yaml(self):
        design_yaml = """
            name: top
            external:
              ports:
                in:
                  - name: in_arr
                    bound: [[1, 0], [7, 0], [3, 0]]
        """

        design, _ = DesignDescriptionFrontend().parse_str(design_yaml)
        backend = SystemVerilogBackend(desc_comms=False)
        [output] = backend.serialize(backend.represent(design.parent), combine=True)

        assert (
            "module top (\n    input logic [1:0][7:0][3:0] in_arr\n);\n\nendmodule\n"
            == output.content
        )

    def test_repr_empty_package(self):
        back = SystemVerilogBackend(desc_comms=False)

        assert back.represent_package("packpack", {}).content == "package packpack;\nendpackage\n"

    def test_repr_package(self):
        back = SystemVerilogBackend(desc_comms=False)

        assert adv_top.design is not None
        cow = (
            adv_top.design.components.find_by_name_or_error("proc")
            .module.ports.find_by_name_or_error("cows")
            .type
        )
        strs = adv_top.ports.find_by_name_or_error("char_streams").type
        assert isinstance(cow, BitStruct) and isinstance(strs, BitStruct)
        assert cow.name is not None and strs.name is not None

        out = back.represent_package(
            "advanced_top_pkg",
            {
                strs.name: strs,
                cow.name: cow,
            },
        ).content

        assert (
            out
            == """package advanced_top_pkg;
    typedef struct packed {
        logic [7:0] enc;
        logic [31:0] length;
    } cow_struct;

    typedef struct packed {
        logic [63:0][7:0] a_stream;
        logic [63:0][7:0] b_stream;
        enum {
            SIMPLE = 83,
            COMPLEX = 84,
            WHOLEHEARTED = 85
        } transfer_mode;
    } stream_struct;

endpackage
"""
        )

    def test_repr_intf(self):
        back = SystemVerilogBackend(desc_comms=False)

        assert intf_top.design is not None
        comp = intf_top.design.components.find_by_name_or_error("receiver").module.interfaces[0]
        out = back.represent_interface(comp.definition).content

        assert (
            out
            == """interface AXI_4_Stream;

  logic TVALID;
  logic TREADY;
  logic TDATA;
  logic TKEEP;

  modport manager(
    output TVALID, TDATA, TKEEP,
    input TREADY
  );

  modport subordinate(
    input TVALID, TDATA, TKEEP,
    output TREADY
  );

endinterface
"""
        )

    def test_same_name_connections_are_implicit(self):
        back = SystemVerilogBackend(desc_comms=False, implicit_ports=True)
        [out] = back.serialize(back.represent(simp_top), combine=True)

        assert not re.search(r"\.(\w+)\(\1\)", out.content)
        assert re.search(r"^\s*\.\w+,?$", out.content, re.M)

    def test_combined_repr(self):
        back = SystemVerilogBackend(desc_comms=False, implicit_ports=True)
        out = back.represent(adv_top)

        assert out.base_name == adv_top.id.name
        assert out.package is not None
        assert out.interfaces == [
            back.represent_interface(adv_top.interfaces[0].definition, out.package.name)
        ]
        assert len(out.modules) == 1
        assert len([*back.serialize(out, combine=True)]) == 1
        assert len([*back.serialize(out)]) == 3

    @pytest.mark.parametrize(
        ["module", "expected_err_count"],
        (
            (simp_top, 0),
            (hier_top, 0),
            (intf_top, 0),
            (intr_top, 0),
            (adv_top, 0),
            (soc_top, 0),
            (axi_soc_top, 33),  # Dependencies needed by axi interconnect will create these errors
        ),
    )
    def test_generated_syntax(self, module: Module, expected_err_count: int):
        back = SystemVerilogBackend(all_pins=True, desc_comms=True, mod_stubs=True)
        [out] = back.serialize(back.represent(module), combine=True)

        srcman = SourceManager()
        tree = SyntaxTree.fromText(out.content, srcman, name=out.filename)
        deng = DiagnosticEngine(srcman)
        comp = Compilation()
        comp.addSyntaxTree(tree)
        ediags = [d for d in comp.getAllDiagnostics() if d.isError()]
        pretty_diags = deng.reportAll(srcman, ediags)

        if len(ediags) != expected_err_count:
            raise SlangDiagnosticErrors(pretty_diags)

    def test_unimplemented_generator(self):
        class UnImplementedGeneratorInterconnect(Interconnect):
            pass

        ports = [
            Port(name="clk", direction=PortDirection.IN),
            Port(name="rst", direction=PortDirection.IN),
        ]
        module = Module(
            id=Identifier(name=""),
            ports=ports,
            design=Design(
                interconnects=[
                    UnImplementedGeneratorInterconnect(
                        name="UnImplementedGeneratorInterconnect",
                        clock=ReferencedPort(io=ports[0]),
                        reset=ReferencedPort(io=ports[1]),
                        params=InterconnectParams(),
                    )
                ]
            ),
        )
        backend = SystemVerilogBackend()
        with pytest.raises(GeneratorNotImplementedError):
            backend.represent(module)

    def test_declarations_sorted(self):
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(adv_top), combine=True)
        # Top module only
        top = out.content.split("module advanced_top")[1].split("endmodule")[0]

        nets = re.findall(r"^(?:  logic .*|\} )(\w+);$", top, re.M)
        assigns = re.findall(r"^  assign (\S+) =", top, re.M)
        assert len(nets) > 1 and len(assigns) > 1
        assert nets == sorted(nets)
        assert assigns == sorted(assigns)

    def test_external_interconnect_names_stable(self):
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(intr_top), combine=True)

        assert "ext_manager__ack" in out.content
        assert not re.search(r"\bid_\d+_", out.content)
        assert "(* src =" not in out.content

    def test_interconnect_name_clash(self):
        top = copy.deepcopy(intr_top)
        assert top.design is not None
        [interconnect] = top.design.interconnects
        external = next(
            reference.resolve().io
            for reference in interconnect.managers
            if reference.resolve().instance is None
        )
        external.name = "dsp_bus"  # Conflicts with instance `dsp`, interface `bus`.

        with pytest.raises(InterconnectGenerationError, match="dsp_bus"):
            SystemVerilogBackend(desc_comms=False).represent(top)

    def test_parameter_and_localparam_placement(self):
        # A localparam used in a port width must land in the module header
        # `#()` (so the port list can reference it); a body-only localparam
        # stays in the module body. Plain parameters are always header
        # parameters and per-instance overrides render as `#(.P(v))`.
        from topwrap.model.misc import Parameter

        din_t = Bits(
            dimensions=[
                Dimensions(upper=ElaboratableValue("NUM_DST_INST-1"), lower=ElaboratableValue("0"))
            ]
        )
        sub = Module(
            id=Identifier(name="sub"),
            ports=[
                Port(name="din", direction=PortDirection.IN, type=din_t),
                Port(name="data_o", direction=PortDirection.OUT, type=Bit()),
            ],
            parameters=[Parameter(name="NUM_DST_INST", default_value=ElaboratableValue("1"))],
            design=Design(),
        )
        sub_inst = ModuleInstance(name="u_sub", module=sub)
        sub_inst.parameters[sub.parameters[0]._id] = ElaboratableValue("8")

        top_din = Bits(
            dimensions=[
                Dimensions(upper=ElaboratableValue("DST_W__sub-1"), lower=ElaboratableValue("0"))
            ]
        )
        top = Module(
            id=Identifier(name="my_top"),
            ports=[
                Port(name="din", direction=PortDirection.IN, type=top_din),
                Port(name="data_o", direction=PortDirection.OUT, type=Bit()),
            ],
            parameters=[
                Parameter(name="NUM_DST_INST", default_value=ElaboratableValue("8")),
                Parameter(
                    name="DST_W__sub",
                    default_value=ElaboratableValue("(NUM_DST_INST==0)?32'd1:NUM_DST_INST"),
                    is_localparam=True,
                ),
                Parameter(
                    name="INTERNAL_ONLY",
                    default_value=ElaboratableValue("NUM_DST_INST*2"),
                    is_localparam=True,
                ),
            ],
            design=Design(components=[sub_inst]),
        )

        backend = SystemVerilogBackend(all_pins=True, desc_comms=False)
        [out] = backend.serialize(backend.represent(top), combine=True)
        content = out.content

        header_end = content.index(") (")
        header = content[:header_end]
        body = content[header_end:]

        # Header: plain parameter + IO-used localparam (before the port list).
        assert "parameter NUM_DST_INST = 8" in header
        assert "localparam DST_W__sub = (NUM_DST_INST==0)?32'd1:NUM_DST_INST" in header
        assert "input logic [DST_W__sub-1:0] din" in body
        # Body-only localparam stays in the body, not the header.
        assert "localparam INTERNAL_ONLY = NUM_DST_INST*2" in body
        assert "INTERNAL_ONLY" not in header
        # Per-instance override renders as a parameter map.
        assert ".NUM_DST_INST(8)" in body

        # The generated SV must parse cleanly.
        srcman = SourceManager()
        tree = SyntaxTree.fromText(content, srcman, name=out.filename)
        deng = DiagnosticEngine(srcman)
        comp = Compilation()
        comp.addSyntaxTree(tree)
        ediags = [d for d in comp.getAllDiagnostics() if d.isError()]
        if ediags:
            raise SlangDiagnosticErrors(deng.reportAll(srcman, ediags))

    def test_default_port_value(self):
        bv = Bits(dimensions=[Dimensions(upper=ElaboratableValue(3))])
        inner_ports = [
            Port(
                name="foo",
                type=bv,
                direction=PortDirection.IN,
                default_value=ElaboratableValue("3"),
            ),
            Port(
                name="bar",
                type=bv,
                direction=PortDirection.IN,
                default_value=ElaboratableValue("4"),
            ),
            Port(
                name="baz",
                type=bv,
                direction=PortDirection.IN,
                default_value=ElaboratableValue("4"),
            ),
            Port(name="qux", type=bv, direction=PortDirection.IN),
        ]
        inner_module = Module(
            id=Identifier(name="inner"),
            ports=inner_ports,
            design=Design(),
        )
        inner_inst = ModuleInstance(name="xinner", module=inner_module)

        outer_ports = [
            Port(
                name="foo",
                type=bv,
                direction=PortDirection.IN,
                default_value=ElaboratableValue("3"),
            ),
            Port(
                name="bar",
                type=bv,
                direction=PortDirection.IN,
                default_value=ElaboratableValue("4"),
            ),
        ]
        outer_module = Module(
            id=Identifier(name="outer"),
            ports=outer_ports,
            design=Design(
                components=[inner_inst],
                connections=[
                    ConstantConnection(
                        ElaboratableValue("5"),
                        ReferencedPort(io=inner_ports[0], instance=inner_inst),
                    ),
                    ConstantConnection(
                        ElaboratableValue("6"),
                        ReferencedPort(io=inner_ports[3], instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_ports[0]),
                        ReferencedPort(io=inner_ports[2], instance=inner_inst),
                    ),
                ],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        out = backend.represent(outer_module)
        [out] = backend.serialize(out, combine=True)

        assert (
            out.content
            == """module outer (
    input logic [3:0] foo,
    input logic [3:0] bar
);

  inner xinner (
    .bar(4),
    .baz(foo),
    .foo(5),
    .qux(6)
  );

endmodule

module inner (
    input logic [3:0] foo,
    input logic [3:0] bar,
    input logic [3:0] baz,
    input logic [3:0] qux
);

endmodule
"""
        )

    def test_hierarchical_interconnect(self):
        inner_ports = [
            Port(name="clk", direction=PortDirection.IN),
            Port(name="rst", direction=PortDirection.IN),
        ]
        inner_module = Module(
            id=Identifier(name="inner"),
            ports=inner_ports,
            design=Design(
                interconnects=[
                    WishboneInterconnect(
                        name="my_wb_interconnect_name",
                        clock=ReferencedPort(io=inner_ports[0]),
                        reset=ReferencedPort(io=inner_ports[1]),
                        params=WishboneRRParams(
                            data_width=ElaboratableValue(32),
                            addr_width=ElaboratableValue(30),
                            granularity=8,
                            features=[],
                        ),
                    ),
                ],
            ),
        )
        inner_inst = ModuleInstance(name="inner", module=inner_module)
        outer_module = Module(
            id=Identifier(name="outer"),
            design=Design(
                components=[inner_inst],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        out = backend.represent(outer_module)

        assert len(out.modules) == 3

        assert out.modules[0].name == "outer"
        assert out.modules[1].name == "inner"
        assert out.modules[2].name == "interconnect_my_wb_interconnect_name"

        assert (
            out.modules[1].content
            == """module inner (
    input logic clk,
    input logic rst
);

  interconnect_my_wb_interconnect_name my_wb_interconnect_name (
  );

endmodule
"""
        )

    def test_instance_parameter_name_order(self):
        zebra = Parameter(name="ZEBRA")
        alpha = Parameter(name="ALPHA")
        middle = Parameter(name="MIDDLE")
        device = Module(
            id=Identifier(name="parameter_order_device"),
            parameters=[zebra, alpha, middle],
        )
        instance = ModuleInstance(
            name="device",
            module=device,
            parameters={
                middle._id: ElaboratableValue(30),
                zebra._id: ElaboratableValue(10),
                alpha._id: ElaboratableValue(20),
            },
        )
        top = Module(
            id=Identifier(name="parameter_order_top"),
            design=Design(components=[instance]),
        )

        output = SystemVerilogBackend(desc_comms=False).represent(top)
        content = next(mod.content for mod in output.modules if mod.name == "parameter_order_top")
        parameters = content.split("  parameter_order_device #(\n", 1)[1].split("  ) device (", 1)[
            0
        ]
        assert [line.strip() for line in parameters.splitlines() if line.strip()] == [
            ".ALPHA(20),",
            ".MIDDLE(30),",
            ".ZEBRA(10)",
        ]

    def test_port_order(self):
        expected_ports = [
            "first_r_port_had_funny_name",
            "clk",
            "first_awaddr",
            "first_awready",
            "first_awvalid",
            "first_wdata",
            "second_awaddr",
            "second_awready",
            "second_awvalid",
            "second_wdata",
        ]
        assert [port.name for port in axi_wb_uart_top.ports] != expected_ports

        backend = SystemVerilogBackend(desc_comms=False)
        output = backend.represent(axi_wb_uart_top)
        content = next(mod.content for mod in output.modules if mod.name == "port_order_top")

        declarations = content.split("\n);", 1)[0].splitlines()[1:]
        assert [line.rstrip(",").split()[-1] for line in declarations] == expected_ports

        connections = content.split("  port_order_device device (", 1)[1].split("\n  );", 1)[0]
        assert [
            line.strip().split("(")[0] for line in connections.splitlines() if line.strip()
        ] == [f".{name}" for name in ["clk", "first_r_port_had_funny_name", *expected_ports[2:]]]

    def test_ipcore_complex_parameter(self):
        child_module = Module(
            id=Identifier(name="simply_complex_module"),
            parameters=[
                Parameter(name="Param1"),
                const_param := Parameter(name="ConstParameter"),
                arb_param := Parameter(name="ArbParameter"),
            ],
        )

        top = Module(id=Identifier(name="top"), design=Design())
        assert top.design
        top.design.add_component(
            ModuleInstance(
                name="simply_complex_instance",
                module=child_module,
                parameters={
                    const_param._id: ElaboratableValue(ComplexParameter(value=34, width=230)),
                    arb_param._id: ElaboratableValue(ComplexParameter(width=67, value="Param1")),
                },
            )
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [output] = backend.represent(top).modules
        assert ".ConstParameter(230'd34)" in output.content
        assert ".ArbParameter(67'(Param1))" in output.content

    def test_conditional_component_ports_emit_ifdef(self):
        # An inner module declaring `feature_in` as conditional on `FEATURE_EN`
        # should cause the parent module's connection block to wrap the
        # `.feature_in()` mapping inside an `ifdef FEATURE_EN ... `endif`.
        # The OUTER external port `feature_in` is wrapped only when the
        # parent module's own Port carries `condition=` — name-matching
        # inference from inner conditionals is deliberately not done.
        clk = Port(name="clk", direction=PortDirection.IN)
        rst = Port(name="rst", direction=PortDirection.IN)
        data = Port(name="data", direction=PortDirection.IN)
        feature_in = Port(name="feature_in", direction=PortDirection.IN)
        inner_ports = [clk, rst, feature_in, data]
        inner_module = Module(
            id=Identifier(name="inner"),
            ports=inner_ports,
            design=Design(),
            conditionals={"FEATURE_EN": IPCorePorts(input={"feature_in"})},
        )
        inner_inst = ModuleInstance(name="x", module=inner_module)

        outer_clk = Port(name="clk", direction=PortDirection.IN)
        outer_rst = Port(name="rst", direction=PortDirection.IN)
        outer_data = Port(name="data", direction=PortDirection.IN)
        outer_feature_in = Port(
            name="feature_in", direction=PortDirection.IN, condition="FEATURE_EN"
        )
        outer_ports = [outer_clk, outer_rst, outer_feature_in, outer_data]
        outer_module = Module(
            id=Identifier(name="outer"),
            ports=outer_ports,
            design=Design(
                components=[inner_inst],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_clk),
                        ReferencedPort(io=clk, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_rst),
                        ReferencedPort(io=rst, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_feature_in),
                        ReferencedPort(io=feature_in, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_data),
                        ReferencedPort(io=data, instance=inner_inst),
                    ),
                ],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer_module), combine=True)
        content = out.content

        # Module declaration: feature_in is wrapped, regular ports are not, and
        # it's grouped at the end so there's exactly one ifdef block (not one
        # per port). The comma that bridges baseline → conditional sits INSIDE
        # the ifdef on its own line so it disappears when FEATURE_EN is undef.
        assert content.count("`ifdef FEATURE_EN") == 2  # one for ports, one for connections
        assert content.count("`endif") == 2
        decl_ifdef = "`ifdef FEATURE_EN\n    ,\n    input logic feature_in\n`endif"
        assert decl_ifdef in content

        # Component instantiation: same wrapping around the .feature_in() conn.
        conn_ifdef = "`ifdef FEATURE_EN\n    ,\n    .feature_in(feature_in)\n`endif"
        assert conn_ifdef in content

        # The last baseline port has no trailing comma — that's the whole point
        # of the leading-comma fix. Otherwise `undef FEATURE_EN` would leave a
        # dangling `data,\n);`.
        assert "input logic data\n`ifdef FEATURE_EN" in content
        assert ".rst(rst)\n`ifdef FEATURE_EN" in content

        # Conditional ports come *after* baseline ones in both sections.
        decl_pos = content.index("input logic feature_in")
        for baseline in ("input logic clk", "input logic rst", "input logic data"):
            assert content.index(baseline) < decl_pos
        conn_pos = content.index(".feature_in(feature_in)")
        for baseline in (".clk(clk)", ".rst(rst)", ".data(data)"):
            assert content.index(baseline) < conn_pos

    def test_conditional_component_port_emits_else_source(self):
        clk = Port(name="clk", direction=PortDirection.IN)
        reset_n = Port(name="reset_n", direction=PortDirection.IN)
        inner_module = Module(
            id=Identifier(name="inner"),
            ports=[clk, reset_n],
            design=Design(),
        )
        inner_inst = ModuleInstance(name="x", module=inner_module)

        outer_clk = Port(name="clk", direction=PortDirection.IN)
        outer_reset_n = Port(name="reset_n", direction=PortDirection.IN)
        dft_reset_n = Port(name="dft_reset_n", direction=PortDirection.IN)
        outer_module = Module(
            id=Identifier(name="outer"),
            ports=[outer_clk, outer_reset_n, dft_reset_n],
            design=Design(
                components=[inner_inst],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_clk),
                        ReferencedPort(io=clk, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(dft_reset_n),
                        ReferencedPort(io=reset_n, instance=inner_inst),
                    ),
                ],
            ),
            connection_conditions={
                "x": {
                    "reset_n": {
                        "condition": "DFT_EN",
                        "else": "reset_n",
                    }
                }
            },
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer_module), combine=True)

        assert (
            "`ifdef DFT_EN\n"
            "    ,\n"
            "    .reset_n(dft_reset_n)\n"
            "`else\n"
            "    ,\n"
            "    .reset_n(reset_n)\n"
            "`endif"
        ) in out.content

    def test_conditional_instance_variants_emit_ifdef_else(self):
        clk = Port(name="clk", direction=PortDirection.IN)
        dft_in = Port(
            name="dft_in",
            direction=PortDirection.IN,
            condition="DFT_EN",
        )
        tap_in = Port(name="tap_in", direction=PortDirection.IN)
        out = Port(name="out", direction=PortDirection.OUT)
        common_parameter = Parameter(name="COMMON", default_value=ElaboratableValue(1))
        dft_parameter = Parameter(name="DFT_WIDTH", default_value=ElaboratableValue(8))
        inner_module = Module(
            id=Identifier(name="ls_ls1_dfx"),
            ports=[clk, dft_in, tap_in, out],
            parameters=[common_parameter, dft_parameter],
            design=Design(),
        )
        variants = [
            SimpleNamespace(
                condition="DFT_EN",
                default=False,
                module="ls_ls1_dfx_top_generic",
                ports=["clk", "dft_in", "tap_in", "out"],
                parameters=["COMMON", "DFT_WIDTH"],
            ),
            SimpleNamespace(
                condition=None,
                default=True,
                module="dfx_top_default",
                ports=["clk", "out"],
                parameters=["COMMON"],
            ),
        ]
        inner_inst = ModuleInstance(
            name="ls_ls1_dfx_inst",
            module=inner_module,
            parameters={
                common_parameter._id: ElaboratableValue("COMMON"),
                dft_parameter._id: ElaboratableValue("DFT_WIDTH"),
            },
            conditional_variants=variants,
        )
        outer_clk = Port(name="clk", direction=PortDirection.IN)
        outer_dft_in = Port(name="dft_in", direction=PortDirection.IN, condition="DFT_EN")
        outer_tap_in = Port(name="tap_in", direction=PortDirection.IN, condition="DFT_TAP_EN")
        outer_out = Port(name="out", direction=PortDirection.OUT)
        outer_module = Module(
            id=Identifier(name="child"),
            ports=[outer_clk, outer_dft_in, outer_tap_in, outer_out],
            parameters=[Parameter(name="COMMON", default_value=ElaboratableValue(1))],
            conditional_parameters=[
                (
                    "DFT_EN",
                    [
                        Parameter(
                            name="DFT_WIDTH",
                            default_value=ElaboratableValue("dft_pkg::WIDTH"),
                            type="int",
                        )
                    ],
                )
            ],
            design=Design(
                components=[inner_inst],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_clk),
                        ReferencedPort(io=clk, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_dft_in),
                        ReferencedPort(io=dft_in, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_tap_in),
                        ReferencedPort(io=tap_in, instance=inner_inst),
                    ),
                    PortConnection(
                        ReferencedPort(io=out, instance=inner_inst),
                        ReferencedPort.external(outer_out),
                    ),
                ],
            ),
            connection_conditions={
                "ls_ls1_dfx_inst": {
                    "tap_in": {
                        "condition": "DFT_TAP_EN",
                        "else": "'0",
                    }
                }
            },
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [rendered] = backend.serialize(backend.represent(outer_module), combine=True)
        content = rendered.content

        assert "`ifdef DFT_EN" in content
        assert "`else" in content
        assert content.count(") ls_ls1_dfx_inst") == 2
        assert content.count("ls_ls1_dfx_top_generic #(") == 1
        assert content.count("dfx_top_default #(") == 1
        assert (
            "`ifdef DFT_TAP_EN\n    ,\n    .tap_in(tap_in)\n`else\n    ,\n    .tap_in('0)\n`endif"
        ) in content
        assert content.count("`ifdef DFT_EN\n") == 4
        assert "`ifndef DFT_EN" not in content
        generic_branch = content.split("ls_ls1_dfx_top_generic #(", 1)[1].split(
            "`else\n  dfx_top_default", 1
        )[0]
        assert "`ifdef DFT_EN\n" not in generic_branch
        default_branch = content.split("`else\n  dfx_top_default", 1)[1]
        assert ".dft_in(dft_in)" not in default_branch
        assert content.count(".COMMON(COMMON)") == 2
        assert content.count(".DFT_WIDTH(DFT_WIDTH)") == 1
        assert "parameter int DFT_WIDTH = dft_pkg::WIDTH" in content

    def test_conditional_internal_net_declaration_emits_ifdef(self):
        src_port = Port(
            name="feature_bus",
            direction=PortDirection.OUT,
            type=Bits(dimensions=[Dimensions(ElaboratableValue(7))]),
        )
        sink_port = Port(
            name="feature_bus",
            direction=PortDirection.IN,
            type=Bits(dimensions=[Dimensions(ElaboratableValue(7))]),
        )
        src_module = Module(
            id=Identifier(name="src"),
            ports=[src_port],
            design=Design(),
            conditionals={"FEATURE_EN": IPCorePorts(output={"feature_bus"})},
        )
        sink_module = Module(
            id=Identifier(name="sink"),
            ports=[sink_port],
            design=Design(),
            conditionals={"FEATURE_EN": IPCorePorts(input={"feature_bus"})},
        )
        src_inst = ModuleInstance(name="src_i", module=src_module)
        sink_inst = ModuleInstance(name="sink_i", module=sink_module)
        outer = Module(
            id=Identifier(name="outer"),
            ports=[Port(name="clk", direction=PortDirection.IN)],
            design=Design(
                components=[src_inst, sink_inst],
                connections=[
                    PortConnection(
                        source=ReferencedPort(instance=src_inst, io=src_port),
                        target=ReferencedPort(instance=sink_inst, io=sink_port),
                    ),
                ],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        content = out.content

        net_decl_ifdef = "`ifdef FEATURE_EN\n  logic [7:0] feature_bus;\n`endif"
        assert net_decl_ifdef in content
        assert content.count("`ifdef FEATURE_EN") == 3
        assert "    .feature_bus(feature_bus)\n`endif" in content

    def test_generate_array_net_source_is_indexed_per_iteration(self):
        src_port = Port(
            name="done",
            direction=PortDirection.OUT,
            type=Bits(dimensions=[Dimensions(ElaboratableValue(3))]),
        )
        sink_port = Port(
            name="done_all",
            direction=PortDirection.IN,
            type=Bits(dimensions=[Dimensions(ElaboratableValue(3))]),
        )
        unit = ModuleInstance(
            name="unit",
            module=Module(id=Identifier(name="unit"), ports=[src_port], design=Design()),
            generate_array=SimpleNamespace(
                index_var="i",
                size=4,
                generate_name="units",
                case=None,
                if_=None,
                module="unit",
                instance_name="unit",
                parameters={},
            ),
        )
        sink = ModuleInstance(
            name="sink",
            module=Module(id=Identifier(name="sink"), ports=[sink_port], design=Design()),
        )
        outer = Module(
            id=Identifier(name="outer"),
            ports=[Port(name="clk", direction=PortDirection.IN)],
            design=Design(components=[unit, sink], connections=[]),
        )
        outer.add_net("done", "unit", "done", [("sink", "done_all")], bound=[3, 0])

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)

        assert "logic [3:0] done;" in out.content
        assert ".done(done[i])" in out.content
        assert ".done_all(done)" in out.content

    def test_generate_array_if_branch_emits_only_its_declared_ports(self):
        shared = Port(name="shared", direction=PortDirection.IN)
        core_only = Port(name="core_only", direction=PortDirection.IN)
        stub_only = Port(name="stub_only", direction=PortDirection.IN)

        def branch(module, ports, condition=None, else_=None):
            return SimpleNamespace(
                condition=condition,
                elseif=None,
                else_=else_,
                block=SimpleNamespace(
                    name="core",
                    instance=SimpleNamespace(
                        module=module, name="core", parameters={}, ports=ports
                    ),
                ),
            )

        unit = ModuleInstance(
            name="unit",
            module=Module(
                id=Identifier(name="core_m"),
                ports=[shared, core_only, stub_only],
                design=Design(),
            ),
            generate_array=SimpleNamespace(
                index_var="c",
                size=4,
                generate_name="cores",
                case=None,
                if_=[
                    branch("core_m", ["shared", "core_only"], condition="c < 2"),
                    branch("stub_m", ["shared", "stub_only"], else_=True),
                ],
                module=None,
                instance_name=None,
                parameters={},
            ),
        )
        externals = {
            p.name: Port(name=p.name, direction=PortDirection.IN)
            for p in (shared, core_only, stub_only)
        }
        outer = Module(
            id=Identifier(name="outer"),
            ports=list(externals.values()),
            design=Design(
                components=[unit],
                connections=[
                    PortConnection(
                        ReferencedPort.external(externals[p.name]),
                        ReferencedPort(io=p, instance=unit),
                    )
                    for p in (shared, core_only, stub_only)
                ],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)

        core_text = out.content.split("core_m core (", 1)[1].split(");", 1)[0]
        stub_text = out.content.split("stub_m core (", 1)[1].split(");", 1)[0]
        assert ".shared(shared)" in core_text and ".core_only(core_only)" in core_text
        assert "stub_only" not in core_text
        assert ".shared(shared)" in stub_text and ".stub_only(stub_only)" in stub_text
        assert "core_only" not in stub_text

    def test_no_conditionals_emits_no_ifdef(self):
        # Regression check: a module without conditionals must produce SV
        # output containing no ifdef/endif markers at all.
        clk = Port(name="clk", direction=PortDirection.IN)
        inner = Module(id=Identifier(name="inner"), ports=[clk], design=Design())
        inner_inst = ModuleInstance(name="x", module=inner)
        outer_clk = Port(name="clk", direction=PortDirection.IN)
        outer = Module(
            id=Identifier(name="outer"),
            ports=[outer_clk],
            design=Design(
                components=[inner_inst],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_clk),
                        ReferencedPort(io=clk, instance=inner_inst),
                    ),
                ],
            ),
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        assert "`ifdef" not in out.content
        assert "`endif" not in out.content

    @staticmethod
    def _build_outer_with_conditional_inner(inner_conditionals, port_names):
        """Build outer/inner module pair where every named port is wired through.

        Used by the comma-bug regression tests below.  `port_names` is the order
        in which the OUTER module declares its ports (mixing baseline and
        conditional names).  `inner_conditionals` maps a macro name to the set
        of port names that should be wrapped under that macro on the inner IP.

        The outer port of each conditional inner port carries the same
        ``condition=`` (an external whose only consumer is a conditional
        component port gets the same `ifdef`). There is no automatic name-match inference,
        so it is set explicitly.
        """
        inner_port_objs = {n: Port(name=n, direction=PortDirection.IN) for n in port_names}
        port_to_cond = {n: cond for cond, names in inner_conditionals.items() for n in names}
        conditionals = {
            cond: IPCorePorts(input=set(names)) for cond, names in inner_conditionals.items()
        }
        inner_module = Module(
            id=Identifier(name="inner"),
            ports=list(inner_port_objs.values()),
            design=Design(),
            conditionals=conditionals,
        )
        inner_inst = ModuleInstance(name="x", module=inner_module)

        outer_port_objs = {
            n: Port(name=n, direction=PortDirection.IN, condition=port_to_cond.get(n))
            for n in port_names
        }
        outer_module = Module(
            id=Identifier(name="outer"),
            ports=list(outer_port_objs.values()),
            design=Design(
                components=[inner_inst],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_port_objs[n]),
                        ReferencedPort(io=inner_port_objs[n], instance=inner_inst),
                    )
                    for n in port_names
                ],
            ),
        )
        return outer_module

    def test_conditional_last_section_no_trailing_comma_before_endif(self):
        # The original bug: the LAST conditional port has no comma but the port
        # before it does, so `undef <macro>` leaves a trailing comma. After the
        # fix the comma is inside the ifdef, so the last baseline port carries
        # no trailing comma in the rendered text.
        outer = self._build_outer_with_conditional_inner(
            inner_conditionals={"FEATURE_EN": {"feature_in"}},
            port_names=["clk", "rst", "data", "feature_in"],
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        content = out.content

        # Module declaration: the leading comma sits inside the ifdef, on its
        # own line.
        assert (
            "    input logic data\n`ifdef FEATURE_EN\n    ,\n    input logic feature_in\n`endif"
        ) in content

        # Component instantiation: same shape.
        assert (
            "    .rst(rst)\n`ifdef FEATURE_EN\n    ,\n    .feature_in(feature_in)\n`endif"
        ) in content

        # Last baseline port absolutely must NOT carry a trailing comma
        # immediately before the ifdef — that's the failure mode the fix
        # addresses.
        assert "input logic data,\n`ifdef" not in content
        assert ".data(data),\n`ifdef" not in content

    def test_multiple_conditional_groups_each_has_leading_comma(self):
        # Two distinct macros at the tail of the port list. Each ifdef block
        # owns its own leading comma so that any subset of them can be
        # `undef`-ed without leaving a dangling comma.
        outer = self._build_outer_with_conditional_inner(
            inner_conditionals={"COND_A": {"port_a"}, "COND_B": {"port_b"}},
            port_names=["clk", "port_a", "port_b"],
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        content = out.content

        # Both groups carry their own leading comma on its own line.
        assert "`ifdef COND_A\n    ,\n    input logic port_a\n`endif" in content
        assert "`ifdef COND_B\n    ,\n    input logic port_b\n`endif" in content

        # The clk baseline port has no trailing comma — the bridge to COND_A
        # is owned by COND_A's leading comma.
        assert "input logic clk\n`ifdef COND_A" in content

        # The COND_A section's port has no trailing comma either — the bridge
        # to COND_B is owned by COND_B's leading comma.
        assert "    input logic port_a\n`endif\n`ifdef COND_B" in content

    def test_baseline_only_no_intf_ext_unchanged(self):
        # Regression: baseline-only (the test_default_port_value shape) must
        # still render exactly the original golden output. The new section
        # machinery must not inject a stray leading comma anywhere.
        clk = Port(name="clk", direction=PortDirection.IN)
        rst = Port(name="rst", direction=PortDirection.IN)
        outer = Module(
            id=Identifier(name="outer"),
            ports=[clk, rst],
            design=Design(),
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        assert (
            out.content
            == """module outer (
    input logic clk,
    input logic rst
);

endmodule
"""
        )

    def test_baseline_empty_multiple_conditionals_raises(self):
        # The leading-comma strategy can't pick a "first emitted" section
        # statically if no baseline anchor exists. Reject loudly.
        outer = self._build_outer_with_conditional_inner(
            inner_conditionals={"COND_A": {"port_a"}, "COND_B": {"port_b"}},
            port_names=["port_a", "port_b"],
        )
        backend = SystemVerilogBackend(desc_comms=False)
        with pytest.raises(NotImplementedError, match="conditional compilation"):
            backend.represent(outer)

    def test_baseline_empty_single_conditional_ok(self):
        # Single conditional group with no baseline is fine — the section is
        # the first thing emitted so no leading comma is ever needed.
        outer = self._build_outer_with_conditional_inner(
            inner_conditionals={"COND_A": {"a", "b"}},
            port_names=["a", "b"],
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        content = out.content
        # Single-group emission has no leading comma — `a` is the first port
        # overall, and `b` follows in the same section with a normal trailing
        # comma after `a`.
        assert ("`ifdef COND_A\n    input logic a,\n    input logic b\n`endif") in content
        # And no leading `    ,` lines anywhere — a single group never needs one.
        assert "\n    ,\n" not in content

    def test_conditional_port_preserves_direction_override(self):
        outer = Module(
            id=Identifier(name="outer"),
            ports=[
                Port(name="clk", direction=PortDirection.IN),
                Port(
                    name="analog_pad",
                    direction=PortDirection.INOUT,
                    condition="SENSOR_EN",
                    direction_overrides={"VERILATOR": PortDirection.OUT},
                ),
            ],
            design=Design(),
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)

        assert (
            "`ifdef SENSOR_EN\n"
            "    ,\n"
            "`ifdef VERILATOR\n"
            "    output logic analog_pad\n"
            "`else\n"
            "    inout wire analog_pad\n"
            "`endif\n"
            "`endif"
        ) in out.content

    def test_conditional_sv_parses_under_all_macro_combinations(self):
        # The load-bearing test: render a module whose last group is
        # conditional, then parse the SV via pyslang under every combination
        # of defined/undefined macros. The pre-fix template would fail the
        # 'COND_A undef' branch with a trailing-comma syntax error.
        from pyslang import Bag, PreprocessorOptions

        outer = self._build_outer_with_conditional_inner(
            inner_conditionals={"COND_A": {"port_a"}, "COND_B": {"port_b"}},
            port_names=["clk", "port_a", "port_b"],
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)

        for combo in (
            [],
            ["COND_A"],
            ["COND_B"],
            ["COND_A", "COND_B"],
        ):
            preproc = PreprocessorOptions()
            preproc.predefines = list(combo)
            options = Bag()
            options.preprocessorOptions = preproc
            srcman = SourceManager()
            tree = SyntaxTree.fromText(out.content, srcman, name=out.filename, options=options)
            deng = DiagnosticEngine(srcman)
            comp = Compilation()
            comp.addSyntaxTree(tree)
            errors = [d for d in comp.getAllDiagnostics() if d.isError()]
            pretty = deng.reportAll(srcman, errors)
            assert not errors, (
                f"SV failed to parse with predefines={combo}:\n{pretty}\n\nSource:\n{out.content}"
            )

    def test_nested_branch_paths_preserve_elsif_else_and_declarations(self):
        outer_frame = ConditionalPathFrame(
            branches=(ConditionalBranch("ifdef", "OUTER"),),
            selected=0,
        )
        inner_frame = ConditionalPathFrame(
            branches=(ConditionalBranch("ifdef", "INNER"),),
            selected=0,
        )
        mode_branches = (
            ConditionalBranch("ifdef", "MODE_SMALL"),
            ConditionalBranch("elsif", "MODE_WIDE"),
            ConditionalBranch("else"),
        )
        paths = [
            (outer_frame, inner_frame, ConditionalPathFrame(mode_branches, selected))
            for selected in range(3)
        ]

        inner_clk = Port(name="clk", direction=PortDirection.IN)
        inner_mode = Port(
            name="mode",
            direction=PortDirection.IN,
            condition_path=paths[0],
        )
        wide_type = Bits(dimensions=[Dimensions(upper=ElaboratableValue(3))])
        inner_mode.add_conditional_declaration(paths[1], PortDirection.IN, wide_type)
        inner_mode.add_conditional_declaration(paths[2], PortDirection.OUT, Bit())
        inner = Module(
            id=Identifier(name="inner"),
            ports=[inner_clk, inner_mode],
            design=Design(),
        )
        instance = ModuleInstance(name="x", module=inner)

        outer_clk = Port(name="clk", direction=PortDirection.IN)
        outer_mode = Port(
            name="mode",
            direction=PortDirection.IN,
            condition_path=paths[0],
        )
        outer_mode.add_conditional_declaration(paths[1], PortDirection.IN, wide_type)
        outer_mode.add_conditional_declaration(paths[2], PortDirection.OUT, Bit())
        outer = Module(
            id=Identifier(name="outer"),
            ports=[outer_clk, outer_mode],
            design=Design(
                components=[instance],
                connections=[
                    PortConnection(
                        ReferencedPort.external(outer_clk),
                        ReferencedPort(io=inner_clk, instance=instance),
                    ),
                    PortConnection(
                        ReferencedPort.external(outer_mode),
                        ReferencedPort(io=inner_mode, instance=instance),
                    ),
                ],
            ),
        )

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(outer), combine=True)
        assert (
            "`ifdef MODE_SMALL\n"
            "    ,\n"
            "    input logic mode\n"
            "`elsif MODE_WIDE\n"
            "    ,\n"
            "    input logic [3:0] mode\n"
            "`else\n"
            "    ,\n"
            "    output logic mode\n"
            "`endif"
        ) in out.content
        assert out.content.count(".mode(mode)") == 3
