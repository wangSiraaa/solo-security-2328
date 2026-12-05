"""Equal swatch bytes keep distinct identifiers on two accepted orders."""

# A file invocation uses this checkout, just like the module entry point.
if not __package__:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from client import TenantClient
from plant import Plant

plant = Plant()
plant.register_tenant("print-room", 100_000)
client = TenantClient(plant, "print-room")
specs = [(1, "teal")]
first = client.reserve("proof-left", specs)
second = client.reserve("proof-right", specs)
client.upload_all(first, specs)
client.upload_all(second, specs)
left = client.restore("proof-left")["pages"][0]
right = client.restore("proof-right")["pages"][0]
assert left["data"] == right["data"]
assert first["request_id"] != second["request_id"]
assert left["page_id"] == first["pages"][0]["page_id"]
assert right["page_id"] == second["pages"][0]["page_id"] and left["page_id"] != right["page_id"]
print("Equal swatches are traceable to two distinct orders and page identifiers.")
