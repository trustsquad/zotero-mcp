from typing import Annotated

from fastmcp import Context
from fastmcp.tools import tool
from pydantic import Field

from .client import Zotero

Key = Annotated[str, Field(pattern=r"^[A-Z0-9]{8}$", description="Zotero object key")]
Keys = Annotated[list[Key], Field(min_length=1, max_length=50)]
GroupID = Annotated[
    int, Field(gt=0, description="Target a group library by ID instead of the default")
]
Version = Annotated[int, Field(ge=0)]
WriteToken = Annotated[str, Field(pattern=r"^[a-zA-Z0-9]{32}$")]

write_tool = tool(annotations={"readOnlyHint": False, "destructiveHint": True})


def get_client(ctx: Context) -> Zotero:
    return ctx.lifespan_context["zotero"]
