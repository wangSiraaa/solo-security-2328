"""同色双户撤页复核：撤一页是否牵连另一户（separate_clients 的同色版端到端）。

甲乙各存一张同 sha 的 teal 页；甲撤自己那页后：
* 乙的受理号 / 实领编号 / 还原字节完全不变（撤页不牵连另一户）；
* 甲侧该页查无此页，不能再凭原受理号送验；
* 乙仍可凭自己真实受理号在送验台受理——颜色相同不等于可以替另一户结案。
"""

# A file invocation uses this checkout, just like the module entry point.
if not __package__:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pathlib import Path
import sys

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "inspection"))

from plant import Plant, PlantError
from client import TenantClient
from desk import InspectionDesk, DeskError

plant = Plant()
plant.register_tenant("甲", 100_000)
plant.register_tenant("乙", 100_000)
a, b = TenantClient(plant, "甲"), TenantClient(plant, "乙")

specs = [(1, "teal")]
oa = a.reserve("vol-a", specs)
a.upload_all(oa, specs)
ob = b.reserve("vol-b", specs)
b.upload_all(ob, specs)

pa = a.page_provenance("vol-a", 1)
pb = b.page_provenance("vol-b", 1)
assert pa["sha"] == pb["sha"] and pa["page_id"] != pb["page_id"]
print("撤页前：甲 %s/%s；乙 %s/%s（同 sha，不同受理号与实领编号）"
      % (oa["request_id"], pa["page_id"], ob["request_id"], pb["page_id"]))

before_bytes = b.restore("vol-b")["pages"][0]["data"]
before_balance = b.balance()
a.delete_page("vol-a", 1)                       # 甲撤自己的同色页

# 乙完全不受牵连
after = b.restore("vol-b")["pages"][0]
assert after["data"] == before_bytes
assert b.balance() == before_balance
assert b.page_provenance("vol-b", 1)["page_id"] == pb["page_id"]
print("甲撤页后：乙字节/客户账/实领编号均不变，撤页不牵连另一户")

# 甲侧已无此页；先搭最小可受理环境（答复台掌管厂区/标尺/机位）
desk = InspectionDesk(plant, policy_name="retain_proven_history")
from desk import ResponseDesk
resp = ResponseDesk(desk)
resp.register_supplier("S", "中心厂区")
desk.register_ruler_scale("R1", "M-v1", 0.0)
resp.grant_ruler("S", "R1", "M-v1")
resp.register_machine("MC", "中心厂区", "S", "R1", "M-v1")

# 甲凭已撤页的受理号送验 -> 库房查无此页
try:
    desk.submit("甲", oa["request_id"], "vol-a", 1, 30, "MC", "R1", "M-v1")
    raise AssertionError("甲已撤页不应仍能送验")
except PlantError as e:
    assert e.code == "no_such_page"
    print("甲凭已撤页受理号送验被拒：", e.code)

# 乙仍可凭自己真实受理号在送验台受理
sub_b = desk.submit("乙", ob["request_id"], "vol-b", 1, 30, "MC", "R1", "M-v1")
assert sub_b["page_id"] == pb["page_id"]
print("乙凭自己真实受理号送验受理：", sub_b["submission_id"],
      "绑定实领", sub_b["page_id"])

# 即便同色，甲也不能拿乙的受理号替结（归属受理号不符，禁止换页）
try:
    desk.submit("甲", ob["request_id"], "vol-b", 1, 30, "MC", "R1", "M-v1")
    raise AssertionError("甲不应能用乙受理号替结")
except PlantError as e:
    assert e.code == "no_such_page"  # 甲作用域内根本没有 vol-b
    print("甲借乙受理号替结：甲作用域查无乙卷，拒绝")
except DeskError as e:
    assert e.code == "page_not_from_this_order"
    print("甲借乙受理号替结被拒：", e.code)
print("separate_clients: withdrawal of a coincident page never reaches the other tenant.")
