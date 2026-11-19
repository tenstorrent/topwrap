from typing import Optional

import marshmallow_dataclass

from topwrap.common_serdes import MarshmallowDataclassExtensions, ext_field

StrOrInt = str | int
YamlDimension = tuple[StrOrInt, StrOrInt]
YamlBounds = YamlDimension | tuple[YamlDimension, ...]


@marshmallow_dataclass.dataclass(frozen=True)
class ComplexParameter(MarshmallowDataclassExtensions):
    """A sized literal (``width`` set) or a parameter of a declared SV type
    (``type`` set, e.g. an enum or typedef name). Both are optional and
    independent."""

    value: StrOrInt
    width: Optional[int] = ext_field(None)
    type: Optional[str] = ext_field(None)
