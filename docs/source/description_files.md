# Creating a design

This chapter explains how to create a design in Topwrap, including a detailed overview of how Topwrap design files are structured.

## Design description

To create a complete and fully synthesizable design, a design file is needed. It is used for:

* specifying IP cores and their parameters
* specifying interconnects
* describing hierarchies for the project
* connecting the IPs and hierarchies
* defining design interfaces and ports

You can see example design files in the `examples` directory. The structure of the design file is shown below:

```yaml
name: {design_name} # optional name of the toplevel

ips:
  # specify relations between IPs instance names in the
  # design yaml and IP cores description YAMLs
  {ip1_instance_name}:
    # exactly one of `file`, `core` or `generate` identifies the IP core description
    file: {resource_path} # see "Resource path syntax" section for more information
    core: {vlnv}          # a module from a registered library, see "Libraries"
    generate:             # a module built by a plugin, see below
      provider: {provider_name}
      options: {provider_specific_options}
    parameters:  # specify IP parameter values to be overridden
      {parameters_name} : {parameters_value}
      ...
    clocks:
      {module_clock_name}: {domain_name}
    resets:
      {module_reset_name}: {domain_name}
  ...

connections:
  ports:
    # specify the incoming ports connections of an IP named `ip1_name`
    {ip1_name}:
      {port1_name} : [{ip2_name}, {port2_name}]
      # connections between modules can be (bit-wise) inverted
      {port3_name} : ~[{ip2_name}, {port4_name}]
      ...
    # specify the incoming ports connections of a hierarchy named `hier_name`
    {hier_name}:
      {port1_name} : [{ip_name}, {port2_name}]
      ...
    # specify the external port connections
    {ip_instance_name}:
      {port_name} : ext_port_name
      # connections to external ports can be (bit-wise) inverted
      {other_port_name} : ~other_ext_port_name
    ...

  interfaces:
    # specify the incoming interface connections of the `ip1_name` IP
    {ip1_name}:
      {interface1_name} : [{ip2_name}, {interface2_name}]
      ...
    # specify the incoming interface connections of the `hier_name` hierarchy
    {hier_name}:
      {interface1_name} : [{ip_name}, {interface2_name}]
      ...
    # specify the external interface connections
    {ip_instance_name}:
      {interface_name} : ext_interface_name
    ...

interconnects:
  # see the "Interconnect generation" page for a detailed description of the format
  ...

clock_domains:
  default:
    signal: [{ip_name}, {port_name}]
  {other_domain_name}:
    signal: [{ip_name}, {port_name}]
  {another_domain_name}:
    signal: {external_port_name}
  ...

reset_domains:
  default:
    signal: [{ip_name}, {port_name}]
    polarity: active high
  {other_domain_name}:
    signal: [{ip_name}, {port_name}]
    polarity: active low
  {another_domain_name}:
    signal: {external_port_name}
    polarity: active low
    synchronous_to: default
  ...

external: # specify the names of external ports and interfaces of the top module
  ports:
    out:
      - name: {ext_port_name}
        bound: [[dim0_high, dim1_low], ..., [dimN_high, dimN, low]]
    inout:
      - [{ip_name/hierarchy_name, port_name}]
  interfaces:
    in:
      - {ext_interface_name}
    # note that `inout:` is invalid in the interfaces section

hierarchies:
   # see "Hierarchies" below for a detailed description of the format
      ...

memory_maps:
  {memory_map_name}: # this name is referenced in an interconnect
    {instance_name}: # component instance reference
      {interface_name1}: # interface of component
        address: {address1}
        {additional_parameter_name}: {value_accepted_by_an_interconnect_implementation} # additional parameters for specific interconnects can be specified
        ...
      {interface_name2}:
        address: {address2}
        size: {size2} # a default size can be overwritten
    ...
    {instance_name}: # when an instance has only one interface, it is not required to specify the interface name
      address: {address1}

config: # override global configuration settings (optional)
  force_interface_compliance: {true/false}
  repositories:
    {repo_name}: {repo_source}

positions: path/to/positions.yaml

extensions: # plugin-specific settings
    {plugin_setting_scope}: ...
```

`inout` ports are handled differently than the `in` and `out` ports. When an IP has an inout port or when a hierarchy has an inout port specified in its `external.ports.inout` section, it must be included in the `external.ports.inout` section of the parent design. It is required to specify the name of the IP/hierarchy and the port name that contains it. The name of the external port is identical to the one in the IP core. In case of duplicate names, a suffix `$n` is added (where `n` is a natural number) to the name of the second and subsequent duplicate names. `inout` ports cannot be connected to each other.

The design description YAML format allows for creating hierarchical designs. In order to create a hierarchy, add its name as a key in the `hierarchies` section and describe the hierarchy design "recursively" by using the same keys and values (`ports`, `parameters` etc.) as in the top-level design (see above). Hierarchies can be nested recursively, which means that you can create a hierarchy inside another one.

An IP can also be generated during the build by a [plugin](./developers_guide/plugins.md) providing an IP generator named `provider`, e.g. the Omnibus interconnect generator.
The meaning of `options` is defined by the provider; paths in them are relative to the design file.
Using a provider that no loaded plugin offers is an error.

Note that IPs and hierarchies names cannot be duplicated on the same hierarchy level, as each entry in `hierarchies` is treated as equal with entries in `ips`.

Additionally, designs can contain clock and reset domains.
These domains allow for automatic wiring of clock and reset inputs of IP cores, and performing sanity checks for interface connections.
Domains reference a port that acts as the source. This may be either a module port (for example from a PLL instance), or an external port.

Additionally, reset domains contain information about the reset signal's polarity and whether it's synchronous to some domain or asynchronous.
The polarity may be either `active low` or `active high`.
The synchronicity is specified via the `synchronous_to` key, which can be `null`/omitted if asynchronous, or otherwise specifies the name of a clock domain.

When instantiating IP cores, their clocks and resets can be assigned to domains via the `clocks` and `resets` keys.
If a domain is not assigned explicitly, the clock/reset signal is implicitly assigned to the corresponding `default` domain.

For reset connections, Topwrap will automatically invert connections between resets of different polarities.
For resets that don't have the same synchronicity, an error is raised describing the problem.

The `config` option allows the design to override [configuration settings](./config.md#available-config-options) using the same syntax as in the configuration files.
This includes the list of repositories to load.
Topwrap pre-parses the design document before fetching repositories, so the settings placed are picked up before the design is evaluated.

The optional `positions` property allows specifying a path to the positions YAML file for this design (see below).
The specified path, if relative, will be checked both in the directory Topwrap was launched from, and in the directory the design YAML is in.
If the positions YAML file is present, it will automatically be loaded alongside the design YAML file.

The `extensions` property allows the design to optionally configure settings for any [plugins](./plugins.md) that are loaded.
These settings are scoped by a label `{plugin_setting_scope}`.
Every plugin supports zero or more of these setting-scopes.
How these settings are intrepreted depends on the plugin and should be specified as part of the plugin's own documentation.
For example, an _imaginary_ plugin that checks the spelling of port names could possibly require these settings:

```yaml
extensions:
  spelling:
    dictionary: "./path/to/dict.txt"
```

Here, `spelling` is the setting-scope and the key-value pair `{ dictionary: ... }` is the setting-scope's value.

### Conditional compilation and generated structure

The keys below describe designs whose interface or contents depend on preprocessor macros, and instance arrays generated with `genvar` loops.
Conditions are macro names: `NAME` produces `` `ifdef NAME`` and `!NAME` produces `` `ifndef NAME``.

#### Conditional ports

Ports in `external.ports` accept the same [signal formats](#signals) as IP core descriptions, including `bound`, `type`, `condition` and `condition_path`:

```yaml
external:
  ports:
    in:
      - clk
      - {name: data_in, bound: [W-1, 0]}
      - {name: dbg_in, condition: DEBUG_EN}
    out:
      - {name: data_out, bound: [W-1, 0]}
```

Conditional ports are grouped after the unconditional ones, and the separating comma is placed inside the `` `ifdef`` so the port list stays valid whether or not the macro is defined.
Connections to an instance port that is itself conditional in the IP core description are wrapped in the same condition.

An IP core description can also group conditional ports under a `conditionals` section, keyed by macro:

```yaml
conditionals:
  TRACE_EN:
    out:
      - trace
```

An inout port can be wired to several component ports, optionally connecting each component to a slice of it:

```yaml
external:
  ports:
    inout:
      - [pad_ctrl, pad]                # one component port, same name
      - name: bus
        bound: [3, 0]
        fanout: [[left, bus], [right, bus]]
        slices: {left: [1, 0], right: [3, 2]}
```

#### Condition paths

`condition_path` describes a declaration nested in one or more preprocessor conditionals, from the outermost inwards.
Each entry is one conditional: the complete list of its branches, and the index of the branch the declaration is in.

```yaml
# `ifdef A
#   `ifndef B ... `elsif C <port> `else ... `endif
# `endif
condition_path:
  - branches: [{kind: ifdef, expression: A}]
    selected: 0
  - branches:
      - {kind: ifndef, expression: B}
      - {kind: elsif, expression: C}
      - {kind: else}
    selected: 1
```

The first branch must be `ifdef` or `ifndef`, the following ones `elsif`, and an `else` branch, if present, must be last.

#### Conditional instances

```yaml
ips:
  dbg:
    file: ips/leaf.yaml
    ifdef_instance: DEBUG_EN           # wrap the whole instance in `ifdef DEBUG_EN
  alt:
    file: ips/leaf.yaml
    conditional_variants:              # `ifdef FAST_EN leaf_fast alt (...) `else leaf alt (...) `endif
      - {condition: FAST_EN, module: leaf_fast, ports: [clk, data, result]}
      - {default: true, module: leaf, ports: [clk, data, result]}
```

Each variant of `conditional_variants` names the module it instantiates and the ports (and optionally `parameters`) that module has; only those connections are emitted in its branch.
The variant marked `default: true` becomes the `` `else`` branch and must be last.

#### Instance arrays

`generate_array` instantiates a module in a `genvar` loop:

```yaml
ips:
  lanes:
    file: ips/leaf.yaml
    generate_array:
      generate_name: lane              # name of the generate block
      size: 4                          # loop bound: an integer or a parameter
      index_var: i                     # genvar name (default: c)
      module: leaf
      instance_name: u_leaf
      parameters: {WIDTH: 8}
connections:
  ports:
    lanes:
      clk: clk
      data: "(8)'(i)"                  # expressions may use the loop index
```

Instead of `module`, the loop body can select a module per iteration with `case` or `if`.
A block is `{name, instance}`, where `name` names the `begin` block and `instance` has `module`, `name`, `parameters` and, optionally, the `ports` that module has (only those connections are emitted).

```yaml
    generate_array:
      generate_name: g
      size: 2
      index_var: i
      case:
        condition: i
        cases:
          0: {name: c0, instance: {module: leaf, name: u0}}
          1: {name: c1, instance: {module: leaf_fast, name: u1}}
```

`if` takes a list of branches, each with a `block` and one of `condition` (first branch), `elseif` or `else: true` (last branch):

```yaml
      if:
        - {condition: "i == 0", block: {name: first, instance: {module: leaf, name: u_first}}}
        - {else: true, block: {name: rest, instance: {module: leaf_fast, name: u_rest}}}
```

#### Additional module content

The following top-level keys add content to the generated module:

 - `parameters` - module parameters (`` #(parameter ...)``).
 - `localparams` - local parameters. A local parameter used in a port width is declared in the module header, otherwise in the body.
 - `conditional_parameters` - parameters declared only under a condition: a list of `{condition, parameters}`.
 - `header_parameter_macros` - verbatim entries placed at the start of the parameter list, such as a macro expanding to parameter declarations.
 - `imports` - packages imported in the module header (`import pkg::*;`).
 - `conditional_imports` - a list of `{condition, packages}` imported only under a condition.
 - `nets` - intermediate nets: `{name, source: [instance, port], fanout: [[instance, port], ...]}`. The net's type is taken from the source port unless `bound` is given; `condition` or `condition_path` guards the declaration, and `primitive` overrides the net kind (e.g. `wire`).
 - `conditional_assigns` - `assign` statements: a list of `{lhs, rhs, condition}`.
 - `connection_conditions` - per-instance, per-port conditions for connections: `{instance: {port: condition}}`.
 - `module_includes` - `` `include`` directives emitted before `endmodule`: a list of `{condition, includes}`.
 - `prologue`, `epilogue` - verbatim text emitted before `module` and after `endmodule`.
 - `name_is_expression` - emit the module `name` verbatim, so it may be a macro such as `` `MOD_NAME``.

An IP instance may also set `parameter_macro` (`{name, arguments, condition}`), a macro that supplies its whole parameter list, and `module_name_expression`, emitted verbatim as the instantiated module's name.

### Hierarchies

Hierarchies allow for creating designs with subgraphs in them. The subgraphs can contain multiple IP cores and other subgraphs, allowing for the creation of nested designs in Topwrap.

### Format

Hierarchies are specified in the [design description](#design-description). The `hierarchies` key must be a direct descendant of the `design` key.

The format is as follows:

```yaml
hierarchies:
  {hierarchy_name_1}:
     # Design description, see above
     ...
```

A more complex example of a hierarchy can be found in the [examples/hierarchy](https://github.com/antmicro/topwrap/tree/main/examples/hierarchy) directory.

## IP description files

The primary purpose of the IP core YAML is to provide the tool with essential metadata and structural information about a specific IP core to facilitate automated SoC assembly.
It contains information about signals, clock domains, parameterization and interfaces.
Interfaces are defined as a list of signals and parameters such as `mode` and `type`.

Such a file can be handwritten, or generated from an existing [design description](#design-description) using the `topwrap extract` command, which describes the design's top module as a reusable IP core:

```bash
topwrap extract --design design.yaml
```

See the [Constant example](examples.md#constant) for a runnable usage of this command.

:::{warning}
`topwrap extract` only captures the top module's external signals, interfaces, clocks, resets and parameters - it does not preserve internal hierarchy.
If the design's top module is itself composed of sub-instances (via `hierarchies`/`ips`), that internal composition (instances, sub-hierarchies, internal connections) is not included in the generated IP description; the design is reduced to a single black-box IP core described only by what's externally visible.
If you need to preserve the internal structure, use the [design description](#design-description) format instead (the output of `topwrap build`), which does capture instances and connections.
:::

The example below presents an example IP YAML core description file.

```yaml
id:
  library: libdefault
  name: axi4_to_ahb
  vendor: vendor

parameters:
  RESET_ADDRESS: 32'h80000000

signals:
  in:
    - sys_clk
    - sys_rst
    - name: core_id
      bound: [3, 0]
      default: 0
    - name: wb_req
      type: wb_req_t
  out:
    - core_halted
    - name: wb_resp
      type: wb_resp_t

interfaces:
  ifu_axi:
    type:
      name: AXI4
      vendor: vendor
      library: libdefault
    mode: manager
    # the size field in manager mode is unused by topwrap
    parameters:
      DATA_WIDTH: 64
      ID_WIDTH: 2
    signals:
      out:
        bready: ifu_bready
        awaddr: ifu_awaddr
        # ... remainder of AXI signals ...
      in:
        awready: ifu_awready
        rdata: ifu_rdata
        # ... remainder of AXI signals ...
  iface1_wb:
    type: wishbone
    mode: subordinate
    parameters:
      DATA_WIDTH: 32
    size: 0xFFFF # the size field in subordinate mode is optional
    signals:
      # wishbone signals
      addr:
        path: wb_req.addr

types:
  wb_req_t:
    members:
      - name: cyc
        type: [0, 0]
      - name: addr
        type: ...
      ...
  wb_resp_t:
    members:
      ...
existing_iface_definitions:
- library: libdefault
  name: AXI4Lite
  vendor: vendor
  version: '0.1'

extensions: ...
```

### File format explanation

- `id` \- identification of the Core. An instance of [Identifier IR class](/developers_guide/internal_representation.md#internal-representation)
  - `library` \- by default `libdefault`
  - `vendor` \- by default `vendor`
  - `name` \- same as the name in the HDL file
- `parameters` \- a dictionary with IP core parameters
- `signals` \- contains the names of signals used in the module ports
  - `out` \- a list of signals that are in the output direction
  - `in` \- a list of signals that are in the input direction
  - `inout` \- a list of signals that can be both input and output, similar to an `inout` port in Verilog
- `interfaces` \- a list of interfaces
  - `type` \- the [ID](/developers_guide/internal_representation.md#internal-representation) of the interface definition that is used for that interface. See the [Interface Definition YAML](#interface-definition-files).
  - `mode` \- `manager`, `subordinate` or `unspecified`. When generating ports, the mode is used to determine the direction of the port. `unspecified` behaves the same as `manager`. When doing inference, all newly created interfaces have their `type` set to `unspecified`.
  - `size` \- the optional field that is only used when `mode` is `subordinate`, it is used when there is an instance of this module specified in `address_maps` in the design YAML.
  - `signals` \- a list of signals mapped to ports. Signals from the interface definition need to be mapped to ports in the HDL module.
  - `clock` \- (optional) name of the clock input this interface is synchronous to.
  - `reset` \- (optional) name of the reset input for this interface.
  - `parameters` \- (optional) values for parameters (described in [Interface Definition YAML](#interface-definition-files)) for this interface instance
- `types` \- structure type definitions used by signals (described below in more detail)
  - `members` \- member fields of a struct type.
- `existing_iface_definitions` \- a list of interface definitions that exist in parsed HDL code in form of [ID](/developers_guide/internal_representation.md#internal-representation)s.
- `extensions` \- plugin specific settings, has the same meaning as the `extensions`-property in [design files](#design-description).

Interfaces can also specify which clock and reset input of the IP core they use.
This is done via the optional `clock` and `reset` keys, which specify the name of the input (see below).

When connecting interfaces that have clock inputs assigned on both sides of the connection, Topwrap will automatically perform sanity checks, and report errors for connections between interfaces that belong to different clock domains.

### Signals

Each signal (for both port and interface definitions) can be specified in one of two formats.

#### New signal format

The signal is defined by a YAML object, with the following properties:

 - `name` (optional) - the name of the signal.
 - `bound` (optional) - the bounds of the signal. The signal can be multidimensional.
 - `slice` (optional) - the bounds of the slice bit range (only applicable to interface definitions).
 - `default` (optional) - default value to assign to this port if nothing is connected to it, applicable only to input ports.
 - `type` (optional) - the name of the type used for this signal. A name defined in the `types` section refers to that type; any other name is treated as a typedef from an imported SystemVerilog package and is emitted verbatim without a definition
 - `path` (optional) - the path to a field to use as the source for this signal
 - `condition` (optional) - a preprocessor macro; the port is declared only when it is defined (`` `ifdef``). Prefix the name with `!` for `` `ifndef``.
 - `condition_path` (optional) - the exact chain of preprocessor branches the declaration sits in, for ports nested in several conditionals or declared in an `` `elsif`` / `` `else`` branch. It supersedes `condition`. See [Condition paths](#condition-paths).
 - `condition_paths` (optional) - a list of condition paths, for a port declared in more than one branch (e.g. in both the `` `ifdef`` and the `` `elsif`` arm). Each path is rendered as its own guarded declaration. It supersedes `condition_path`.

A signal must have either a `name` or a `path` specified, but not both at once.

Additionally, `path` may only be specified for interface signals.
For example, a path of `some_port.some_field` describes a signal that uses a subfield of a port.
Paths can also describe slices, e.g. `some_port[31:0]` is equivalent to specifying a `name` of `some_port` and a `slice` of `[31, 0]`.
Paths can use any combination of slicing and field selection operations, e.g. `some_port[3].some_field[1].some_other_field[31:0]`.

A signal may specify `bound`, `type`, both, or neither (for a single bit port).
With both, `type` names an imported typedef and `bound` gives its packed dimensions, e.g. `{name: req, type: req_t, bound: [3, 0]}` becomes `req_t [3:0] req`.

Example port definitions using this format:

```yaml
signals:
    in:
        - name: foo
          bound: [31, 0]
          default: 32'hDEADBEEF
        - name: bar
          type: some_struct_t
```

Example interface signal definitions using this format:

```yaml
interfaces:
    foo:
        type: AXIStream
        mode: subordinate
        signals:
            in:
                BAR:
                    name: bar
                    slice: [47, 16]
                ...
                BAZ:
                    name: BAZ
                QUX:
                    path: some_struct_port.qux
```

#### Old signal format

The signal is defined by either:

 - just a name (implied one-bit signal):

   ```yaml
   signals:
       in:
           - foo
   ```

 - an array consisting of the name and the bounds of the bit range:

   ```yaml
   signals:
       in:
           - [foo, 31, 0]
   ```

 - an array consisting of the name, the bounds of the bit range, and the bounds of the slice bit range (only applicable to interface definitions):

   ```yaml
   signals:
       in:
           TDATA: [foo, 63, 0, 47, 16]
   ```

As an example, this is the description of ports in the `Clock Crossing` IP:

```yaml
# file: clock_crossing.yaml
name: cdc_flag
signals:
    in:
        - clkA
        - A
        - clkB
    out:
        - B
```

#### Types

IP core YAML files may additionally describe types used by the module's ports in a dedicated section.
This is primarily intended to support modules using structure ports.

Each named type is defined in the `types` section:

```yaml

types:
  my_struct_type_t:
    ...
  my_other_type_t:
    ...
```

Each type is either:

 - a two element array describing a bit vector (incl. single bits), e.g. `[31, 0]` or `[0, 0]`
 - an object with a `members` describing a struct, described below

The members of a struct are defined in an array of field objects, each of which consists of the following properties:

 - `name` - the name of the field
 - `type` - the type definition for the field

Example struct definition describing AXI output signals:

```yaml

types:
  my_axi_req_t:
    members:
      - name: aw_valid
        type: [0, 0]
      - name: aw
        type:
          members:
            - name: addr
              type: [31, 0]
            ...
      ...
```

### Differences between the IP and design formats

The following information is present in the design format, but not in the IP format:

  - `ips`, `hierarchies`, `connections` and `interconnects` and `memory_maps`
  - `config`
  - `positions`

The following information is present in the IP format, but not in the design format:

  - `parameters`
  - `types`

The mapping between other sections is as follows:

  - `external/ports` corresponds to `signals`
  - `external/interfaes` corresponds to `interfaces`
  - `clock_domains`/`reset_domains` corresponds to `clocks`/`resets`
  - VLNV fields (`vendor`, `library`, `name`, `versions`) are packaged into `id`

Note that in the IP format, the name of the clock/reset signal is specified inside the `clocks` field and not as a separate port. The same applies to reset specification.

### Interface definitions

The purpose of the interface YAML file is to store information about interface definitions. These definitions are used for inferring ports to interface instances. It contains the id of the interface, which is used to reference the definition from the IP core YAML file.
The YAML file separates `signals` into those that are required for a list of ports to be interpreted as this interface and optional signals that, if present, are inferred into a single interface instance.

Regular expressions are used to find ports in the HDL module that correspond to the signals in the interface definition.

```yaml
id
  library: libdefault
  name: wishbone
  vendor: vendor
signals:
    required:
        out:
            cyc: cyc
            stb: stb
        in:
            ack: ack
    optional:
        out:
            dat_w: dat_(w|mosi)|mosi
            adr: adr
            tgd_w: tgd_w
            lock: lock
            sel: sel
            tga: tga
            tgc: tgc
            we: we
            cti: cti
            bte: bte
        in:
            dat_r: dat_(r|miso)|miso
            tgd_r: tgd_r
            stall: stall
            err: err
            rty: rty
```
File format explanation:

- `id` \- identification of the interface. An instance of [Identifier IR class](developers_guide/internal_representation.html#topwrap.model.misc.Identifier)
  - `library` \- by default `libdefault`
  - `vendor` \- by default `vendor`
  - `name` \- same as the name in the HDL file
- `signals` \- contains the names of signals with regular expressions that are used in the ports of Modules.
  - `required` \- contains signals that must be present in the list of ports in the module
  - `optional` \- contains signals that are connected to the interface instance when present in the list of ports in the module
    - `out` \- a list of signals that are in the output direction
    - `in` \- a list of signals that are in the input direction
    - `inout` \- a list of signals that can be both the input and the output, similar to an `inout` port in Verilog

Interfaces can also specify which clock and reset input of the IP core they use.
This is done via the optional `clock` and `reset` keys, which specify the name of the input (see below).

When connecting interfaces that have clock inputs assigned on both sides of the connection, Topwrap will automatically perform sanity checks, and report errors for connections between interfaces that belong to different clock domains.

### Parameterization

Port widths don't have to be hardcoded, as parameters can describe an IP core in a generic way, and values specified in IP core YAMLs can be overridden in a design description file (see [Design description](description_files.md#design-description)).

```yaml
parameters:
    DATA_WIDTH: 8
    KEEP_WIDTH: (DATA_WIDTH+7)/8
    ID_WIDTH: 8
    DEST_WIDTH: 8
    USER_WIDTH: 1

interfaces:
    s_axis:
        type: AXI4Stream
        mode: subordinate
        parameters:
          TID_WIDTH: ID_WIDTH
          TDATA_WIDTH: DATA_WIDTH
          TDEST_WIDTH: DEST_WIDTH
          TUSER_WIDTH: USER_WIDTH
        signals:
            in:
                TDATA: s_axis_tdata
                TKEEP: s_axis_tkeep
                ...
                TID: s_axis_tid
                TDEST: s_axis_tdest
                TUSER: s_axis_tuser
signals:
  out:
    - name: other_dat_out
      bound: [DATA_WIDTH-1, 0]
      default: 0
```

The parameter values can be integers or math expressions.

### Clock and reset inputs

IPs can define clock and reset inputs, which allow for automatic connections to clock/reset domains within a design.
Each clock/reset specifies a port that is used for it.
Additionally, reset inputs specify polarity and synchronicity similarly to reset domains in the design description.

Example clock and reset definition:

```yaml
# Two independent clocks
clocks:
  some_clock:
    signal: some_clock_port
  some_other_clock:
    signal: some_other_clock_port

# Two resets, one synchronous, one asynchronous
resets:
  some_reset:
    signal: some_reset_port
    polarity: active high
    synchronous_to: some_other_clock
  some_other_reset:
    signal: some_other_reset_port
    polarity: active low
    synchronous_to: null
```

In both cases, the `signal` key defines which of the module's ports belongs to this clock/reset.
The `polarity` and `synchronous_to` keys are the same as the ones in the design description, with one difference: in IP cores `synchronous_to` references a clock input, not a clock domain.

## Interface definition files

The purpose of the interface definition YAML file is to store information about an interface: it's signals and their directions, whether they're optional, default values, etc.
The signals also contain regex patterns used for matching them up to module ports during interface inference.

Example of a (simplified) definition of the Wishbone interface:

```yaml

id:
  name: wishbone
  library: libdefault
  vendor: vendor

parameters:
  GRANULARITY: 8
  ADDR_WIDTH: 32
  DATA_WIDTH: 64
  TGA_WIDTH: 32
  TGD_WIDTH: 32
  TGC_WIDTH: 32

signals:
  adr:
    pattern: adr
    modes: {manager: [out, required]}
    bound: ['ADDR_WIDTH-1', '$clog2(DATA_WIDTH/GRANULARITY)']
  dat_w:
    pattern: mosi|dat_(w|mosi)
    modes: {manager: [out, required]}
    bound: ['DATA_WIDTH-1', '0']
  dat_r:
    pattern: miso|dat_(r|miso)
    modes: {manager: [in, required]}
    bound: ['DATA_WIDTH-1', '0']
  sel:
    pattern: sel
    modes: {manager: [out, required]}
    bound: ['DATA_WIDTH/8-1', '0']
  cyc:
    pattern: cyc
    modes: {manager: [out, required]}
  stb:
    pattern: stb
    modes: {manager: [out, required]}
  we:
    pattern: we
    modes: {manager: [out, required]}
  ack:
    pattern: ack
    modes: {manager: [in, required]}
  err:
    pattern: err
    modes: {manager: [in, optional]}
  rty:
    pattern: rty
    modes: {manager: [in, optional]}
  stall:
    pattern: stall
    modes: {manager: [in, optional]}
  lock:
    pattern: lock
    modes: {manager: [out, optional]}

  ...
```

File format explanation:

- `id` - identifier of the interface
- `parameters` - dictionary of parameter names and their default values. Those can be used to allow Interfaces to have e.g. adjustable size data signals
- `signals` - dictionary of signals that this interface is comprised of; each item's key is the signal name, and the value is an object with the following keys:
  - `pattern` - the regex pattern used for matching signals to ports during interface inference
  - `manager` - (optional) the signal direction and whether it's optional or required in the manager mode of the interface
  - `subordinate` - (optional) the signal direction and whether it's optional or required in the subordinate mode of the interface
  - `unspecified` - (optional) the signal direction and whether it's optional or required in the unspecified mode of the interface
  - `default` - (optional) the value assigned to the signal if the other side does not contain the signal
  - `bound` - (optional) bounds of the signal (can be parameterized)

For each mode specification, the first value is one of `in`, `out` or `inout`, and the second value is one of `required`, `optional`.

At least one of `manager`, `subordinate` or `unspecified` must be specified for each signal.

If only one of `manager` or `subordinate` is specified, the other is inferred as having an opposite direction and the same optionality.
Explicitly specifying both `manager` and `subordinate` allows for specifying the same direction and/or different optionality.
If not defined, `unspecified` is inferred to be the same as `manager`.

### Interface compliance

During the [build process](getting_started.md#building-designs-with-topwrap), an optional verification of whether the interface instances used in IP cores are compliant with their respective descriptions can be enabled. The verification consists of checking in the instance if:

- all signals designated as required in the description are included.
- no additional signals beyond those defined in the description are included.

This feature is controlled by the `--iface-compliance` CLI flag or the `force_interface_compliance` key in the [configuration file](config.md#available-config-options) and is turned off by default.


## Resource path syntax

Fields specified in the YAML file as a "resource path" support extended functionality and have their own specific syntax.

This field type is used for example in the [Design Description](#design-description) for specifying an IP Core description location:

```yaml
ips:
  ip_inst_name:
    file: {resource path}
...
```

A value with no scheme is a filesystem path, resolved relative to the YAML file it appears in:

```yaml
ips:
  ip_inst_name:
    file: ./my_directory/core.yaml
```

To reach anything else, prefix the value with a scheme:

```
SCHEME[ARG1|ARG2...]:SCHEME_PATH
```

- `SCHEME` is the scheme of this path (e.g. `get` for remote resources)
- `ARGS` are `|`-separated positional arguments for the specific scheme (e.g. the user repo name for the `repo` scheme)
  - If there are no arguments to supply you can omit the square brackets entirely
- `SCHEME_PATH` is the path to the resource interpreted by the specific scheme (e.g. the URL for the `get` scheme)

### Available schemes

- `file`
  - `SCHEME_ARGS`: None
  - `SCHEME_PATH`: A filesystem path relative from the currently edited YAML file to the resource
  - :::{deprecated} 1.0.0
    Write the path directly, without the `file:` prefix.
    :::
- `repo`
  - `SCHEME_ARGS`: Repository name
  - `SCHEME_PATH`: A name of resource
  - :::{deprecated} 1.0.0
    The user repository mechanism is being removed. Register the sources as a [library](libraries.md) and reference them with `core:` instead.
    :::
- `get`
  - `SCHEME_ARGS`: None
  - `SCHEME_PATH`: The URL address of the remote resource. Only `http(s)://` URLs are currently supported.
- `git`
  - `SCHEME_ARGS`:
    1. An optional git ref (branch, tag, or commit SHA) to check out. If omitted, the repository's default branch is used.
    2. An optional subdirectory inside the repository to use as the resolved path.
  - `SCHEME_PATH`: The URL of a git repository to clone.


:::{warning}
If a repository was injected to the config with the `--repo` CLI option, the name of such repository will be the name of the directory containing it.
:::

### Examples


```
./my_directory/file.txt
```

A path to the file on the filesystem, relative to the YAML file it is written in.

```
repo[my_repo]:res.txt
```

This loads the `res.txt` file inside the `my_repo` loaded user repository.

```
get:https://raw.githubusercontent.com/antmicro/topwrap/refs/heads/main/pyproject.toml
```

This loads the remote resource.
When necessary, it's automatically downloaded into a temporary directory.

```
git[main]:https://github.com/antmicro/topwrap.git
```

This clones the `main` branch of the given git repository into a persistent cache directory and uses it as the resource location. Omitting the `[main]` argument checks out the repository's default branch instead. A commit SHA can be used in place of a branch or tag name.

```
git[main|topwrap/builtin]:https://github.com/antmicro/topwrap.git
```

This clones the `main` branch as above, but resolves to the `topwrap/builtin` subdirectory of the repository instead of its root.

Cloned repositories are cached persistently between runs. To remove all locally cached clones, run:

```
topwrap clean-cache --target git
```

Omitting `--target` removes every cache topwrap maintains.

## Positions YAML

Positions YAML files are auxiliary files that save the positions of elements set in the GUI when saving the design to the YAML format.
These files are not meant to be edited or inspected by hand, and ought to be treated as ephemeral.

The structure of the positions file is shown below:

```yaml
modules:
- id:
    vendor: vendor
    library: libdefault
    name: my_module
    version: 0.1
  identifier: [-1000.0, -1000.0]
  components:
  - name: foo
    position: [-100.0, 200.0]
  - ...
  externals:
  - name: clk
    position: [-200.0, 200.0]
  - ...
  constants:
  - name: 32
    position: [-200.0, 200.0]
  - ...
  clock_domains:
  - ...
  reset_domains:
  - ...
  interconnects:
  - ...
  inverters:
  - source: clk
    target: [foo, clk]
    position: [-150.0, 200.0]
  - ...
```

### File format explanation

 - `modules` - list of objects describing positions of elements within modules
   - `id` - the identifier of the module this description is for
   - `identifier` - the position of the identifier node
   - `components` - list of objects describing positions of components
     - `name` - the name of the component
	 - `position` the component's position
   - `externals` - list of objects describing positions of external I/O nodes
     - entries use the same format as `components`
   - `constants` - list of objects describing positions of constant value nodes
     - entries use the same format as `components`
   - `clock_domains` - list of objects describing positions of clock domain nodes
     - entries use the same format as `components`
   - `reset_domains` - list of objects describing positions of reset domain nodes
     - entries use the same format as `components`
   - `interconnects` - list of objects describing positions of interconnect nodes
     - entries use the same format as `components`
   - `inverters` - list of objects describing positions of inverter nodes
     - `source` - the source signal of the connection with an inverter
	 - `target` - the target signal of the connection with an inverter
	 - `position` - the inverter's position
