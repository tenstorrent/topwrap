# Copyright (c) 2025-2026 Antmicro <www.antmicro.com>
# SPDX-License-Identifier: Apache-2.0

from itertools import product
from pathlib import Path
from typing import Callable, Optional, Union

import marshmallow
import pytest
from simpleeval import simple_eval

from examples.ir_examples.modules import ALL_MODULES, lfsr_gen
from topwrap.backend.kpm.common import Positions
from topwrap.backend.yaml.common.interface_schema import InterfaceDefinitionDescription
from topwrap.backend.yaml.common.ip_core_schema import (
    IPCoreDescriptionFrontendException,
    param_to_ir_param,
)
from topwrap.backend.yaml.common.types import ComplexParameter
from topwrap.frontend.yaml.design import DesignDescriptionFrontend, DesignPositionsFrontend
from topwrap.frontend.yaml.frontend import YamlFrontend
from topwrap.frontend.yaml.interface import InterfaceDefinitionDescriptionFrontend
from topwrap.frontend.yaml.ip_core import IPCoreDescriptionFrontend
from topwrap.model.connections import PortDirection, ReferencedPort
from topwrap.model.design import Design
from topwrap.model.hdl_types import Bit, Bits, BitStruct, Dimensions, LogicArray
from topwrap.model.interface import InterfaceMode, InterfaceSignalConfiguration
from topwrap.model.misc import ElaboratableValue, Identifier
from topwrap.model.module import Module
from topwrap.plugin.base import IPGeneratorNotFoundException, IPGeneratorOptionsException
from topwrap.repo.user_repo import InterfaceDefinitionResource
from topwrap.resource_field import (
    FileReferenceHandler,
    GitReferenceHandler,
    RepoReferenceHandler,
    ResourceReferenceHandler,
    UriReferenceHandler,
    YamlCommonSchemes,
)
from topwrap.util import get_config

from .test_ir_examples import TestIrExamples


def _mkconn(
    des: Design,
    i1n: Optional[str],
    p1n: str,
    i2n: Optional[Union[str, ElaboratableValue]],
    p2n: str,
):
    const = isinstance(i2n, ElaboratableValue)
    i1 = None if i1n is None else des.components.find_by_name(i1n)
    i2 = None if i2n is None else des.components.find_by_name(i2n) if not const else i2n
    p1 = des.parent.ports.find_by_name(p1n) if i1 is None else i1.module.ports.find_by_name(p1n)
    p2 = (
        des.parent.ports.find_by_name(p2n)
        if i2 is None or const
        else i2.module.ports.find_by_name(p2n)
    )
    return (
        ReferencedPort(instance=i1, io=p1),
        ReferencedPort(instance=i2, io=p2) if not const else i2,
    )


class TestDesignDescriptionFrontend:
    def test_interface_parameters_on_interconnect_external(self, interface_parameter_data: Path):
        design, _ = DesignDescriptionFrontend().parse_file(
            interface_parameter_data / "interconnect.yaml"
        )
        external = design.parent.interfaces.find_by_name_or_error("bus")
        external.flatten()

        assert design.parent.ports.find_by_name_or_error("bus_data").type.size.elaborate() == 32

    @pytest.mark.parametrize(
        ["design", "validator"],
        [
            (Path("examples/ir_examples/simple/design.yaml"), TestIrExamples.ir_simple),
            (Path("examples/ir_examples/interface/design.yaml"), TestIrExamples.ir_interface),
            (Path("examples/ir_examples/hierarchical/design.yaml"), TestIrExamples.ir_hierarchy),
            (Path("examples/ir_examples/interconnect/design.yaml"), TestIrExamples.ir_interconnect),
            (Path("examples/ir_examples/inverted/design.yaml"), TestIrExamples.ir_inverted),
            (Path("examples/ir_examples/clocks/design.yaml"), TestIrExamples.ir_clocks),
        ],
    )
    def test_ir(self, design: Path, validator: Callable[[Module], None]):
        design_ir, _ = DesignDescriptionFrontend(ALL_MODULES).parse_file(design)
        design_ir.update_interconnects_from_memory_maps()
        validator(design_ir.parent)

    def test_complex_yaml(self):
        front = DesignDescriptionFrontend()
        des, _ = front.parse_file(
            Path("tests/data/data_kpm/conversions/complex/project_complex.yaml")
        )
        des.update_interconnects_from_memory_maps()

        comps = ("s1_mod_3", "s1_mod_3_2", "s1_mod_3_3", "s2_mod_1", "s2_mod_2", "SUB")
        assert len(des.components) == len(comps)
        for comp in comps:
            assert des.components.find_by_name(comp) is not None

        assert des.parent.id.name == "top"
        assert len(des.parent.interfaces) == 0
        assert len(des.parent.parameters) == 0
        assert len(des.parent.ports) == 5

        ports = [
            (PortDirection.IN, "c_unt_in"),
            (PortDirection.IN, "cin"),
            (PortDirection.OUT, "cout"),
            (PortDirection.OUT, "cs_s1_f_int_out_2"),
            (PortDirection.INOUT, "legacy_external_type"),
        ]

        for dir, name in ports:
            p = des.parent.ports.find_by_name(name)
            assert p is not None and p.direction == dir

        params = [("s1_mod_3", 12), ("s1_mod_3_2", 11), ("s1_mod_3_3", 13)]

        for name, value in params:
            c = des.components.find_by_name(name)
            assert c is not None
            p = c.module.parameters.find_by_name("SUB_VALUE")
            assert p is not None and c.parameters[p._id].value == str(value)

        conns = [
            _mkconn(des, None, "c_unt_in", "SUB", "customized_ext_name_port"),
            _mkconn(des, None, "legacy_external_type", "SUB", "legacy_external_type"),
            _mkconn(des, None, "cs_s1_f_int_out_2", "s1_mod_3_3", "cs_s1_f_int_out_2"),
            _mkconn(des, "s1_mod_3", "cs_s1_mint_in_2", "s2_mod_1", "cs_s2_mint_out_2"),
            _mkconn(des, "s1_mod_3_2", "cs_s1_mint_in_2", "s1_mod_3", "cs_s1_f_int_out_2"),
            _mkconn(des, "s2_mod_1", "cs_s2_f_int_in_2", "s1_mod_3_2", "cs_s1_f_int_out_2"),
        ]

        for src, trg in conns:
            assert [*des.connections_with(src)] == [trg]

        hier = des.components.find_by_name("SUB").module.design
        assert hier is not None

        comps = ("SUB", "BETWEEN", "SUBEMPTY", "s1_mod_2", "s1_mod_2_2")
        assert len(hier.components) == len(comps)
        for comp in comps:
            assert hier.components.find_by_name(comp) is not None

        conns = [
            _mkconn(hier, None, "customized_ext_name_port", "SUB", "cs_s2_f_int_in_2"),
            _mkconn(hier, None, "legacy_external_type", "s1_mod_2", "cs_s1_mint_in_1"),
            _mkconn(hier, "SUB", "cs_s1_mint_in_2", "BETWEEN", "exposed"),
            _mkconn(hier, "s1_mod_2_2", "cs_s1_mint_in_1", "s1_mod_2", "cs_s1_f_int_out_1"),
        ]

        for src, trg in conns:
            assert [*hier.connections_with(src)] == [trg]

        betw = hier.components.find_by_name("BETWEEN").module.design

        assert betw is not None
        assert len(betw.components) == 1
        assert betw.components[0].name == "c_mod_2"

        conns = [
            _mkconn(betw, "c_mod_2", "c_int_out_2", None, "exposed"),
            _mkconn(betw, "c_mod_2", "c_mod_in_2", ElaboratableValue(666), ""),
        ]

        for src, trg in conns:
            assert [*betw.connections_with(src)] == [trg]

        assert (e := hier.components.find_by_name("SUBEMPTY").module.design) is not None
        assert e.components.find_by_name("SUBEMPTY") is not None

        assert (sub2 := hier.components.find_by_name("SUB").module.design) is not None

        conns = [
            _mkconn(sub2, "s1_mod_3_2", "cs_s1_mint_in_2", None, "cs_s1_mint_in_2"),
        ]

        assert [*sub2.connections_with(conns[0][0])] == [conns[0][1]]

    def test_prefers_preloaded(self):
        des = Path("examples/ir_examples/simple/design.yaml")
        preloaded, _ = DesignDescriptionFrontend([lfsr_gen]).parse_file(des)
        fresh, _ = DesignDescriptionFrontend().parse_file(des)

        assert preloaded.components.find_by_name("gen1").module is lfsr_gen
        assert fresh.components.find_by_name("gen1").module is not lfsr_gen

    def test_generate(self):
        design = "ips:\n  gen1:\n    generate:\n      provider: lfsr\n      options: {seed: 1}\n"
        calls = []
        gens = {"lfsr": lambda name, opts, base: calls.append((name, opts, base)) or lfsr_gen}

        des, _ = DesignDescriptionFrontend(ip_generators=gens).parse_str(design)

        assert des.components.find_by_name_or_error("gen1").module is lfsr_gen
        assert calls == [("gen1", {"seed": 1}, Path())]

        with pytest.raises(IPGeneratorNotFoundException, match="generator 'lfsr'"):
            DesignDescriptionFrontend().parse_str(design)

        def bad_options(name, opts, base):
            raise IPGeneratorOptionsException("bad seed")

        with pytest.raises(
            IPGeneratorOptionsException, match="IP 'gen1' .provider 'lfsr'.: bad seed"
        ):
            DesignDescriptionFrontend(ip_generators={"lfsr": bad_options}).parse_str(design)

    def test_extensions(self):
        des = """
        name: design
        extensions:
            key0: 123
            key1: text
            key2: [1, 2, 3]
            key3:
                subkey1: 123
        """

        mod, _ = DesignDescriptionFrontend().parse_str(des)
        exts = list(mod.extensions)

        assert len(exts) == 4
        assert exts[0].name == "key0"
        assert exts[0].data == 123

        assert exts[1].name == "key1"
        assert exts[1].data == "text"

        assert exts[2].name == "key2"
        assert exts[2].data == [1, 2, 3]

        assert exts[3].name == "key3"
        assert exts[3].data == {"subkey1": 123}

    def test_config_field(self):
        no_config = """
            name: top
        """
        sep = "\n                    "
        config_repo_template = """
            name: top
            config:
                {rep}
                {fic}
        """
        force_interface_compliance = [None, True, False]

        repositories: list[dict[str, ResourceReferenceHandler]] = [
            {},
            {"a": RepoReferenceHandler("abc", ["def"])},
            {"a": UriReferenceHandler("abc", ["def"])},
            {"a": GitReferenceHandler("abc", ["def"])},
            {"a": FileReferenceHandler("abc", ["def"])},
        ]
        required_handlers = YamlCommonSchemes.handlers
        assert all(
            any(isinstance(h, req_h) for r in repositories for h in r.values())
            for req_h in required_handlers
        ), "test_config_output does not cover all reference handlers"

        for fic, rep in product(force_interface_compliance, repositories):
            front = DesignDescriptionFrontend()
            if fic is None and not rep:
                source_yaml = no_config
                out, _ = front.parse_str(source_yaml)
                assert out.config is None
            else:
                repo_source = ""
                if rep:
                    repo_source = (
                        "repositories:"
                        + sep
                        + "   "
                        + (sep + "    ").join(f"{name}: {h.to_str()}" for name, h in rep.items())
                    )

                fic_source = ""
                if fic is not None:
                    fic_source = f"force_interface_compliance: {fic}"

                source_yaml = config_repo_template.format(fic=fic_source, rep=repo_source)
                print(source_yaml)
                out, _ = front.parse_str(source_yaml)

                assert out.config is not None
                assert out.config.force_interface_compliance == (False if fic is None else fic)

                assert set(out.config.repositories) == set(rep.keys())
                keys = rep.keys()
                assert all(type(out.config.repositories[k]) is type(rep[k]) for k in keys)
                assert all(out.config.repositories[k].to_str() == rep[k].to_str() for k in keys)

    def test_multidimensional_top_level_ports(self):
        des = """
        name: top
        external:
          ports:
            in:
              - name: in_arr
                bound:
                  - [1, 0]
                  - [7, 0]
                  - [3, 0]
            out:
              - name: out_vec
                bound:
                  - [15, 0]
        """

        mod, _ = DesignDescriptionFrontend().parse_str(des)

        in_arr = mod.parent.ports.find_by_name_or_error("in_arr")
        out_vec = mod.parent.ports.find_by_name_or_error("out_vec")

        assert isinstance(in_arr.type, LogicArray)
        assert in_arr.type.dimensions == [
            Dimensions(upper=ElaboratableValue(1), lower=ElaboratableValue(0)),
            Dimensions(upper=ElaboratableValue(7), lower=ElaboratableValue(0)),
            Dimensions(upper=ElaboratableValue(3), lower=ElaboratableValue(0)),
        ]
        assert isinstance(out_vec.type, LogicArray)
        assert out_vec.type.dimensions == [
            Dimensions(upper=ElaboratableValue(15), lower=ElaboratableValue(0))
        ]

    def test_memory_map_params(self):
        des = """
        name: top
        ips:
            mem:
                file: file:examples/ir_examples/interconnect/ips/mem.yaml

        memory_maps:
            mm:
                mem:
                    address: 0x1000
                    size: 4096
        """

        design, _ = DesignDescriptionFrontend().parse_str(des)
        sub = design.memory_maps["mm"].map[0x1000]

        assert sub.ref_iface.instance.name == "mem"
        assert sub.ref_iface.io.name == "bus"
        assert sub.parameters == {"size": 4096}

    def test_memory_map_explicit_params(self):
        des = """
        name: top
        ips:
            mem:
                file: file:examples/ir_examples/interconnect/ips/mem.yaml

        memory_maps:
            mm:
                mem:
                    address: 0x1000
                    params:
                        foo: bar
                    size: 4096
        """

        design, _ = DesignDescriptionFrontend().parse_str(des)
        sub = design.memory_maps["mm"].map[0x1000]

        assert sub.parameters == {"foo": "bar", "size": 4096}

    def test_bad_memory_map_duplicate_params(self):
        des = """
        name: top
        ips:
            mem:
                file: file:examples/ir_examples/interconnect/ips/mem.yaml

        memory_maps:
            mm:
                mem:
                    address: 0x1000
                    params:
                        size: 1
                    size: 4096
        """

        with pytest.raises(marshmallow.ValidationError, match="duplicate keys"):
            DesignDescriptionFrontend().parse_str(des)

    def test_multiple_inout_same_name(self):
        des = """
        name: top

        ips:
            gpio0:
                file: file:tests/data/data_yaml/ipcore/inout.yaml
            gpio1:
                file: file:tests/data/data_yaml/ipcore/inout.yaml
            gpio2:
                file: file:tests/data/data_yaml/ipcore/inout.yaml
            gpio3:
                file: file:tests/data/data_yaml/ipcore/inout.yaml
            gpio4:
                file: file:tests/data/data_yaml/ipcore/inout.yaml

        external:
            ports:
                inout:
                - [gpio0, gpio]
                - [gpio1, gpio]
                - [gpio2, gpio]
                - [gpio3, gpio]
                - [gpio4, gpio]
        """
        des, _ = DesignDescriptionFrontend().parse_str(des)
        mod = des.parent
        assert len(mod.ports) == 5
        assert mod.ports[0].name == "gpio"
        assert mod.ports[1].name == "gpio$1"
        assert mod.ports[2].name == "gpio$2"
        assert mod.ports[3].name == "gpio$3"
        assert mod.ports[4].name == "gpio$4"

    def test_top_level_parameters_int_and_complex(self):
        # The design.yaml schema accepts a top-level `parameters:` block; each
        # entry becomes a Parameter on the parent Module IR.
        des, _ = DesignDescriptionFrontend().parse_str(
            """
parameters:
  AW: 32
  DW: 0x40
  TAG: "8'd5"
  COMPLEX:
    width: 16
    value: 7
ips: {}
"""
        )
        params = des.parent.parameters
        assert len(params) == 4

        aw = params.find_by_name_or_error("AW")
        dw = params.find_by_name_or_error("DW")
        tag = params.find_by_name_or_error("TAG")
        cmplx = params.find_by_name_or_error("COMPLEX")

        assert aw.default_value == ElaboratableValue(32)
        # 0x40 is an int literal in YAML; should land as ElaboratableValue(64).
        assert dw.default_value == ElaboratableValue(64)
        # Strings pass through as expression text.
        assert tag.default_value == ElaboratableValue("8'd5")
        # Complex (sized) params get rendered as <width>'d<value>.
        assert cmplx.default_value == param_to_ir_param(ComplexParameter(value=7, width=16))

    def test_top_level_parameters_default_empty(self):
        # No `parameters:` key → parent Module has no parameters.
        des, _ = DesignDescriptionFrontend().parse_str(
            """
ips: {}
"""
        )
        assert len(des.parent.parameters) == 0

    def test_port_connection_rejects_sv_concatenation(self, caplog):
        ip = Path("examples/ir_examples/interface/ips/receiver.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  rec:
    file: file:{ip}
external:
  ports:
    in: [clk_a, clk_b, rst]
connections:
  ports:
    rec:
      clk: "{{clk_a, clk_b}}"
      rst: rst
"""
        )
        assert "Inline SystemVerilog concatenations are not supported" in caplog.text
        assert not any(
            connection.target.io.name == "clk"
            for connection in des.connections
            if hasattr(connection, "target")
        )

    def test_top_level_parameter_forwarded_to_component(self):
        # The classic use case: declare a top parameter and forward it down to
        # an instance's parameter override. The component IP defaults DW to 32;
        # the forward should override that with the top's `DW` expression.
        ip_yaml_path = Path("examples/ir_examples/interconnect/ips/wb_passthrough.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
parameters:
  AW: 32
  DW: 32
ips:
  wb_pass:
    file: file:{ip_yaml_path}
    parameters:
      AW: AW
      DW: DW
"""
        )
        top_aw = des.parent.parameters.find_by_name_or_error("AW")
        top_dw = des.parent.parameters.find_by_name_or_error("DW")
        assert top_aw.default_value == ElaboratableValue(32)
        assert top_dw.default_value == ElaboratableValue(32)

        wb_pass = des.components.find_by_name("wb_pass")
        assert wb_pass is not None
        ip_aw = wb_pass.module.parameters.find_by_name_or_error("AW")
        ip_dw = wb_pass.module.parameters.find_by_name_or_error("DW")
        # The instance override carries the *expression* "AW"/"DW" pointing at
        # the top-level parameter, not the literal default.
        assert wb_pass.parameters[ip_aw._id] == ElaboratableValue("AW")
        assert wb_pass.parameters[ip_dw._id] == ElaboratableValue("DW")

    def test_per_instance_distinct_parameter_bindings(self):
        # REQ-P4: each instance may bind the same submodule parameter to a
        # different top-level parameter expression.
        ip_yaml_path = Path("examples/ir_examples/interconnect/ips/wb_passthrough.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
parameters:
  AW_A: 32
  AW_B: 64
  DW: 32
ips:
  pass_a:
    file: file:{ip_yaml_path}
    parameters:
      AW: AW_A
      DW: DW
  pass_b:
    file: file:{ip_yaml_path}
    parameters:
      AW: AW_B
      DW: DW
"""
        )
        pass_a = des.components.find_by_name("pass_a")
        pass_b = des.components.find_by_name("pass_b")
        assert pass_a is not None and pass_b is not None
        aw = pass_a.module.parameters.find_by_name_or_error("AW")
        assert pass_a.parameters[aw._id] == ElaboratableValue("AW_A")
        assert pass_b.parameters[aw._id] == ElaboratableValue("AW_B")

    def test_localparams_yaml_to_sv(self):
        from topwrap.backend.sv.backend import SystemVerilogBackend

        ip_yaml_path = Path("examples/ir_examples/wrapper_parameters/ips/param_sink.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
parameters:
  NUM_DST_INST: 8
localparams:
  DST_W__param_sink: (NUM_DST_INST==0)?32'd1:NUM_DST_INST
external:
  ports:
    in:
      - name: din
        bound: [DST_W__param_sink-1, 0]
ips:
  sink:
    file: file:{ip_yaml_path}
    parameters:
      WIDTH: DST_W__param_sink
connections:
  ports:
    sink:
      din: din
"""
        )
        lp = des.parent.parameters.find_by_name_or_error("DST_W__param_sink")
        assert lp.is_localparam

        backend = SystemVerilogBackend(desc_comms=False)
        [out] = list(backend.serialize(backend.represent(des.parent), combine=True))
        content = out.content

        header_end = content.index(") (")
        header = content[:header_end]
        assert "parameter NUM_DST_INST = 8" in header
        assert "localparam DST_W__param_sink = (NUM_DST_INST==0)?32'd1:NUM_DST_INST" in header
        assert "input logic [DST_W__param_sink-1:0] din" in content
        assert ".WIDTH(DST_W__param_sink)" in content

    def test_sliced_source_port_connection(self):
        """``connections.ports.<inst>.<port>: [src_inst, src_port, upper,
        lower]`` is the 4-tuple form of a port connection's source ref.
        It bit-selects the source so the wired-up signal is
        ``src_inst.src_port[upper:lower]``. The frontend should attach a
        ``LogicBitSelect`` to the resulting source ReferencedPort's
        select, with both bounds preserved verbatim (symbolic strings
        survive)."""
        from topwrap.model.connections import PortConnection
        from topwrap.model.hdl_types import LogicBitSelect

        lfsr_yaml = Path("examples/ir_examples/simple/ips/lfsr_gen.yaml")
        mux_yaml = Path("examples/ir_examples/simple/ips/2mux.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  src:
    file: file:{lfsr_yaml}
  sink:
    file: file:{mux_yaml}
connections:
  ports:
    sink:
      gen1: [src, gen_out, 15, 0]
      gen2: [src, gen_out, 'WIDTH-1', 0]
"""
        )

        # Two PortConnections, one literal-bound, one symbolic-bound.
        conns = [c for c in des.connections if isinstance(c, PortConnection)]
        by_target = {c.target.io.name: c for c in conns}

        literal = by_target["gen1"]
        assert literal.source.instance is not None
        assert literal.source.instance.name == "src"
        assert literal.source.io.name == "gen_out"
        assert len(literal.source.select.ops) == 1
        assert isinstance(literal.source.select.ops[0], LogicBitSelect)
        sel = literal.source.select.ops[0].slice
        assert sel.upper == ElaboratableValue(15)
        assert sel.lower == ElaboratableValue(0)

        symbolic = by_target["gen2"]
        assert len(symbolic.source.select.ops) == 1
        sym_sel = symbolic.source.select.ops[0].slice
        # Symbolic bounds round-trip through ``ElaboratableValue("WIDTH-1")``
        # without being resolved.
        assert sym_sel.upper == ElaboratableValue("WIDTH-1")
        assert sym_sel.lower == ElaboratableValue(0)

    def test_unsliced_port_connection_has_no_select_ops(self):
        """Sanity check: the 2-tuple ``[src_inst, src_port]`` form
        (the existing full-port reference) must still produce a
        ReferencedPort with an EMPTY select.ops — adding the 4-tuple
        branch shouldn't have leaked a stray slice onto the unsliced
        path."""
        from topwrap.model.connections import PortConnection

        lfsr_yaml = Path("examples/ir_examples/simple/ips/lfsr_gen.yaml")
        mux_yaml = Path("examples/ir_examples/simple/ips/2mux.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  src:
    file: file:{lfsr_yaml}
  sink:
    file: file:{mux_yaml}
connections:
  ports:
    sink:
      gen1: [src, gen_out]
"""
        )

        conn = next(
            c
            for c in des.connections
            if isinstance(c, PortConnection) and c.target.io.name == "gen1"
        )
        assert conn.source.select.ops == []

    def test_sliced_target_port_connection(self):
        from topwrap.model.connections import PortConnection
        from topwrap.model.hdl_types import LogicBitSelect

        lfsr_yaml = Path("examples/ir_examples/simple/ips/lfsr_gen.yaml")
        mux_yaml = Path("examples/ir_examples/simple/ips/2mux.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  src:
    file: file:{lfsr_yaml}
  sink:
    file: file:{mux_yaml}
connections:
  ports:
    sink:
      "gen1[15:0]": [src, gen_out, 15, 0]
      "gen1[31:16]": [src, gen_out, 31, 16]
"""
        )

        conns = [
            connection
            for connection in des.connections
            if isinstance(connection, PortConnection) and connection.target.io.name == "gen1"
        ]
        assert len(conns) == 2
        bounds = [
            (
                connection.target.select.ops[0].slice.upper,
                connection.target.select.ops[0].slice.lower,
            )
            for connection in conns
        ]
        assert all(
            isinstance(connection.target.select.ops[0], LogicBitSelect) for connection in conns
        )
        assert (ElaboratableValue("15"), ElaboratableValue("0")) in bounds
        assert (ElaboratableValue("31"), ElaboratableValue("16")) in bounds

    def test_generate_array_index_expression_connection(self):
        from topwrap.model.connections import ConstantConnection

        mux_yaml = Path("examples/ir_examples/simple/ips/2mux.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  sink:
    file: file:{mux_yaml}
    generate_array:
      generate_name: sinks
      size: 4
      index_var: k
      module: sink
      instance_name: sink
connections:
  ports:
    sink:
      gen1: "(1)'(k)"
"""
        )

        conns = [
            connection
            for connection in des.connections
            if isinstance(connection, ConstantConnection) and connection.target.io.name == "gen1"
        ]
        assert len(conns) == 1
        assert conns[0].source == ElaboratableValue("(1)'(k)")

    def test_single_bit_target_slice_infers_scalar_external(self):
        mux_yaml = Path("examples/ir_examples/simple/ips/2mux.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  sink:
    file: file:{mux_yaml}
external:
  ports:
    in: [clk]
connections:
  ports:
    sink:
      "gen1[0]": clk
"""
        )

        clk = des.parent.ios.find_by_name("clk")
        assert clk is not None
        assert clk.type == Bit()

    def test_typed_external_ports_bare_string_is_scalar(self):
        # Backward compat: a bare-string external port is still a 1-bit Bit().
        des, _ = DesignDescriptionFrontend().parse_str(
            """
external:
  ports:
    in: [clk, rst]
ips: {}
"""
        )
        clk = des.parent.ports.find_by_name_or_error("clk")
        rst = des.parent.ports.find_by_name_or_error("rst")
        assert isinstance(clk.type, Bit)
        assert isinstance(rst.type, Bit)
        assert clk.direction is PortDirection.IN
        assert rst.direction is PortDirection.IN

    def test_typed_external_ports_tuple_form(self):
        # `[addr, 31, 0]` → 32-bit vector via the same Signal tuple form that
        # IPCoreDescription.signals already accepts.
        des, _ = DesignDescriptionFrontend().parse_str(
            """
external:
  ports:
    in:
      - clk
      - [addr, 31, 0]
    out:
      - [data, 63, 0]
ips: {}
"""
        )
        clk = des.parent.ports.find_by_name_or_error("clk")
        addr = des.parent.ports.find_by_name_or_error("addr")
        data = des.parent.ports.find_by_name_or_error("data")
        assert isinstance(clk.type, Bit)
        assert isinstance(addr.type, Bits)
        assert addr.type.dimensions[0].upper == ElaboratableValue(31)
        assert addr.type.dimensions[0].lower == ElaboratableValue(0)
        assert isinstance(data.type, Bits)
        assert data.type.dimensions[0].upper == ElaboratableValue(63)
        assert data.direction is PortDirection.OUT

    def test_typed_external_ports_complex_dict_form(self):
        # Dict form with `bound:` matches IPCoreComplexSignal.
        des, _ = DesignDescriptionFrontend().parse_str(
            """
external:
  ports:
    in:
      - name: payload
        bound: [127, 0]
ips: {}
"""
        )
        payload = des.parent.ports.find_by_name_or_error("payload")
        assert isinstance(payload.type, Bits)
        assert payload.type.dimensions[0].upper == ElaboratableValue(127)
        assert payload.type.dimensions[0].lower == ElaboratableValue(0)

    def test_typed_external_ports_multi_dim_bound(self):
        # Multi-dim form: `bound:` is a list of pairs. Each pair becomes
        # one ``Dimensions`` entry on the resulting ``Bits.dimensions``.
        des, _ = DesignDescriptionFrontend().parse_str(
            """
external:
  ports:
    in:
      - name: matrix
        bound:
          - [3, 0]
          - [7, 0]
ips: {}
"""
        )
        m = des.parent.ports.find_by_name_or_error("matrix")
        assert isinstance(m.type, Bits)
        assert len(m.type.dimensions) == 2
        assert m.type.dimensions[0].upper == ElaboratableValue(3)
        assert m.type.dimensions[0].lower == ElaboratableValue(0)
        assert m.type.dimensions[1].upper == ElaboratableValue(7)
        assert m.type.dimensions[1].lower == ElaboratableValue(0)

    def test_imports_default_empty(self):
        # No `imports:` key → module has none and the SV header carries none.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
ips: {}
"""
        )
        assert des.parent.imports == []
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        # Bare module header — no `import` statements.
        assert "import " not in out.content.split("(", 1)[0]

    def test_imports_render_in_module_header(self):
        # Declare two packages in design.yaml; both end up in the module
        # header in order.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
imports:
  - my_pkg
  - other_pkg
ips: {}
"""
        )
        assert des.parent.imports == ["my_pkg", "other_pkg"]
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        header = out.content.split("(", 1)[0]
        assert "import my_pkg::*;" in header
        assert "import other_pkg::*;" in header
        assert header.index("my_pkg") < header.index("other_pkg")

    def test_imports_dedupe_with_package_name(self):
        # `SystemVerilogDesignBackend` carries an auto-generated `package_name`
        # for shared type definitions. If a design.yaml `imports:` entry has
        # the same name, render it only once.
        from topwrap.backend.sv.design import SystemVerilogDesignBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
imports:
  - shared_pkg
  - extra_pkg
ips: {}
"""
        )
        des.update_interconnects_from_memory_maps()
        back = SystemVerilogDesignBackend(
            package_name="shared_pkg", all_pins=False, desc_comms=False
        )
        rendered = back.serialize(des.parent.design)
        # shared_pkg appears exactly once even though both sources mention it,
        # and the explicit extra_pkg still lands.
        assert rendered.count("import shared_pkg::*;") == 1
        assert "import extra_pkg::*;" in rendered

    def test_header_parameter_macros_lead_the_parameter_list(self):
        # A macro expanding to parameter declarations cannot be a Parameter,
        # so it is carried verbatim and separated from the declared entries.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
header_parameter_macros:
  - "`CORE_PARAM_PORTS_DEFAULT(`CORE_FLAVOR_PKG)"
  - "`MS_PARAM_PORTS_DEFAULT(`MS_FLAVOR_PKG)"
parameters:
  WIDTH: 8
ips: {}
"""
        )
        assert des.parent.header_parameter_macros == [
            "`CORE_PARAM_PORTS_DEFAULT(`CORE_FLAVOR_PKG)",
            "`MS_PARAM_PORTS_DEFAULT(`MS_FLAVOR_PKG)",
        ]
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        header = " ".join(out.content.split(") (", 1)[0].split())
        assert (
            "#( `CORE_PARAM_PORTS_DEFAULT(`CORE_FLAVOR_PKG), "
            "`MS_PARAM_PORTS_DEFAULT(`MS_FLAVOR_PKG), parameter"
        ) in header

    def test_header_parameter_macros_alone_open_a_parameter_list(self):
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
header_parameter_macros:
  - "`P_PARAM_PORTS"
ips: {}
"""
        )
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert " ".join(out.content.split()).count("#( `P_PARAM_PORTS )") == 1

    def test_prologue_epilogue_default_absent(self):
        # No `prologue:` or `epilogue:` keys → nothing extra wraps the SV.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
ips: {}
"""
        )
        assert des.parent.prologue is None
        assert des.parent.epilogue is None
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        # SV starts with `module …` (no header text before it) and ends right
        # at endmodule.
        assert out.content.lstrip().startswith("module ")
        assert out.content.rstrip().endswith("endmodule")

    def test_prologue_renders_before_module(self):
        # `prologue:` is verbatim SV text emitted before the module declaration.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
prologue: |
  // BEFORE_MARKER
  `define FOO 1
ips: {}
"""
        )
        assert "BEFORE_MARKER" in des.parent.prologue
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert out.content.index("BEFORE_MARKER") < out.content.index("module ")
        assert "`define FOO 1" in out.content

    def test_epilogue_renders_after_endmodule(self):
        # `epilogue:` is verbatim SV text emitted after the closing endmodule.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
epilogue: |
  // Local Variables:
  // verilog-library-extensions:(".sv")
  // End:
ips: {}
"""
        )
        assert "Local Variables" in des.parent.epilogue
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert out.content.index("endmodule") < out.content.index("Local Variables")
        assert "verilog-library-extensions" in out.content

    def test_module_includes_default_absent(self):
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
ips: {}
"""
        )
        assert des.parent.module_includes == []
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert "`include" not in out.content

    def test_module_includes_conditional_renders_before_endmodule(self):
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
module_includes:
  - condition: ASSERTION_ENABLE
    includes:
      - rtl/gen_files/foo_assertions.sv
      - rtl/gen_files/bar_assertions.sv
ips: {}
"""
        )
        assert des.parent.module_includes == [
            (
                "ASSERTION_ENABLE",
                ["rtl/gen_files/foo_assertions.sv", "rtl/gen_files/bar_assertions.sv"],
            )
        ]
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert "`ifdef ASSERTION_ENABLE" in out.content
        assert '`include "rtl/gen_files/foo_assertions.sv"' in out.content
        assert '`include "rtl/gen_files/bar_assertions.sv"' in out.content
        assert out.content.index("foo_assertions.sv") < out.content.index("endmodule")

    def test_module_includes_unconditional(self):
        from topwrap.backend.sv.backend import SystemVerilogBackend

        des, _ = DesignDescriptionFrontend().parse_str(
            """
module_includes:
  - includes:
      - rtl/common_defs.vh
ips: {}
"""
        )
        assert des.parent.module_includes == [(None, ["rtl/common_defs.vh"])]
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        assert "`ifdef" not in out.content
        assert '`include "rtl/common_defs.vh"' in out.content
        assert out.content.index("common_defs.vh") < out.content.index("endmodule")

    def test_inout_legacy_form_single_fanout(self):
        # Backward compat: a legacy `[comp, port]` entry under inout still
        # produces a single external inout wired to one component.
        ip = Path("examples/ir_examples/interface/ips/receiver.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  rec:
    file: file:{ip}
external:
  ports:
    inout:
      - [rec, ext]
"""
        )
        ext = des.parent.ports.find_by_name_or_error("ext")
        assert ext.direction is PortDirection.INOUT
        # exactly one connection touches the external port
        targets = [
            c
            for c in des.connections
            if isinstance(c, type(des.connections[0]))
            and getattr(c, "target", None) is not None
            and getattr(c.target, "io", None) is ext
        ]
        assert len(targets) == 1

    def test_inout_fanout_renders_in_sv(self):
        # End-to-end: the SV backend produces a `.ext(pad)` connection on each
        # fan-out instance from a single declared external `pad`.
        from topwrap.backend.sv.backend import SystemVerilogBackend

        ip = Path("examples/ir_examples/interface/ips/receiver.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  rec1:
    file: file:{ip}
  rec2:
    file: file:{ip}
external:
  ports:
    in: [clk, rst]
    inout:
      - name: pad
        fanout:
          - [rec1, ext]
          - [rec2, ext]
        bound: [31, 0]
connections:
  ports:
    rec1:
      clk: clk
      rst: rst
    rec2:
      clk: clk
      rst: rst
"""
        )
        des.update_interconnects_from_memory_maps()
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        # The external pad shows up in the top header as a 32-bit inout
        # with `wire` (the SV LRM-mandated net type for inouts), not `logic`.
        assert "inout wire [31:0] pad" in out.content
        # The fanout is rendered as port-map entries on each component
        # instance, not as `assign` statements (which aren't valid for
        # inouts).
        assert ".ext(pad)" in out.content
        assert "assign rec1.ext = pad;" not in out.content
        assert "assign rec2.ext = pad;" not in out.content

    def test_inout_fanout_dict_form_wires_multiple_components(self):
        # Dict form: a single top-level inout port named `pad` fans out to
        # both `rec1.ext` and `rec2.ext`. The IR ends up with one external
        # Port and two PortConnections.
        ip = Path("examples/ir_examples/interface/ips/receiver.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  rec1:
    file: file:{ip}
  rec2:
    file: file:{ip}
external:
  ports:
    inout:
      - name: pad
        fanout:
          - [rec1, ext]
          - [rec2, ext]
        bound: [31, 0]
"""
        )
        pad = des.parent.ports.find_by_name_or_error("pad")
        assert pad.direction is PortDirection.INOUT
        # bound on the YAML drove the explicit type.
        assert isinstance(pad.type, Bits)
        assert pad.type.dimensions[0].upper == ElaboratableValue(31)

        # Two PortConnections target the external pad — one per fanout entry.
        touching = [
            c
            for c in des.connections
            if getattr(c, "target", None) is not None and getattr(c.target, "io", None) is pad
        ]
        assert len(touching) == 2
        comp_names = {c.source.instance.name for c in touching}
        assert comp_names == {"rec1", "rec2"}

    def test_inout_per_fanout_slicing(self):
        # Per-component slicing via the `slices:` map on DesignInoutFanout —
        # rec1 sees pad[15:0], rec2 sees pad[31:16].
        from topwrap.backend.sv.backend import SystemVerilogBackend

        ip = Path("examples/ir_examples/interface/ips/receiver.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
ips:
  rec1:
    file: file:{ip}
  rec2:
    file: file:{ip}
external:
  ports:
    in: [clk, rst]
    inout:
      - name: pad
        fanout:
          - [rec1, ext]
          - [rec2, ext]
        bound: [31, 0]
        slices:
          rec1: [15, 0]
          rec2: [31, 16]
connections:
  ports:
    rec1:
      clk: clk
      rst: rst
    rec2:
      clk: clk
      rst: rst
"""
        )
        des.update_interconnects_from_memory_maps()
        backend = SystemVerilogBackend(desc_comms=False)
        [out] = backend.serialize(backend.represent(des.parent), combine=True)
        # Top-level inout declared once at full 32-bit width.
        assert "inout wire [31:0] pad" in out.content
        # Each component port-maps to its slice of the external inout.
        assert ".ext(pad[15:0])" in out.content
        assert ".ext(pad[31:16])" in out.content

    def test_typed_external_port_overrides_inferred_type(self):
        # Even when the external is wired to an inner port (which would
        # normally drive the type via inference), the explicit declaration on
        # the design wins.
        ip_yaml_path = Path("examples/ir_examples/interconnect/ips/wb_passthrough.yaml")
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
parameters:
  AW: 64
  DW: 64
external:
  ports:
    in:
      - [i_adr, 7, 0]   # narrower than the inner port's AW-1:0
ips:
  wb_pass:
    file: file:{ip_yaml_path}
    parameters:
      AW: AW
      DW: DW
connections:
  ports:
    wb_pass:
      i_adr: i_adr
"""
        )
        i_adr = des.parent.ports.find_by_name_or_error("i_adr")
        assert isinstance(i_adr.type, Bits)
        # 7:0 from the design.yaml override, not AW-1:0 from the inner port.
        assert i_adr.type.dimensions[0].upper == ElaboratableValue(7)
        assert i_adr.type.dimensions[0].lower == ElaboratableValue(0)

    def test_promoted_external_ports_preserve_inferred_type_and_bounds(self, tmp_path):
        """Bare external names inherit the connected child port's complete type."""
        ip_yaml = tmp_path / "typed_leaf.yaml"
        ip_yaml.write_text(
            """
id:
  vendor: test
  library: test
  name: typed_leaf
signals:
  in:
    - {name: typed_req, type: req_t}
    - {name: vector_req, bound: [7, 0]}
"""
        )
        des, _ = DesignDescriptionFrontend().parse_str(
            f"""
external:
  ports:
    in: [typed_req, vector_req]
ips:
  leaf:
    file: file:{ip_yaml}
connections:
  ports:
    leaf:
      typed_req: typed_req
      vector_req: vector_req
"""
        )

        typed_req = des.parent.ports.find_by_name_or_error("typed_req")
        vector_req = des.parent.ports.find_by_name_or_error("vector_req")
        assert isinstance(typed_req.type, Bit)
        assert typed_req.type.name == "req_t"
        assert isinstance(vector_req.type, Bits)
        assert vector_req.type.dimensions == [
            Dimensions(upper=ElaboratableValue(7), lower=ElaboratableValue(0))
        ]


class TestIPCoreDescriptionFrontend:
    @pytest.mark.parametrize("signal", ["matrix", "{name: matrix}"])
    def test_interface_parameters_in_multidimensional_signal(
        self, interface_parameter_data: Path, signal
    ):
        module = IPCoreDescriptionFrontend().parse_str(f"""
            id: {{name: child}}
            parameters: {{DATA_WIDTH: 8, ROWS: 2}}
            interfaces:
              bus:
                type: {{name: matrix_bus}}
                mode: subordinate
                parameters: {{WIDTH: DATA_WIDTH, LANES: ROWS}}
                signals:
                  in:
                    matrix: {signal}
        """)

        port = module.ports.find_by_name_or_error("matrix")
        names = {"DATA_WIDTH": 8, "ROWS": 2}
        assert [
            (simple_eval(d.upper.value, names=names), simple_eval(d.lower.value, names=names))
            for d in port.type.dimensions
        ] == [(1, 0), (7, 0)]
        assert simple_eval(port.type.size.value, names={"DATA_WIDTH": 16, "ROWS": 3}) == 48

    @pytest.mark.parametrize("signal", ["data", "{name: data}"])
    def test_interface_parameters_in_signal_mappings(self, interface_parameter_data: Path, signal):
        module = IPCoreDescriptionFrontend().parse_str(f"""
            id: {{name: child}}
            interfaces:
              bus:
                type: {{name: test_bus}}
                mode: subordinate
                parameters: {{WIDTH: 32}}
                signals:
                  in:
                    data: {signal}
        """)

        assert simple_eval(module.ports.find_by_name_or_error("data").type.size.value) == 32

    def test_multidimensional_signal(self):
        ip = """
        id:
          name: top
          vendor: vendor
          library: libdefault
        signals:
          in:
            - name: in_arr
              bound:
                - [1, 0]
                - [7, 0]
                - [3, 0]
              default: 4
        """

        mod = IPCoreDescriptionFrontend().parse_str(ip)
        in_arr = mod.ports.find_by_name_or_error("in_arr")

        assert isinstance(in_arr.type, LogicArray)
        assert in_arr.type.dimensions == [
            Dimensions(upper=ElaboratableValue(1), lower=ElaboratableValue(0)),
            Dimensions(upper=ElaboratableValue(7), lower=ElaboratableValue(0)),
            Dimensions(upper=ElaboratableValue(3), lower=ElaboratableValue(0)),
        ]
        assert in_arr.default_value == ElaboratableValue("4")

    def test_parse_on_mem_yaml(self):
        ip = Path("examples/ir_examples/interconnect/ips/mem.yaml")
        mod = IPCoreDescriptionFrontend().parse_file(ip)

        assert mod.id.name == "memory_block"

        assert len(mod.parameters) == 2
        assert (width := mod.parameters.find_by_name("WIDTH")) is not None
        assert (depth := mod.parameters.find_by_name("DEPTH")) is not None
        assert width.default_value == ElaboratableValue(32)
        assert depth.default_value == ElaboratableValue(0)

        assert len(mod.ports) == 11
        clk, rst = mod.non_intf_ports()
        assert isinstance(clk.type, Bit) and isinstance(rst.type, Bit)
        assert isinstance(idat := mod.ports.find_by_name("i_dat").type, Bits)
        assert idat.dimensions[0].upper == ElaboratableValue("(WIDTH)-1")

        [intf] = mod.interfaces
        assert intf.mode is InterfaceMode.SUBORDINATE
        assert intf.name == "bus"
        assert len(intf.signals) == 9
        assert all(s is not None for s in intf.signals.values())

    def test_extensions(self):
        des = """
        id:
          name: top
          vendor: vendor
          library: libdefault
        extensions:
            key0: 123
            key1: text
            key2: [1, 2, 3]
            key3:
                subkey1: 123
        """

        mod = IPCoreDescriptionFrontend().parse_str(des)
        exts = list(mod.extensions)

        assert len(exts) == 4
        assert exts[0].name == "key0"
        assert exts[0].data == 123

        assert exts[1].name == "key1"
        assert exts[1].data == "text"

        assert exts[2].name == "key2"
        assert exts[2].data == [1, 2, 3]

        assert exts[3].name == "key3"
        assert exts[3].data == {"subkey1": 123}

    def test_complex_param(self):
        param = ComplexParameter(32, 563)
        assert param_to_ir_param(param) == ElaboratableValue(ComplexParameter(32, 563))

    def test_complex_signal(self):
        ip = """
        id:
          name: top
          vendor: vendor
          library: libdefault
        signals:
          in:
            - name: foo
              bound: [7, 0]
              default: 4
            - ["bar", 7, 0]
        """

        mod = IPCoreDescriptionFrontend().parse_str(ip)

        assert mod.id.name == "top"

        assert len(mod.ports) == 2
        foo = mod.ports.find_by_name_or_error("foo")
        bar = mod.ports.find_by_name_or_error("bar")

        assert foo.direction == PortDirection.IN
        assert bar.direction == PortDirection.IN

        ty = Bits(dimensions=[Dimensions(upper=ElaboratableValue(7))])

        assert foo.type == ty
        assert bar.type == ty

        assert foo.default_value == ElaboratableValue("4")
        assert bar.default_value is None

    def test_bad_intf_clock(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        interfaces:
          foo:
            type:
                name: wishbone
            mode: manager
            clock: asdf
        """

        with pytest.raises(IPCoreDescriptionFrontendException, match="use non-existent clock"):
            IPCoreDescriptionFrontend().parse_str(ip)

    def test_bad_intf_reset(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        interfaces:
          foo:
            type:
                name: wishbone
                vendor: vendor
                library: libdefault
            mode: manager
            reset: asdf
        """

        with pytest.raises(IPCoreDescriptionFrontendException, match="use non-existent reset"):
            IPCoreDescriptionFrontend().parse_str(ip)

    def test_typed_port(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        types:
          some_type:
            members:
              - name: some_bits
                type: [1, 0]
        signals:
          in:
            - {name: foo, type: some_type}
        """

        mod = IPCoreDescriptionFrontend().parse_str(ip)
        foo = mod.ports.find_by_name_or_error("foo")
        some_type = foo.type

        assert isinstance(some_type, BitStruct)
        assert some_type.name == "some_type"
        assert len(some_type.fields) == 1

        fld = some_type.fields[0]
        assert fld.field_name == "some_bits"
        assert isinstance(fld.type, LogicArray)
        assert isinstance(fld.type.item, Bit)
        assert fld.type.dimensions == [
            Dimensions(upper=ElaboratableValue(1), lower=ElaboratableValue(0))
        ]

    def test_undeclared_port_type_is_external_typedef(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        signals:
          in:
            - {name: foo, type: some_type}
            - {name: bar, type: other_type, bound: [7, 0]}
        """

        mod = IPCoreDescriptionFrontend().parse_str(ip)
        foo = mod.ports.find_by_name_or_error("foo")
        bar = mod.ports.find_by_name_or_error("bar")
        assert foo.type.name == "some_type" and foo.type.external
        assert bar.type.name == "other_type" and bar.type.external
        assert bar.type.dimensions[0].upper == ElaboratableValue(7)

    def test_intf_signal_path(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        interfaces:
          foo:
            type:
              name: wishbone
            mode: manager
            signals:
              in:
                ack: {path: wb_resp_port.foo.ack}
        types:
          wb_resp_t:
            members:
              - name: foo
                type:
                  members:
                    - name: ack
                      type: [0, 0]
        signals:
          in:
            - {name: wb_resp_port, type: wb_resp_t}
        """

        mod = IPCoreDescriptionFrontend().parse_str(ip)

        wb_resp_port = mod.ports.find_by_name_or_error("wb_resp_port")
        type_outer = wb_resp_port.type

        assert isinstance(type_outer, BitStruct)
        assert type_outer.name == "wb_resp_t"
        assert len(type_outer.fields) == 1

        fld_outer = type_outer.fields[0]
        assert fld_outer.field_name == "foo"
        type_inner = fld_outer.type

        assert isinstance(type_inner, BitStruct)
        assert type_inner.name is None
        assert len(type_inner.fields) == 1

        fld_inner = type_inner.fields[0]
        assert fld_inner.field_name == "ack"

    def test_bad_intf_signal_path(self):
        ip = """
        id:
          library: libdefault
          vendor: vendor
          name: top
        interfaces:
          foo:
            type:
              name: wishbone
            mode: manager
            signals:
              in:
                ack: {path: wb_resp_port.foo.missing}
        types:
          wb_resp_t:
            members:
              - name: foo
                type:
                  members:
                    - name: ack
                      type: [0, 0]
        signals:
          in:
            - {name: wb_resp_port, type: wb_resp_t}
        """

        with pytest.raises(ValueError, match="is not a member of struct"):
            IPCoreDescriptionFrontend().parse_str(ip)

    def test_parse_vendor_field(self):
        vendor_name = "antmicro"
        YAML = f"""
        name: test_design
        vendor: {vendor_name}

        external:
            ports:
                out:
                    - PORT_OUT
        """

        frontend = YamlFrontend()
        res = frontend.parse_str([YAML]).modules[0]
        assert res.id.vendor == vendor_name

    def test_parse_library_field(self):
        library_name = "default"
        YAML = f"""
        name: test_design
        library: {library_name}

        external:
            ports:
                out:
                    - PORT_OUT
        """

        frontend = YamlFrontend()
        res = frontend.parse_str([YAML]).modules[0]
        assert res.id.library == library_name

    def test_parse_vendor_and_library_field(self):
        vendor_name = "antmicro"
        library_name = "default"
        YAML = f"""
        name: foo
        vendor: {vendor_name}
        library: {library_name}

        external:
            ports:
                out:
                    - PORT_OUT
        """

        frontend = YamlFrontend()
        res = frontend.parse_str([YAML]).modules[0]
        assert res.id.vendor == vendor_name
        assert res.id.library == library_name


class TestInterfaceDescriptionFrontend:
    def test_infer_other_from_manager(self):
        frontend = InterfaceDefinitionDescriptionFrontend()
        m_only = """
        id:
          name: foo
        signals:
          test:
            pattern: test
            modes: {manager: [out, required]}
        """
        m_only = frontend.parse(InterfaceDefinitionDescription.from_yaml(m_only))

        sig = m_only.signals.find_by_name_or_error("test")
        assert InterfaceMode.MANAGER in sig.modes
        assert InterfaceMode.SUBORDINATE in sig.modes
        assert InterfaceMode.UNSPECIFIED in sig.modes
        assert sig.modes[InterfaceMode.MANAGER] == InterfaceSignalConfiguration(
            PortDirection.OUT, True
        )
        assert sig.modes[InterfaceMode.SUBORDINATE] == InterfaceSignalConfiguration(
            PortDirection.IN, True
        )
        assert sig.modes[InterfaceMode.UNSPECIFIED] == InterfaceSignalConfiguration(
            PortDirection.OUT, True
        )

    def test_infer_other_from_subordinate(self):
        frontend = InterfaceDefinitionDescriptionFrontend()
        s_only = """
        id:
          name: foo
        signals:
          test:
            pattern: test
            modes: {subordinate: [in, optional]}
        """
        s_only = frontend.parse(InterfaceDefinitionDescription.from_yaml(s_only))

        sig = s_only.signals.find_by_name_or_error("test")
        assert InterfaceMode.MANAGER in sig.modes
        assert InterfaceMode.SUBORDINATE in sig.modes
        assert InterfaceMode.UNSPECIFIED in sig.modes
        assert sig.modes[InterfaceMode.MANAGER] == InterfaceSignalConfiguration(
            PortDirection.OUT, False
        )
        assert sig.modes[InterfaceMode.SUBORDINATE] == InterfaceSignalConfiguration(
            PortDirection.IN, False
        )
        assert sig.modes[InterfaceMode.UNSPECIFIED] == InterfaceSignalConfiguration(
            PortDirection.OUT, False
        )

    def test_dont_infer_other_from_unspecified(self):
        frontend = InterfaceDefinitionDescriptionFrontend()
        u_only = """
        id:
          name: foo
        signals:
          test:
            pattern: test
            modes: {unspecified: [in, optional]}
        """
        u_only = frontend.parse(InterfaceDefinitionDescription.from_yaml(u_only))

        sig = u_only.signals.find_by_name_or_error("test")
        assert InterfaceMode.MANAGER not in sig.modes
        assert InterfaceMode.SUBORDINATE not in sig.modes
        assert InterfaceMode.UNSPECIFIED in sig.modes
        assert sig.modes[InterfaceMode.UNSPECIFIED] == InterfaceSignalConfiguration(
            PortDirection.IN, False
        )

    def test_parse_wishbone(self):
        old = None
        for resource in get_config().builtin_repo.get_resources(InterfaceDefinitionResource):
            if resource.name == "antmicro.com_topwrap-interfaces_wishbone_0.1":
                old = resource
        assert old is not None
        idef = old.definition

        assert idef.id.name == "wishbone"
        assert len(idef.signals) == 18
        cyc = idef.signals.find_by_name("cyc")
        assert cyc is not None
        ack = idef.signals.find_by_name("ack")
        sel = idef.signals.find_by_name("sel")
        err = idef.signals.find_by_name("err")
        assert cyc.parent is idef
        assert cyc.regexp.search("wb_cyc")

        combs = [
            (cyc, True, PortDirection.OUT),
            (ack, True, PortDirection.IN),
            (sel, True, PortDirection.OUT),
            (err, False, PortDirection.IN),
        ]

        for sig, req, mstdir in combs:
            conf = sig.modes[InterfaceMode.MANAGER]
            assert conf.required == req and conf.direction == mstdir
            conf = sig.modes[InterfaceMode.SUBORDINATE]
            assert conf.required == req and conf.direction == mstdir.reverse()


class TestCombinedYamlFrontend:
    def test_combined(self):
        unrelated_ip = Path("examples/ir_examples/simple/ips/lfsr_gen.yaml")
        related_ip = Path("examples/ir_examples/interconnect/ips/mem.yaml")
        des = Path("examples/ir_examples/interconnect/design.yaml")

        mods = YamlFrontend().parse_files([unrelated_ip, des, related_ip]).modules
        assert len(mods) == 3

    def test_existing_name_conflict(self):
        existing_mod = Module(id=Identifier(name="memory_block"))
        front = YamlFrontend(modules=[existing_mod])

        path_to_yaml = Path("examples/ir_examples/interconnect/ips/mem.yaml")

        out = front.parse_files([path_to_yaml])
        assert len(out.modules) == 1
        assert out.modules[0].id.name == "memory_block"


class TestDesignPositionsFrontend:
    def test_positions(self):
        src = """
modules:
- id:
    library: libdefault
    name: foo
    vendor: vendor
    version: '0.1'
  components:
  - name: comp1
    position: [123.0, 456.0]
  - name: comp2
    position: [21.0, 54.0]
  inverters:
  - position: [22.0, 33.0]
    source: inp
    target: [comp1, outp]
- id:
    library: libdefault
    name: bar
    vendor: vendor
    version: '0.1'
  clock_domains:
  - name: default
    position: [9.0, 3.0]
  constants:
  - name: '0'
    position: [5.0, 4.0]
  externals:
  - name: a
    position: [1.0, 2.0]
  identifier: [-1.0, -1.0]
  interconnects:
  - name: intercon1
    position: [10.0, 7.0]
  reset_domains:
  - name: default
    position: [9.0, 5.0]
"""

        frontend = DesignPositionsFrontend()
        pos = frontend.parse_str(src)

        assert pos == {
            Identifier("foo"): Positions(
                components={"comp1": (123, 456), "comp2": (21, 54)},
                inverters={((None, "inp"), ("comp1", "outp")): (22, 33)},
            ),
            Identifier("bar"): Positions(
                externals={"a": (1, 2)},
                constants={"0": (5, 4)},
                clock_domains={"default": (9, 3)},
                reset_domains={"default": (9, 5)},
                interconnects={"intercon1": (10, 7)},
                identifier=(-1, -1),
            ),
        }
